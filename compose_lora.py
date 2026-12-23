"""Modify one explicitly trusted, single-file Compose service."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from pathlib import Path

import adapters
import auth
import runtime
from runtime import Problem


def service_block(lines, service, *, command=False):
    unsupported = Problem("Use a plain Compose service with one command argument per line.")

    def block(start, end, key):
        matches = [
            i
            for i in range(start, end)
            if re.fullmatch(rf" *{re.escape(key)}: *(?:#.*)?", lines[i].rstrip())
        ]
        if len(matches) != 1:
            raise unsupported
        i = matches[0]
        indent = len(lines[i]) - len(lines[i].lstrip())
        for j in range(i + 1, end):
            line = lines[j]
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            if len(line) - len(line.lstrip()) <= indent:
                return i + 1, j
        return i + 1, end

    start, end = block(0, len(lines), "services")
    start, end = block(start, end, service)
    if not command:
        return start - 1, end
    return block(start, end, "command")


def command_lines(text, service, args):
    lines = text.splitlines(keepends=True)
    start, end = service_block(lines, service, command=True)
    indices = [i for i in range(start, end) if lines[i].lstrip().startswith("- ")]
    if not indices or len(indices) != len(args):
        raise Problem("Use a plain Compose command with one argument per line.")
    return lines, indices


def edit_command(text, service, args, module, rank, count):
    """Preserve comments, variable references and unrelated YAML verbatim."""
    lines, indices = command_lines(text, service, args)
    newline = "\r\n" if "\r\n" in text else "\n"
    unsupported = Problem("Use a plain Compose service with one command argument per line.")
    prefix = lines[indices[0]].split("-", 1)[0] + "- "
    updated = list(args)
    extra = []
    if "--enable-lora" not in args:
        extra.append("--enable-lora")

    def minimum(flag, default, required):
        if any(arg.startswith(flag + "=") for arg in args) or args.count(flag) > 1:
            raise unsupported
        current = runtime.option(args, flag, str(default))
        if not current.isdecimal():
            raise unsupported
        if int(current) >= required:
            return
        if flag in args:
            i = args.index(flag) + 1
            if i >= len(args):
                raise unsupported
            # Keep quoting and inline comments. Do not silently detach a
            # configured limit from an environment variable or YAML anchor.
            raw = lines[indices[i]]
            literal = re.fullmatch(r""" *- +(["']?)([0-9]+)\1 *(?:#.*)?""", raw.rstrip())
            if not literal or literal[2] != current:
                raise Problem(f"Set {flag} to a literal number in Compose before increasing it.")
            start_value, end_value = literal.span(2)
            lines[indices[i]] = raw[:start_value] + str(required) + raw[end_value:]
            updated[i] = str(required)
        else:
            extra.extend([flag, str(required)])

    minimum("--max-lora-rank", 16, next(r for r in adapters.RANKS if r >= rank))
    # Keep GPU batch concurrency unchanged. Reserve CPU slots for the full list.
    slots = runtime.option(args, "--max-loras", "1")
    if not slots.isdecimal():
        raise unsupported
    minimum("--max-cpu-loras", int(slots), max(count, int(slots)))
    if args.count("--lora-modules") > 1 or any(a.startswith("--lora-modules=") for a in args):
        raise unsupported
    pos = len(args)
    if "--lora-modules" in args:
        first = args.index("--lora-modules") + 1
        pos = next((i for i in range(first, len(args)) if args[i].startswith("--")), len(args))
        if module.split("=", 1)[1] in [a.partition("=")[2] for a in args[first:pos]]:
            raise Problem("This adapter source is already configured for the model.")
        extra.insert(0, module)
    else:
        extra.extend(["--lora-modules", module])
    line = indices[pos - 1]
    if not lines[line].endswith("\n"):
        lines[line] += newline
    lines[line + 1 : line + 1] = [prefix + json.dumps(a) + newline for a in extra]
    updated[pos:pos] = extra
    return "".join(lines), updated


def replace(path, text, expected=None):
    """Atomic, owner-private write. Never replace a file edited during the operation."""
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="wb", delete=False) as out:
        temp = Path(out.name)
        try:
            out.write(text.encode())
            out.flush()
            os.fsync(out.fileno())
            if expected is not None:
                if path.is_symlink() or path.read_bytes() != expected.encode():
                    raise Problem("The Compose file changed. Review it before retrying.")
                temp.chmod(stat.S_IMODE(path.stat().st_mode))
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


class ServicePlan:
    deleting = False

    def load(self):
        model = self.model
        self.path = Path(os.environ["VLLM_COMPOSE_FILE"])
        if (
            self.path.is_symlink()
            or not self.path.is_file()
            or self.path.stat().st_uid != os.geteuid()
        ):
            raise Problem(
                "The trusted Compose file must be a regular file owned by the service user."
            )
        self.original = self.path.read_bytes().decode()
        self.info = info = runtime.inspect(model.id)[0]
        labels = info["Config"]["Labels"]
        if runtime.compose_service(labels) != self.service:
            raise Problem("The container's Compose project changed.")
        self.project = labels["com.docker.compose.project"]
        self.overlay = None
        self.check_target()
        config = json.loads(self.compose("config", "--format", "json"))
        spec = config["services"][self.service]
        args = spec.get("command")
        if not args or args != info["Config"]["Cmd"] or spec.get("container_name") != model.name:
            raise Problem("The Compose command or container name differs from the current server.")
        if runtime.docker("image", "inspect", "-f", "{{.Id}}", spec["image"]) != info["Image"]:
            raise Problem("The local image changed. Reconcile the Compose service first.")
        self.preserve_environment(info, spec, labels["com.docker.compose.config-hash"])
        return config, spec, args

    def validate(self, config):
        rendered = json.loads(self.compose("config", "--format", "json", candidate=self.proposed))
        if self.deleting:
            # Compose omits resources no remaining service references, even
            # though their declarations are untouched in the source file.
            for key in ("networks", "volumes", "secrets", "configs"):
                if key in config:
                    config[key] = {
                        k: v for k, v in config[key].items() if k in rendered.get(key, {})
                    }
                    if not config[key]:
                        del config[key]
        if rendered != config:
            raise Problem("Compose validation found unrelated changes. No files were modified.")
        self.preview = {
            "id": self.model.id,
            "service": self.service,
            "restart": self.running,
            "revision": str(self.path.stat().st_mtime_ns),
            "keepEnvironment": self.overlay is not None,
        }

    def compose(self, *args, candidate=None, overlay=False, timeout=15):
        flags = [
            "-p",
            self.project,
            "--project-directory",
            str(self.path.parent),
            "-f",
            "-" if candidate is not None else str(self.path),
        ]
        if overlay and self.overlay:
            flags.extend(["-f", "-"])
            candidate = self.overlay
        return runtime.docker(
            "compose",
            *flags,
            *args,
            stdin=candidate,
            timeout=timeout,
            # Inventory must include opt-in model services. Mutations always
            # specify a single target with --no-deps.
            env={**os.environ, "COMPOSE_REMOVE_ORPHANS": "false", "COMPOSE_PROFILES": "*"},
        )

    def check_target(self):
        if self.compose("ps", "-aq", self.service) != self.model.id:
            raise Problem("The service changed or has multiple containers. Refresh and retry.")

    def preserve_environment(self, info, spec, current_hash):
        def matches():
            return self.compose("config", "--hash", self.service, overlay=True).split() == [
                self.service,
                current_hash,
            ]

        if matches():
            return
        # A project may have pending environment additions. Keep the environment
        # the container actually used, only if Compose verifies its exact hash.
        env = dict(s.split("=", 1) for s in info["Config"]["Env"] if "=" in s)
        existing = {k: v for k, v in spec.get("environment", {}).items() if env.get(k) == v}
        values = json.dumps(existing).replace("$", "$$")
        self.overlay = f"services:\n  {self.service}:\n    environment: !override {values}\n"
        if not matches():
            raise Problem("Unapplied Compose changes detected. Reconcile the service first.")

    def recreate(self, ops, *, rollback=False):
        self.compose(
            "up",
            "-d",
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            "--force-recreate",
            "--timeout",
            "45",
            *([] if self.running else ["--no-start"]),
            self.service,
            overlay=True,
            timeout=105,
        )
        current = runtime.Model.from_docker(runtime.inspect(self.model.name)[0])
        if current.compose_service != self.service:
            raise Problem("Could not verify the replacement container.")
        if self.running:
            current = ops.wait_ready(current, cancelable=False)
            current.list_weights()
            required = set(self.model.weights)
            if not rollback:
                required.add(self.name)
            if not required.issubset(current.weights):
                raise Problem("vLLM did not advertise the expected weights.")
            # A policy failure must not roll back an otherwise successful LoRA
            # change. Operations handles the new selection after apply succeeds.
            self.replacement = current
            if (
                rollback
                and runtime.auto_restore()
                and self.model.restart_policy == "unless-stopped"
            ):
                runtime.select_restart(current)
        elif current.status != "stopped":
            raise Problem("The new container did not stay stopped.")

    def apply(self, ops, confirmation):
        if self.preview != confirmation:
            raise Problem("The model or configuration changed. Review the changes again.")
        self.check_target()
        latest = runtime.Model.from_docker(runtime.inspect(self.model.id)[0]).probe()
        if latest.status != self.model.status or latest.started != self.model.started:
            raise Problem("Container state changed. Refresh and retry.")
        if self.running and latest.requests != 0:
            raise Problem("Wait for zero active requests and available metrics before restarting.")
        auth.CONFIG.mkdir(mode=0o700, parents=True, exist_ok=True)
        replace(auth.CONFIG / "compose.previous.yaml", self.original)
        replace(self.path, self.proposed, self.original)
        try:
            if self.deleting:
                ops.progress(f"Deleting {self.model.title}…")
                runtime.docker("rm", self.model.id, timeout=30)
            else:
                ops.progress(f"Recreating {self.model.title}…")
                self.recreate(ops)
        except runtime.CommandTimeout:
            raise Problem(
                "Docker timed out. Check the container and the private Compose backup before retrying."
            ) from None
        except (Problem, OSError, ValueError, KeyError, TypeError, IndexError) as error:
            ops.progress("Restoring the previous Compose configuration…")
            try:
                replace(self.path, self.original, self.proposed)
                # If Compose rejected the command before taking the old
                # container down, do not interrupt it just to roll back.
                active = self.model.id if self.deleting else self.compose("ps", "-aq", self.service)
                if active != self.model.id or (
                    self.running and not runtime.inspect(active)[0]["State"]["Running"]
                ):
                    self.recreate(ops, rollback=True)
            except (Problem, OSError, ValueError, KeyError, TypeError, IndexError):
                raise Problem(
                    "Could not restore automatically. Check Compose and the private backup."
                ) from None
            reason = str(error) if isinstance(error, Problem) else "Compose update failed."
            raise Problem(f"{reason} Previous configuration restored.") from None
        return self.message


class Plan(ServicePlan):
    def __init__(self, model, item):
        self.model = model
        self.service = model.compose_service
        if not self.service or model.ephemeral or model.status not in ("serving", "stopped"):
            raise Problem("Choose a serving or stopped model from the configured Compose file.")
        self.running = model.status == "serving"
        if model.fixed_adapters is None or (self.running and not model.listed):
            raise Problem("Could not check the existing adapter list.")
        if self.running and model.removable:
            raise Problem("Unload temporary adapters before recreating this server.")
        taken = {model.alias, *model.weights, *model.fixed_adapters}
        self.name, adapter = adapters.selection(item, model.repo, taken)
        self.count = len(model.fixed_adapters) + 1
        if self.count > adapters.MAX_ADAPTERS:
            raise Problem("The startup adapter list is full.")
        location = adapters.location(model, adapter)
        config, spec, args = self.load()
        self.proposed, expected = edit_command(
            self.original,
            self.service,
            args,
            f"{self.name}={location}",
            adapter.rank,
            self.count,
        )
        spec["command"] = expected
        self.validate(config)
        self.preview.update(
            {
                "adapter": self.name,
                "source": adapter.source,
                "rank": adapter.rank,
                "rankLimit": int(runtime.option(expected, "--max-lora-rank", "16")),
                "count": self.count,
            }
        )
        self.message = f"Added {self.name} to {self.model.title}." + (
            "" if self.running else " Start it to load the adapter."
        )


def edit_limits(text, service, args, budget, context):
    """Only replace literal values. Preserve comments, quoting and other flags."""
    runtime.validate_limits(budget, context)
    lines, indices = command_lines(text, service, args)
    updated = list(args)
    for flag, value in (
        ("--gpu-memory-utilization", budget / 100),
        ("--max-model-len", context),
    ):
        if args.count(flag) != 1 or any(a.startswith(flag + "=") for a in args):
            raise Problem(f"Set {flag} on a separate line in Compose before editing.")
        pos = args.index(flag) + 1
        if pos >= len(args):
            raise Problem(f"Check {flag} in Compose.")
        if runtime.numeric(args[pos]) == value:
            continue
        raw = lines[indices[pos]]
        literal = re.fullmatch(r""" *- +(["']?)([0-9]+(?:\.[0-9]+)?)\1 *(?:#.*)?""", raw.rstrip())
        if not literal or literal[2] != args[pos]:
            raise Problem(f"Set {flag} to a literal number in Compose before editing.")
        start, end = literal.span(2)
        lines[indices[pos]] = raw[:start] + str(value) + raw[end:]
        updated[pos] = str(value)
    if updated == args:
        raise Problem("Change the memory budget or context window before saving.")
    return "".join(lines), updated


class ModelPlan(ServicePlan):
    """Edit limits or remove a single stopped service in the trusted project."""

    def __init__(self, model, data):
        self.model = model
        self.service = model.compose_service
        self.running = False
        if not self.service or model.ephemeral or model.status not in ("stopped", "failed"):
            raise Problem("Choose a stopped model from the configured Compose file.")
        self.deleting = data["action"] == "delete_compose"
        config, spec, args = self.load()
        if self.deleting:
            if any(
                self.service in other.get("depends_on", {}) for other in config["services"].values()
            ):
                raise Problem(
                    "Another Compose service depends on this model. Update its dependencies first."
                )
            lines = self.original.splitlines(keepends=True)
            start, end = service_block(lines, self.service)
            while end > start and (
                not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")
            ):
                end -= 1
            del config["services"][self.service]
            self.spec = spec
            self.remaining_services = config["services"]
            if not config["services"]:
                # YAML requires an explicit empty mapping for the last service.
                for i in range(start):
                    if re.fullmatch(r" *services: *(?:#.*)?", lines[i].rstrip()):
                        lines[i] = lines[i].replace("services:", "services: {}", 1)
                        break
            self.proposed = "".join(lines[:start] + lines[end:])
            self.message = f"Deleted {model.name} and its Compose service."
        else:
            self.proposed, spec["command"] = edit_limits(
                self.original,
                self.service,
                args,
                data.get("budget"),
                data.get("context"),
            )
            self.message = f"Updated {model.name}. Start it to use the new settings."
        self.validate(config)
        self.preview["action"] = data["action"]
        if not self.deleting:
            self.preview.update(budget=data["budget"], context=data["context"])
