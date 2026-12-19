"""Register vLLM connections and refresh Open WebUI's model list."""

import http.client
import ipaddress
import json
import os
import re
import tempfile
import threading
from pathlib import Path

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
            headers = {"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"}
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
            "/openai/verify", {"url": model.internal_url, "key": model.key, "config": settings}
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

    def register(self, model, *, create=True):
        with self.lock:
            if not self.path.is_file():
                raise Problem("Connect Open WebUI in Settings first.")
            link = json.loads(self.path.read_text())
            ident, network, address = self.target()
            if ident != link["id"] or network != link["network"]:
                raise Problem("The Open WebUI container changed. Reconnect in Settings.")
            if not model.internal_url or not model.key or model.webui_network != network:
                raise Problem("A shared Docker network and a vLLM key are required.")
            return OpenWebUI(address, link["key"]).register(model, create=create)
