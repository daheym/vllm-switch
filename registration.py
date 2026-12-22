"""Register vLLM connections and refresh Open WebUI's model list."""

import http.client
import ipaddress
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from urllib.parse import quote

import presets
import runtime
from runtime import Problem

URLS = "OPENAI_API_BASE_URLS"
KEYS = "OPENAI_API_KEYS"
CONFIGS = "OPENAI_API_CONFIGS"
ENABLED = "ENABLE_OPENAI_API"
MODELS_PATH = "/api/models?refresh=true"


def validate(config):
    # Open WebUI updates the entire list, normalizes keys and drops unrecognized
    # indices. Reject incompatible configurations instead of losing settings.
    if not isinstance(config, dict) or set(config) != {URLS, KEYS, CONFIGS, ENABLED}:
        raise Problem("Unexpected Open WebUI configuration. No changes made.")
    if config[ENABLED] is not True:
        raise Problem("Enable OpenAI-compatible connections in Open WebUI first.")
    urls, keys, configs = config[URLS], config[KEYS], config[CONFIGS]
    if (
        not isinstance(urls, list)
        or not isinstance(keys, list)
        or len(urls) != len(keys)
        or not all(isinstance(s, str) for s in urls + keys)
        or not isinstance(configs, dict)
        or not set(configs) <= set(map(str, range(len(urls))))
        or not all(isinstance(item, dict) for item in configs.values())
    ):
        raise Problem(
            "Check the existing Open WebUI connection settings. They cannot be safely extended."
        )


class OpenWebUI:
    def __init__(self, address, key):
        self.address = address
        self.key = key

    def request(self, path, body=None):
        # The target is a Docker address, never the editable browser link.
        # Do not forward credentials on redirects or return upstream error bodies.
        conn = http.client.HTTPConnection(self.address, 8080, timeout=12)
        try:
            headers = {
                "Authorization": f"Bearer {self.key}",
                "Content-Type": "application/json",
            }
            conn.request(
                "GET" if body is None else "POST",
                path,
                None if body is None else json.dumps(body),
                headers,
            )
            response = conn.getresponse()
            if response.status != 200:
                if path == "/openai/verify":
                    raise Problem(
                        f"Open WebUI could not verify the vLLM endpoint (HTTP {response.status}). Check the model key and shared network."
                    )
                if response.status in (401, 403):
                    raise Problem(
                        "Open WebUI denied access. Check the admin API key and its endpoint permissions."
                    )
                raise Problem(
                    f"Open WebUI returned HTTP {response.status}. Check its connections before retrying."
                )
            return json.loads(response.read(2_000_000))
        except (OSError, ValueError, http.client.HTTPException):
            raise Problem(
                "Open WebUI did not respond as expected. Check its connections and retry."
            ) from None
        finally:
            conn.close()

    def config(self):
        config = self.request("/openai/config")
        validate(config)
        return config

    def refresh_models(self):
        # Chat clients can call /api/v1/chat/completions without first listing
        # models. Open WebUI may still have the list from when vLLM was down.
        listing = self.request(MODELS_PATH)
        if not isinstance(listing, dict) or not isinstance(listing.get("data"), list):
            raise Problem("Open WebUI returned an unexpected model list.")
        return listing["data"]

    def _verified_item(self, model):
        config = self.config()
        matches = [
            item
            for item in self.refresh_models()
            if isinstance(item, dict) and item.get("id") == model.alias
        ]
        item = matches[0] if len(matches) == 1 else {}
        index = item.get("urlIdx")
        if (
            type(index) is not int
            or not 0 <= index < len(config[URLS])
            or config[URLS][index].rstrip("/").lower()
            not in {url.lower() for url in model.internal_urls}
            or config[KEYS][index] != model.key
            or not config[CONFIGS].get(str(index), {}).get("enable", True)
            or item.get("owned_by") != "openai"
            or item.get("preset")
        ):
            raise Problem("Could not match this model to its active Open WebUI connection.")
        return item

    def _editable(self, model, item, info):
        path = "/api/v1/models/model?id=" + quote(model.alias, safe="")
        current = self.request(path)
        if (
            not isinstance(current, dict)
            or current.get("write_access") is not True
            or current.get("id") != model.alias
            or current.get("base_model_id") is not None
            or current.get("is_active") is not True
            or current.get("version_id") != info.get("version_id")
            or current.get("name") != item.get("name")
            or not isinstance(current.get("meta"), dict)
            or not isinstance(current.get("params"), dict)
            or not isinstance(current.get("access_grants"), list)
        ):
            raise Problem("Could not verify the current Open WebUI model settings.")
        return current

    def rename(self, model, title, *, initial=False):
        """Only change the name of the verified base model, never a preset or adapter."""
        item = self._verified_item(model)
        if item.get("name") == title:
            return
        info = item.get("info") or {}
        if not isinstance(info, dict) or info.get("base_model_id"):
            raise Problem("Only a base model's display name can be changed.")
        if info.get("id"):
            if initial:
                # Registration must never overwrite a previously customized model.
                return
            # The public listing strips prompts and images. Read the full editable
            # record for updates and preserve the existing configuration and grants.
            current = self._editable(model, item, info)
            body = {k: current[k] for k in ("id", "meta", "params", "access_grants")}
            route = "/api/v1/models/model/update"
        else:
            # A new base-model entry has the provider's existing ID and no new grants.
            body = {"id": model.alias, "meta": {}, "params": {}}
            route = "/api/v1/models/create"
        saved = self.request(route, {**body, "name": title})
        if (
            not isinstance(saved, dict)
            or saved.get("id") != model.alias
            or saved.get("name") != title
        ):
            raise Problem("Open WebUI did not confirm the new name. Check its model settings.")
        if not any(
            isinstance(row, dict) and row.get("id") == model.alias and row.get("name") == title
            for row in self.refresh_models()
        ):
            raise Problem(
                "Open WebUI saved the name but did not list it. Check its model settings."
            )

    def _preset_record(self, model):
        item = self._verified_item(model)
        info = item.get("info") or {}
        if not isinstance(info, dict) or info.get("base_model_id"):
            raise Problem("Select a base model, not an Open WebUI preset.")
        if not info.get("id"):
            if not isinstance(item.get("name"), str) or not item["name"]:
                raise Problem("No provider model name found.")
            return {
                "id": model.alias,
                "name": item["name"],
                "params": {},
                "meta": {},
                "version_id": None,
                "access_grants": [],
                "create": True,
            }
        if info["id"] != model.alias:
            raise Problem("Open WebUI returned a different model ID.")
        current = self._editable(model, item, info)
        return {
            key: current.get(key)
            for key in ("id", "name", "params", "meta", "version_id", "access_grants")
        }

    def reasoning(self, model, data=None):
        record = self._preset_record(model)
        preview = presets.preview(model, record)
        if data is None:
            return preview
        if data.get("revision") != preview["revision"]:
            raise Problem("The model settings changed. Preview the reasoning menu again.")
        menu = presets.build(model.repo, data.get("default"), data.get("labels"))
        if preview["installed"] and menu == preview["menu"]:
            return "Reasoning presets are already up to date."
        params = dict(record["params"])
        controls = dict(params.get("model_controls", {}))
        controls["reasoning"] = menu
        params["model_controls"] = controls
        body = {key: record[key] for key in ("id", "name", "meta", "access_grants")}
        body.update(params=params, commit_message="Publish reasoning presets from vLLM Switch")
        action = "create" if record.get("create") else "model/update"
        saved = self.request("/api/v1/models/" + action, body)
        if not isinstance(saved, dict) or saved.get("id") != model.alias:
            raise Problem("Open WebUI did not confirm the reasoning menu. Check the model.")
        check = self._preset_record(model)
        if (
            check["params"] != params
            or check["name"] != record["name"]
            or check["access_grants"] != record["access_grants"]
            or (not record.get("create") and check["meta"] != record["meta"])
        ):
            raise Problem("Verify the saved model settings in Open WebUI before continuing.")
        return "Published reasoning presets in Open WebUI. Refresh existing tabs."

    def register(self, model, *, create=True):
        config = self.config()
        urls = {url.rstrip("/").lower() for url in model.internal_urls}
        for i, url in enumerate(config[URLS]):
            if url.rstrip("/").lower() in urls:
                if config[CONFIGS].get(str(i), {}).get("enable", True) is False:
                    if not create:
                        return ""
                    raise Problem(
                        "This connection is disabled in Open WebUI. Enable it there to use it."
                    )
                if config[KEYS][i] != model.key:
                    if not create:
                        return ""
                    raise Problem(
                        "This endpoint already has a different key in Open WebUI. Check it there."
                    )
                self.refresh_models()
                return "Already registered in Open WebUI. Model list refreshed."

        # Existing Compose containers only opt in to provider creation through
        # the explicit Register action. Starting them must never add a provider.
        if not create:
            return ""

        settings = {
            "enable": True,
            "provider": "vllm",
            "auth_type": "bearer",
            "model_ids": [],
            "connection_type": "local",
        }
        listing = self.request(
            "/openai/verify",
            {"url": model.internal_url, "key": model.key, "config": settings},
        )
        models = listing.get("data") if isinstance(listing, dict) else None
        if not isinstance(models, list) or not any(
            isinstance(item, dict) and item.get("id") == model.alias for item in models
        ):
            raise Problem(
                "The expected model ID was missing from Open WebUI's verification response."
            )

        if self.config() != config:
            raise Problem("Open WebUI connections changed during verification. Retry registration.")
        index = str(len(config[URLS]))
        config[CONFIGS][index] = settings
        config[URLS].append(model.internal_url)
        config[KEYS].append(model.key)
        if self.request("/openai/config/update", config) != config:
            raise Problem(
                "Open WebUI did not confirm the change. Check its connections before retrying."
            )
        if model.managed and model.title != model.alias:
            try:
                self.rename(model, model.title, initial=True)
            except Problem as error:
                raise Problem(
                    f"Registered in Open WebUI. Display name not confirmed. {error}"
                ) from None
        else:
            self.refresh_models()
        return "Registered in Open WebUI. Model list refreshed."


class Registration:
    """One trusted Docker target and one credential, accessible only on the server."""

    def __init__(self, path: Path, container: str):
        self.path = path
        self.container = container
        self.lock = threading.Lock()

    def status(self):
        return {"target": self.container, "connected": self.path.is_file()}

    def target(self):
        info = runtime.inspect(self.container)[0]
        network = info["HostConfig"]["NetworkMode"]
        net = info["NetworkSettings"]["Networks"].get(network, {})
        if (
            info["Name"] != "/" + self.container
            or info["State"]["Status"] != "running"
            or network in ("host", "bridge", "none", "default")
            or not net.get("IPAddress")
        ):
            raise Problem("Open WebUI needs to be running on a shared Docker network.")
        return info["Id"], network, str(ipaddress.IPv4Address(net["IPAddress"]))

    def configure(self, data):
        with self.lock:
            if data.get("disconnect") is True:
                self.path.unlink(missing_ok=True)
                return
            key = data.get("key")
            if not isinstance(key, str) or not re.fullmatch(r"sk-[A-Za-z0-9_-]{16,256}", key):
                raise Problem("Enter an Open WebUI administrator API key starting with sk-.")
            ident, network, address = self.target()
            OpenWebUI(address, key).config()
            self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False) as file:
                json.dump({"id": ident, "network": network, "key": key}, file)
            os.replace(file.name, self.path)

    def _client(self, model):
        if not self.path.is_file():
            raise Problem("Connect Open WebUI in Settings first.")
        link = json.loads(self.path.read_text())
        ident, network, address = self.target()
        if ident != link["id"] or network != link["network"]:
            raise Problem("The Open WebUI container changed. Reconnect in Settings.")
        if not model.internal_url or not model.key or model.webui_network != network:
            raise Problem("A shared Docker network and a vLLM key are required.")
        return OpenWebUI(address, link["key"])

    def register(self, model, *, create=True):
        with self.lock:
            return self._client(model).register(model, create=create)

    def rename(self, model, title):
        with self.lock:
            self._client(model).rename(model, title)

    def reasoning(self, model, data=None):
        if model.status != "serving" or not model.listed or model.alias not in model.weights:
            raise Problem("Start the base model and verify its model list first.")
        with self.lock:
            return self._client(model).reasoning(model, data)
