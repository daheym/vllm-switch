"""One transition at a time, with a fresh inventory and explicit release list."""

from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

import adapters
import compose_lora
import model_cache
import runtime
from runtime import Model, Problem

logger = logging.getLogger(__name__)


def display_name(value):
    if not isinstance(value, str) or len(value) > 96 or not value.isprintable():
        raise Problem("Use up to 96 printable characters for the display name.")
    return value.strip()


class DeletePlan:
    """Rebuild the warning from trusted state before touching a container or its cache."""

    def __init__(self, model, models, data):
        if model.unverified:
            raise Problem("Restore the approved GB10 image pin before managing this engine.")
        if any(other.variant_of == model.name for other in models):
            raise Problem("Keep this base model while a GB10 variant uses its endpoint.")
        self.model = model
        self.compose = None
        if data["action"] == "delete_compose":
            self.compose = compose_lora.ModelPlan(model, data)
            info = self.compose.info
        else:
            info = runtime.check_managed(model)
        self.cache = model_cache.Cleanup(model, info, self.compose)
        self.preview = {
            "action": data["action"],
            "id": model.id,
            "name": model.name,
            "repo": model.repo,
            "cache": self.cache.preview,
            "compose": self.compose.preview if self.compose else None,
        }

    def apply(self, ops, confirmation):
        if confirmation != self.preview:
            raise Problem("The model, configuration or cache changed. Review deletion again.")
        if self.compose:
            result = self.compose.apply(ops, confirmation["compose"])
        else:
            ops.progress(f"Deleting {self.model.title}…")
            runtime.check_managed(self.model)
            runtime.docker("rm", self.model.id, timeout=30)
            result = f"Deleted {self.model.name}."
        # Docker removal is the point of no return. A cleanup error must never
        # trigger a Compose rollback or leave the user thinking nothing changed.
        ops.progress(f"Cleaning up {self.model.title}…")
        errors = []
        try:
            result += " " + self.cache.apply()
        except Problem as error:
            errors.append(f"Cache cleanup incomplete. {error}")
        try:
            ops.save_name(self.model.name, "")
        except Problem as error:
            errors.append(str(error))
        if errors:
            raise Problem(" ".join([result, *errors]))
        return result


class Operations:
    def __init__(self, path: Path, startup_timeout=None, registration=None):
        self.path = path
        self.registration = registration
        self.lan_ip = None
        self.timeout = startup_timeout
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.job = None
        self.names_path = path.with_name("display-names.json")
        try:
            self.names = json.loads(self.names_path.read_text())
            if not isinstance(self.names, dict) or not all(
                isinstance(v, str) for v in self.names.values()
            ):
                raise ValueError()
        except FileNotFoundError:
            self.names = {}
        except (OSError, ValueError):
            logger.warning("Could not read display names. Preserving the existing file.")
            self.names = None
        try:
            self.history = json.loads(path.read_text())[:100]
        except (OSError, ValueError):
            self.history = []

    def save_name(self, name, title):
        # Container names survive both standalone and Compose recreations.
        if self.names is None:
            if title:
                raise Problem("Check display-names.json on the dashboard host.")
            return
        if self.names.get(name, "") == title:
            return
        updated = self.names.copy()
        if title:
            updated[name] = title
        else:
            updated.pop(name, None)
        try:
            self.names_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            compose_lora.replace(self.names_path, json.dumps(updated))
        except OSError:
            raise Problem("Could not save display names on the dashboard host.") from None
        self.names = updated

    def state(self):
        with self.lock:
            return {
                "job": self.job and self.job.copy(),
                "history": self.history[:50],
                "registration": self.registration.status() if self.registration else None,
                "lan_ip": self.lan_ip,
            }

    def submit(self, data):
        with self.lock:
            if self.job:
                raise Problem("Another action is in progress.")
            self.cancel.clear()
            self.job = {
                "id": time.time_ns() // 1000,
                "target": data.get("id"),
                "message": "Checking containers…",
                "cancelable": False,
            }
            threading.Thread(target=self.worker, args=(data,), daemon=True).start()
            return self.job["id"]

    def abort(self, job_id):
        with self.lock:
            if not self.job or self.job["id"] != job_id or not self.job["cancelable"]:
                raise Problem("That start is no longer waiting.")
            self.cancel.set()

    def progress(self, message, cancelable=False):
        with self.lock:
            self.job.update(message=message, cancelable=cancelable)

    def worker(self, data):
        ok = False
        try:
            message = self.run(data)
            ok = True
        except Problem as e:
            message = str(e)
        except Exception:
            logger.exception("Transition failed")
            message = "Unexpected error. Check container status and the service log."
        with self.lock:
            self.history.insert(
                0,
                {
                    "id": self.job["id"],
                    "time": int(time.time()),
                    "ok": ok,
                    "message": message,
                },
            )
            del self.history[100:]
            self.job = None
            try:
                self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.history))
                tmp.replace(self.path)
            except OSError:
                logger.warning("Could not save activity history.")

    @staticmethod
    def check_idle(model):
        if model.requests:
            raise Problem(
                f"{model.title} has {model.requests} active or queued requests. Try again when idle."
            )
        if model.ephemeral:
            raise Problem(
                f"{model.title} uses Docker auto-remove. Stopping it would delete the container."
            )

    @staticmethod
    def adapter_preview(data):
        for model in runtime.discover()[0]:
            if model.id == data.get("id"):
                return compose_lora.Plan(model, data.get("adapter")).preview
        raise Problem("The model is no longer available. Refresh and retry.")

    @staticmethod
    def model_preview(data):
        if data.get("action") not in ("edit_compose", "delete_compose", "delete"):
            raise Problem("Unknown model action.")
        models = runtime.discover(probe=False)[0]
        for model in models:
            if model.id == data.get("id"):
                if data["action"] in ("delete", "delete_compose"):
                    return DeletePlan(model, models, data).preview
                return compose_lora.ModelPlan(model, data).preview
        raise Problem("The model is no longer available. Refresh and retry.")

    def run(self, data):
        action = data.get("action")
        connected = self.registration and self.registration.status()["connected"]
        if action == "create":
            title = display_name(data.get("displayName", ""))
            self.progress("Creating a stopped container…")
            name = runtime.create(data, registration=bool(connected), lan_ip=self.lan_ip)
            try:
                self.save_name(name, title)
            except Problem as error:
                raise Problem(f"Added {name}. {error}") from None
            return f"Added {name}. Start it to load the weights."
        if action not in (
            "variant",
            "reasoning",
            "rename",
            "edit",
            "delete",
            "edit_compose",
            "delete_compose",
            "start",
            "stop",
            "switch",
            "sleep",
            "wake",
            "register",
            "load_lora",
            "unload_lora",
            "save_lora",
        ):
            raise Problem("Unknown action.")
        models = {m.id: m for m in runtime.discover()[0]}
        ids = data.get("release", [])
        target = data.get("id")
        if not isinstance(target, str) or target not in models:
            raise Problem("The model is no longer available. Refresh and retry.")
        if (
            not isinstance(ids, list)
            or not all(isinstance(i, str) for i in ids)
            or (
                len(ids) != len(set(ids))
                or target in ids
                or not set(ids) <= models.keys()
                or bool(ids) != (action == "switch")
            )
        ):
            raise Problem("The selected models changed. Review the switch and retry.")
        model = models[target]
        if model.unverified or any(models[ident].unverified for ident in ids):
            raise Problem("Restore the approved GB10 image pin before managing this engine.")
        if action == "variant":
            self.progress("Creating a stopped GB10 variant…")
            return f"Added {runtime.create_variant(model, data.get('profile'))}. Use Switch to load it."
        if action == "reasoning":
            if not connected:
                raise Problem("Connect Open WebUI before publishing presets.")
            self.progress("Checking and publishing reasoning presets…")
            return self.registration.reasoning(model, data)
        if action == "rename":
            title = display_name(data.get("displayName"))
            label = title or model.title
            if data.get("openWebUI") is True:
                if not connected or model.status != "serving" or model.alias not in model.weights:
                    raise Problem(
                        "Start the model and connect Open WebUI before updating its name."
                    )
                self.progress("Updating the base model name in Open WebUI…")
                self.registration.rename(model, label)
            self.save_name(model.name, title)
            return f"Display name set to {label}."
        for item in models.values():
            if item.name in (self.names or {}):
                item.title = self.names[item.name]
        if action in ("delete", "delete_compose"):
            if data.get("confirmName") != model.name:
                raise Problem("Confirm the exact container name before deleting it.")
            self.progress(f"Checking {model.title} and its cached weights…")
            plan = DeletePlan(model, models.values(), data)
            return plan.apply(self, data.get("confirmation"))
        if action == "edit_compose":
            self.progress(f"Checking {model.title} in Compose…")
            return compose_lora.ModelPlan(model, data).apply(self, data.get("confirmation"))
        if action == "edit":
            self.progress(f"Updating {model.title}…")
            runtime.create(
                {**data, "name": model.name},
                previous=model,
                registration=bool(connected),
                lan_ip=self.lan_ip,
            )
            return f"Updated {model.name}. Start it to use the new settings."
        if action == "save_lora":
            self.check_idle(model)
            self.progress(f"Checking {model.title} and the adapter…")
            plan = compose_lora.Plan(model, data.get("adapter"))
            result = plan.apply(self, data.get("confirmation"))
            if not plan.running:
                return result
            selected = plan.replacement if model.restart_policy == "unless-stopped" else None
            return self.finish_activation(model, result, connected=connected, selected=selected)
        if action in ("load_lora", "unload_lora"):
            self.progress(f"Updating adapters on {model.title}…")
            result = adapters.change(model, data.get("adapter"), unload=action == "unload_lora")
            return self.sync_webui(model, result, create=False) if connected else result
        if action == "register":
            if not connected or model.status != "serving":
                raise Problem("Connect Open WebUI and start the model before registering it.")
            self.progress(f"Registering {model.title} in Open WebUI…")
            return f"{model.title} · {self.registration.register(model)}"
        if action == "stop":
            if not model.active:
                raise Problem(f"{model.title} is already stopped.")
            self.check_idle(model)
            self.progress(f"Stopping {model.title}…")
            stop(model)
            return f"Stopped {model.title}."
        if action == "sleep":
            if model.status != "serving" or not model.sleep_supported:
                raise Problem("Sleep mode is unavailable on this server.")
            if model.requests:
                raise Problem("Wait for active requests to finish before sleeping.")
            self.progress(f"Offloading {model.title}…")
            model.request("/sleep?level=1", post=True)
            if not model.sleeping():
                raise Problem("vLLM did not confirm sleep mode. Check the server.")
            return f"Offloaded {model.title} to CPU memory."
        allowed = {
            "start": ("stopped", "failed"),
            "wake": ("sleeping",),
            "switch": ("stopped", "failed", "sleeping", "serving"),
        }
        if model.status not in allowed[action]:
            raise Problem(f"{model.title} changed state. Refresh and retry.")
        donors = [models[i] for i in ids]
        reserved = model.budget or 0
        for peer in models.values():
            if peer.id == target or peer.id in ids or not (peer.active or peer.status == "paused"):
                continue
            if (model.variant_of or model.name) == (peer.variant_of or peer.name):
                raise Problem(
                    "These variants share an endpoint. Switch away from the running one first."
                )
            if peer.status != "sleeping":
                reserved += peer.budget or 0
        limit = runtime.budget_limit()
        if limit and model.status != "serving" and round(reserved * 100, 6) > limit:
            raise Problem(
                f"Combined memory budget exceeds this host’s {limit}% limit. "
                "Use Switch to stop another model or reduce the budget."
            )
        for old in donors:
            if old.status != "serving":
                raise Problem(f"{old.title} changed state. Review the switch and retry.")
            if runtime.auto_restore() and old.requests is None:
                raise Problem(
                    f"Cannot confirm {old.title} is idle. Check its metrics before switching."
                )
            self.check_idle(old)
        result = self.activate(model, donors)
        selected = model if model.managed or model.compose_service else None
        return self.finish_activation(model, result, connected=connected, selected=selected)

    def finish_activation(self, model, result, *, connected, selected):
        # A healthy server can serve requests even if Docker cannot save its policy.
        policy_failed = False
        if runtime.auto_restore() and selected:
            self.progress("Saving the selected model for restart…")
            try:
                runtime.select_restart(selected)
            except Problem as error:
                policy_failed = True
                result += f" Restart policy update failed. {error}"
        if connected:
            result = self.sync_webui(model, result, create=model.managed)
        if policy_failed:
            raise Problem(result)
        return result

    def sync_webui(self, model, result, *, create):
        # A provider error must not roll back a healthy container switch.
        if model.internal_url and model.key:
            self.progress("Updating the Open WebUI model list…")
            try:
                message = self.registration.register(model, create=create)
                if message:
                    result += " " + message
            except Problem as error:
                raise Problem(f"{result} Open WebUI update failed. {error}") from None
        return result

    def activate(self, model, donors):
        stopped = []
        starting = model.status in ("stopped", "failed")
        waking = model.status == "sleeping"
        started = False
        try:
            for old in donors:
                self.progress(f"Stopping {old.title}…")
                stop(old)
                stopped.append(old)
            if starting:
                self.progress(f"Starting {model.title}…")
                runtime.docker("start", model.id, timeout=60)
                started = True
                current = self.wait_ready(model)
            elif waking:
                self.progress(f"Waking {model.title}…")
                model.request("/wake_up", post=True)
                current = self.wait_ready(model, cancelable=False)
            else:
                current = read_one(model.id)
                if current.status != "serving":
                    raise Problem(f"{model.title} is no longer serving.")
        except Problem as error:
            # Only roll back a start that we initiated. Do not double-allocate
            # memory when a timed-out Docker/vLLM call has an uncertain outcome.
            self.progress("Checking switch recovery…")
            if started or (stopped and (starting or waking)):
                try:
                    current = read_one(model.id)
                    if started and current.active:
                        if current.status == "serving" or current.ephemeral:
                            raise Problem("Target is running.")
                        stop(current)
                    elif current.active and current.status != "sleeping":
                        raise Problem("Target state uncertain.")
                except Problem:
                    raise Problem(
                        f"{error} Verify running models before restarting anything."
                    ) from None
            if stopped:
                failed = []
                for old in stopped:
                    try:
                        runtime.docker("start", old.id, timeout=60)
                    except Problem:
                        failed.append(old.title)
                detail = (
                    "Could not restart " + ", ".join(failed) + "."
                    if failed
                    else "Previous containers restarted. Waiting for vLLM to load."
                )
                raise Problem(f"{error} {detail}") from None
            raise
        if stopped:
            return f"Switched to {model.title}. Stopped {', '.join(m.title for m in stopped)}."
        return f"{model.title} is {'running' if not current.endpoint else 'ready'}."

    def wait_ready(self, model, cancelable=True):
        self.progress(f"Loading {model.title}…", cancelable and not model.ephemeral)
        timeout = self.timeout
        if timeout is None:
            # The first NemoChonk start downloads about 63 GB before compiling kernels.
            timeout = 7200 if model.profile.startswith("nemochonk") else 900
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            current = read_one(model.id)
            if current.status in ("serving", "running"):
                return current
            if current.status != "loading" or current.restarts > 0:
                raise Problem(f"{model.title} failed to load. Check its vLLM logs.")
            if self.cancel.wait(2):
                raise Problem(f"Canceled loading {model.title}.")
        raise Problem(f"Timed out loading {model.title}.")


def read_one(ident):
    model = Model.from_docker(runtime.inspect(ident)[0])
    if model.unverified:
        raise Problem("The GB10 image pin changed. Verify the running engine before retrying.")
    return model.probe(full=False)


def stop(model):
    runtime.docker("stop", "--timeout", "45", model.id, timeout=60)
