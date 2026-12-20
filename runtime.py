"""Read-only inventory and narrowly scoped operations on the local Docker engine."""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path


class Problem(Exception):
    """A message safe to display in the UI."""


class CommandTimeout(Problem):
    """The client timed out and Docker might still be working."""


def command(*args, timeout=8, env=None, stdin=None):
    try:
        return subprocess.run(
            args, capture_output=True, text=True, timeout=timeout, check=True, env=env, input=stdin
        ).stdout.strip()
    except FileNotFoundError:
        raise Problem(f"{args[0]} is not installed or is missing from PATH.") from None
    except subprocess.TimeoutExpired:
        raise CommandTimeout(f"{args[0]} timed out. Check the current container state.") from None
    except subprocess.CalledProcessError as e:
        # Never forward a command, docker inspect output or a container's raw stderr.
        error = e.stderr.lower()
        if "permission denied" in error:
            raise Problem("Access denied. Check Docker permissions.") from None
        if "already allocated" in error or "address already in use" in error:
            raise Problem("The host port is already in use.") from None
        if "is already in use by container" in error:
            raise Problem("That container name is taken.") from None
        raise Problem(f"{args[0]} {args[1]} failed. Check Docker and refresh.") from None


def docker(*args, **kwargs):
    return command("docker", *args, **kwargs)


def numeric(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError):
        return None


def hardware():
    gpu = {
        "name": None,
        "util": None,
        "temp": None,
        "power": None,
        "total": None,
        "available": None,
        "kind": "System memory",
    }
    try:
        data = command(
            "nvidia-smi",
            "--query-gpu=name,utilization.gpu,temperature.gpu,power.draw,memory.total,memory.free",
            "--format=csv,noheader,nounits",
            timeout=3,
        )
        rows = [line.split(", ") for line in data.splitlines()]
        name, load, temp, power, total, free = rows[0]
        gpu.update(name=name, util=numeric(load), temp=numeric(temp), power=numeric(power))
        if numeric(total) and numeric(free) is not None:
            gpu.update(
                total=numeric(total) / 1024, available=numeric(free) / 1024, kind="GPU memory"
            )
            if len(rows) > 1:
                gpu["name"] += " · GPU 0"
            return gpu
        if "GB10" in name:
            gpu["kind"] = "Unified memory"
    except (Problem, ValueError, IndexError):
        pass
    try:
        values = {
            k: int(v.split()[0]) / 1048576
            for k, v in (
                line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines()
            )
        }
        gpu.update(total=values["MemTotal"], available=values["MemAvailable"])
    except (OSError, KeyError, ValueError):
        pass
    return gpu


def option(command, flag, default=None):
    for i, arg in enumerate(command):
        if arg == flag and i + 1 < len(command):
            return command[i + 1]
        if arg.startswith(flag + "="):
            return arg.split("=", 1)[1]
    return default


def startup_adapters(args):
    """Keep adapters declared by the container out of the live unload controls."""
    names = set()
    reading = False
    for arg in args:
        if arg.startswith("--"):
            reading = arg == "--lora-modules"
            if not arg.startswith("--lora-modules="):
                continue
            arg = arg.split("=", 1)[1]
        elif not reading:
            continue
        if arg.startswith(("{", "[")):
            try:
                obj = json.loads(arg)
                for item in obj if isinstance(obj, list) else [obj]:
                    names.add(item["name"])
            except (ValueError, KeyError, TypeError):
                return None
        else:
            names.add(arg.split("=", 1)[0])
    return names


def compose_service(labels):
    """Only a host-pinned Compose file can be edited. Never trust a label as a path."""
    path = os.environ.get("VLLM_COMPOSE_FILE", "")
    project = labels.get("com.docker.compose.project", "")
    service = labels.get("com.docker.compose.service", "")
    if (
        os.path.isabs(path)
        and labels.get("com.docker.compose.project.config_files") in (path, path + ",-")
        and labels.get("com.docker.compose.project.working_dir") == os.path.dirname(path)
        and labels.get("com.docker.compose.container-number") == "1"
        and labels.get("com.docker.compose.oneoff", "").lower() == "false"
        and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project)
        and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", service)
    ):
        return service
    return None


def address(container, port):
    # For stopped containers only report the configured port. Never probe a port
    # that Docker has not actually assigned to this running container.
    running = container["State"]["Status"] == "running"
    network = container["NetworkSettings"]
    host = container["HostConfig"]
    bindings = network.get("Ports") if running else host.get("PortBindings")
    for b in (bindings or {}).get(f"{port}/tcp") or []:
        ip = b["HostIp"]
        if b["HostPort"] and ":" not in ip:
            return ("127.0.0.1" if ip in ("", "0.0.0.0") else ip, int(b["HostPort"]))
    if host["NetworkMode"] == "host":
        return "127.0.0.1", port
    for net in (network.get("Networks") or {}).values():
        if net.get("IPAddress"):
            return net["IPAddress"], port
    return None


def pretty(alias, repo=""):
    """Keep the upstream spelling when Docker's slug lost punctuation or case."""
    leaf = alias.split("/")[-1]
    label = re.sub(r"^vllm[-_]+", "", leaf, flags=re.IGNORECASE) or leaf
    upstream = repo.split("/")[-1]
    for candidate in (upstream, re.sub(r"[-_]preview$", "", upstream, flags=re.IGNORECASE)):
        if candidate and re.sub(r"[^a-z0-9]+", "-", candidate.lower()) == label.lower():
            label = candidate
            break
    words = label.replace("_", " ").replace("-", " ").split()
    return " ".join(
        w.upper() if re.fullmatch(r"a?\d+[bm]", w.lower()) else w[:1].upper() + w[1:]
        for w in words
    )


@dataclass
class Model:
    id: str
    name: str
    title: str
    image: str
    repo: str
    alias: str
    status: str
    endpoint: tuple | None
    budget: float | None
    context: int | None
    ephemeral: bool
    sleep_enabled: bool
    key: str = field(repr=False)
    weights: list[str] = field(default_factory=list)
    requests: int | None = None
    sleep_supported: bool = False
    internal_url: str | None = None
    internal_urls: tuple[str, ...] = ()
    webui_network: str | None = None
    api_network: str | None = None
    managed: bool = False
    profile: str = "standard"
    started: str = ""
    restarts: int = 0
    lora_rank: int = 0
    lora_runtime: bool = False
    lora_local: bool = False
    fixed_adapters: set | None = field(default_factory=set)
    removable: list[str] = field(default_factory=list)
    listed: bool = False
    compose_service: str | None = None

    @classmethod
    def from_docker(cls, c):
        cfg, host, state = c["Config"], c["HostConfig"], c["State"]
        args = cfg["Cmd"] or []
        env = dict(s.split("=", 1) for s in cfg["Env"] or [] if "=" in s)
        name = c["Name"].lstrip("/")
        labels = cfg.get("Labels") or {}
        managed = labels.get("model-webui.created") == "true" and not any(
            k.startswith("com.docker.compose.") for k in labels
        )
        mode = host["NetworkMode"]
        pos = args[2:] if args[:2] == ["vllm", "serve"] else args
        default_repo = (
            pos[0]
            if pos and re.fullmatch(r"[\w./-]+", pos[0]) and not pos[0].startswith("-")
            else name
        )
        repo = option(args, "--model", default_repo)
        alias = option(args, "--served-model-name", repo)
        context = numeric(option(args, "--max-model-len"))
        rank = numeric(option(args, "--max-lora-rank", 16)) if "--enable-lora" in args else 0
        live = env.get("VLLM_ALLOW_RUNTIME_LORA_UPDATING", "").strip().lower() in ("1", "true")
        library = os.environ.get("VLLM_ADAPTERS_DIR")
        status = {
            "created": "stopped",
            "exited": "failed" if state.get("ExitCode") not in (0, 137, 143) else "stopped",
            "dead": "dead",
        }.get(state["Status"], state["Status"])
        return cls(
            id=c["Id"],
            name=name,
            title=pretty(alias, repo),
            image=cfg["Image"],
            repo=repo,
            alias=alias,
            status=status,
            endpoint=address(c, int(numeric(option(args, "--port")) or 8000)),
            budget=numeric(option(args, "--gpu-memory-utilization")),
            context=int(context) if context else None,
            ephemeral=host["AutoRemove"],
            sleep_enabled="--enable-sleep-mode" in args,
            key=option(args, "--api-key", env.get("VLLM_API_KEY", "")),
            weights=[alias],
            managed=managed,
            profile=labels.get("model-webui.profile", "standard") if managed else "standard",
            api_network=mode if managed and mode not in ("bridge", "default") else None,
            started=state.get("StartedAt", ""),
            restarts=c.get("RestartCount", 0),
            lora_rank=int(rank or 0),
            lora_runtime=bool(rank and live),
            lora_local=bool(library)
            and any(
                mount.get("Type") == "bind"
                and mount.get("Source") == os.path.realpath(library)
                and mount.get("Destination") == "/adapters"
                for mount in c.get("Mounts", [])
            ),
            fixed_adapters=startup_adapters(args),
            compose_service=compose_service(labels),
        )

    @property
    def access(self):
        if not self.managed:
            return None
        if self.endpoint and self.endpoint[0] != "127.0.0.1":
            return "lan"
        return "webui" if self.api_network else "local"

    def public(self, display_names=None):
        # Explicit fields keep future server-only configuration out of the browser.
        result = {
            key: getattr(self, key)
            for key in (
                "id",
                "name",
                "title",
                "image",
                "repo",
                "alias",
                "status",
                "endpoint",
                "budget",
                "context",
                "ephemeral",
                "weights",
                "requests",
                "sleep_supported",
                "started",
                "internal_url",
                "managed",
                "profile",
                "access",
                "api_network",
                "lora_rank",
                "lora_runtime",
                "lora_local",
                "removable",
                "listed",
                "compose_service",
            )
        }
        result["has_key"] = bool(self.key)
        result["default_title"] = self.title
        result["display_name"] = (display_names or {}).get(self.name, "")
        result["title"] = result["display_name"] or self.title
        return result

    @property
    def active(self):
        return self.status in ("running", "serving", "loading", "sleeping", "restarting")

    def request(self, path, *, post=False, body=None):
        if not self.endpoint:
            raise Problem("No vLLM port is available.")
        conn = http.client.HTTPConnection(*self.endpoint, timeout=180 if post else 1.5)
        try:
            headers = {"Authorization": f"Bearer {self.key}"} if self.key else {}
            if body is not None:
                headers["Content-Type"] = "application/json"
                body = json.dumps(body).encode()
            conn.request("POST" if post else "GET", path, body=body, headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                raise Problem(f"vLLM returned HTTP {response.status} for {path}.")
            return response.read(2_000_000).decode("utf-8", "replace")
        except (OSError, http.client.HTTPException, ValueError):
            raise Problem("Could not reach the vLLM endpoint.") from None
        finally:
            conn.close()

    def sleeping(self):
        if not self.sleep_enabled:
            return False
        try:
            value = json.loads(self.request("/is_sleeping"))["is_sleeping"]
            self.sleep_supported = isinstance(value, bool)
            return value is True
        except (Problem, ValueError, TypeError, KeyError):
            return False

    def list_weights(self):
        try:
            models = json.loads(self.request("/v1/models"))["data"]
            if (
                not isinstance(models, list)
                or not models
                or not all(isinstance(m, dict) and isinstance(m.get("id"), str) for m in models)
            ):
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            raise Problem("Could not verify the vLLM model list.") from None
        self.weights = [m["id"] for m in models]
        self.listed = True
        if self.lora_runtime and self.fixed_adapters is not None:
            self.removable = [
                m["id"]
                for m in models
                if m.get("parent") and m["id"] != self.alias and m["id"] not in self.fixed_adapters
            ]
        base = models[0]
        self.context = base.get("max_model_len") or self.context
        if self.repo == self.name and base.get("root"):
            self.repo = base["root"]

    def probe(self, full=True):
        if self.status != "running" or not self.endpoint:
            return self
        if self.sleeping():
            self.status = "sleeping"
            return self
        try:
            self.request("/health")
        except Problem:
            self.status = "loading"
            return self
        self.status = "serving"
        if not full:
            return self
        try:
            self.list_weights()
        except Problem:
            pass
        try:
            stats = self.request("/metrics")
            counts = re.findall(
                r"^vllm:num_requests_(?:running|waiting)(?:\{.*?\})?\s+([0-9.e+]+)",
                stats,
                re.MULTILINE,
            )
            if counts:
                self.requests = sum(int(float(n)) for n in counts)
        except (Problem, ValueError, OverflowError):
            pass
        return self


IMAGE = "vllm/vllm-openai"
NEMOCHONK_REPO = "mistralai/NemoChonk-Nano-95B-A7B-Preview"
WEBUI_IMAGE = "ghcr.io/open-webui/open-webui"
LAN_NETWORKS = tuple(
    ipaddress.IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


def inspect(*ids):
    return json.loads(docker("inspect", "--type=container", *ids)) if ids else []


def discover(probe=True):
    ids, webids = [], []
    allowed = set(os.environ.get("VLLM_CONTAINERS", "").split(",")) - {""}
    target = os.environ.get("OPEN_WEBUI_CONTAINER")
    lines = docker("ps", "--all", "--no-trunc", "--format", "{{.ID}} {{.Names}} {{.Image}}")
    for line in lines.splitlines():
        ident, name, image = line.split(" ", 2)
        repo = image.split("@")[0].split(":")[0].removeprefix("docker.io/")
        if (target and name == target) or (not target and repo == WEBUI_IMAGE):
            webids.append(ident)
        elif (allowed and name in allowed) or (not allowed and repo == IMAGE):
            ids.append(ident)
    models, webui, network = [], None, None
    containers = inspect(*ids, *webids)
    for c in containers:
        if c["Id"] in ids:
            models.append(Model.from_docker(c))
        elif c["State"]["Status"] == "running" and not webui:
            addr = address(c, 8080)
            if addr:
                webui = f"http://{addr[0]}:{addr[1]}"
                mode = c["HostConfig"]["NetworkMode"]
                if (
                    mode not in ("bridge", "host", "none", "default")
                    and mode in c["NetworkSettings"]["Networks"]
                ):
                    network = mode
    if network:
        by_id = {c["Id"]: c for c in containers}
        for model in models:
            c = by_id[model.id]
            if network in c["NetworkSettings"]["Networks"]:
                port = int(numeric(option(c["Config"]["Cmd"] or [], "--port")) or 8000)
                model.internal_url = f"http://{model.name}:{port}/v1"
                aliases = c["NetworkSettings"]["Networks"][network].get("Aliases") or []
                model.internal_urls = (
                    model.internal_url,
                    *(f"http://{alias}:{port}/v1" for alias in aliases),
                )
                model.webui_network = network
    if probe and models:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(Model.probe, models))
    return sorted(models, key=lambda x: x.title.lower()), webui, network


def snapshot(display_names=None):
    with ThreadPoolExecutor(max_workers=1) as pool:
        gpu = pool.submit(hardware)
        models, webui, network = discover()
        return {
            "models": [m.public(display_names) for m in models],
            "gpu": gpu.result(),
            "host": socket.gethostname(),
            "webui": webui,
            "network": network,
            "restricted": bool(os.environ.get("VLLM_CONTAINERS")),
        }


def images():
    tags = docker("image", "ls", IMAGE, "--format", "{{.Repository}}:{{.Tag}}")
    # Keep Docker's newest-first order so new models default to the newest local build.
    return list(
        dict.fromkeys(
            tag for tag in tags.splitlines() if tag.startswith(IMAGE + ":") and "<" not in tag
        )
    )


def validate_limits(budget, context):
    if not (
        type(budget) is int
        and 1 <= budget <= 100
        and type(context) is int
        and 128 <= context <= 2097152
    ):
        raise Problem("Use 1–100% memory and a context of 128–2,097,152 tokens.")


def server_command(repo, name, budget, context, profile="standard"):
    args = [
        repo,
        "--served-model-name",
        name,
        "--gpu-memory-utilization",
        str(budget),
        "--max-model-len",
        str(context),
    ]
    if profile == "standard":
        return [*args, "--load-format", "safetensors"]
    if profile != "nemochonk" or repo.lower() != NEMOCHONK_REPO.lower():
        raise Problem("Choose a launch profile that matches the model ID.")
    # Mistral's consolidated checkpoint uses params.json, Tekken and a separate index.
    return [
        *args,
        "--tokenizer-mode",
        "mistral",
        "--config-format",
        "mistral",
        "--load-format",
        "mistral",
        "--enable-auto-tool-choice",
        "--tool-call-parser",
        "mistral",
        "--reasoning-parser",
        "mistral",
        "--speculative-config",
        '{"method":"mtp","num_speculative_tokens":3}',
    ]


def api_settings(data, *, lan_ip, network, registration, previous):
    """Resolve the binding and key on the server. Never accept a client-supplied IP."""
    # Older clients sent only a network on create and no access settings on edit.
    default = previous.access if previous else ("webui" if data.get("network") else "local")
    access = data.get("access", default)
    if access not in ("local", "lan", "webui"):
        raise Problem("Choose a supported API access mode.")
    shared = data.get("network")
    if previous and "access" not in data:
        shared = previous.api_network
    if access == "local":
        if shared or data.get("apiKey"):
            raise Problem("Localhost only cannot join a shared network or set an API key.")
        return "127.0.0.1", None, ""
    host = "127.0.0.1"
    if access == "lan":
        try:
            address = ipaddress.IPv4Address(lan_ip)
        except ValueError:
            address = None
        if not address or not any(address in net for net in LAN_NETWORKS):
            raise Problem("LAN access requires the dashboard's private LAN address.")
        host = str(address)
    if (access == "webui" or shared) and (not network or shared != network):
        raise Problem("The Open WebUI network changed. Refresh and retry.")
    key = data.get("apiKey", "")
    if key == "":
        if previous and previous.key:
            key = previous.key
        elif access == "webui" and registration:
            key = "sk-" + secrets.token_urlsafe(32)
    if not isinstance(key, str) or not re.fullmatch(r"[!-~]{16,256}", key):
        raise Problem("Enter a vLLM API key with 16–256 printable characters and no spaces.")
    return host, shared or None, key


def create(data, *, registration=False, previous=None, lan_ip=None):
    """Create a stopped server, optionally replacing a verified Switch container."""
    import adapters

    if os.environ.get("VLLM_CONTAINERS"):
        raise Problem("New containers are disabled while VLLM_CONTAINERS is set.")
    repo, image, name = (data.get(k) for k in ("repo", "image", "name"))
    port, budget, context = (data.get(k) for k in ("port", "budget", "context"))
    if (
        not isinstance(repo, str)
        or not re.fullmatch(r"[\w][\w.-]{0,95}/[\w][\w.-]{0,95}", repo, re.ASCII)
        or ".." in repo
    ):
        raise Problem("Enter a Hugging Face model ID in owner/model format.")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", name):
        raise Problem(
            "Choose a lowercase container name with letters, digits, hyphens or underscores."
        )
    validate_limits(budget, context)
    profile = data.get("profile", previous.profile if previous else "standard")
    command = server_command(repo, name, budget / 100, context, profile)
    if type(port) is not int or not 1024 <= port <= 65535:
        raise Problem("Choose a host port between 1024 and 65535.")
    if image not in images():
        raise Problem("Select an installed vLLM image.")
    models, _, network = discover(probe=False)
    if any(
        m.endpoint and m.endpoint[1] == port and (not previous or m.id != previous.id)
        for m in models
    ):
        raise Problem("Choose a port that is not already assigned to another model.")
    host, shared, key = api_settings(
        data, lan_ip=lan_ip, network=network, registration=registration, previous=previous
    )
    if previous:
        info = check_managed(previous)
        if name != previous.name or previous.alias != name:
            raise Problem("The container name and served ID must stay the same.")
        if (
            previous.repo == repo
            and previous.profile == profile
            and previous.image == image
            and previous.context == context
            and previous.budget == budget / 100
            and previous.endpoint == (host, port)
            and previous.api_network == shared
            and previous.key == key
        ):
            raise Problem("Change a model setting before saving.")
        if (
            image == previous.image
            and docker("image", "inspect", "-f", "{{.Id}}", image) != info["Image"]
        ):
            raise Problem("The local image tag changed. Restore it or choose another image.")
        args = info["Config"]["Cmd"]
        original = server_command(
            previous.repo, name, previous.budget, previous.context, previous.profile
        )
        if args[: len(original)] != original:
            raise Problem("The existing command differs from Switch’s settings. Check Docker.")
        if set(info["NetworkSettings"]["Networks"]) != {previous.api_network or "bridge"}:
            raise Problem("The container network changed. Check Docker before editing.")
        if previous.fixed_adapters and repo != previous.repo:
            raise Problem("Keep the original base model for its startup adapters.")
        mounts, modules = adapters.preserve_startup(args[len(original) :], info.get("Mounts", []))
    else:
        mounts, modules = adapters.startup(data.get("adapters", []), repo, name)
    args = [
        "create",
        "--pull=never",
        "--name",
        name if not previous else "switch-new-" + secrets.token_hex(8),
        "--gpus",
        "all",
        "--shm-size",
        "8g",
        "--publish",
        f"{host}:{port}:8000",
        "--volume",
        "model-webui-cache:/root/.cache/huggingface",
        "--label",
        "model-webui.created=true",
        *(
            [
                "--label",
                "model-webui.profile=nemochonk",
                "--env",
                "HF_HUB_DOWNLOAD_TIMEOUT=120",
            ]
            if profile == "nemochonk"
            else []
        ),
        *mounts,
        *(["--network", shared] if shared else []),
        *(["--env", "VLLM_API_KEY"] if key else []),
        image,
        *command,
        *modules,
    ]
    env = dict(os.environ, VLLM_API_KEY=key) if key else None
    ident = docker(*args, timeout=30, env=env)
    if previous:
        replace_managed(previous, ident)
    return name


def check_managed(model):
    """Recheck the exact target before changing its name or removing it."""
    if os.environ.get("VLLM_CONTAINERS") or not model.managed or model.compose_service:
        raise Problem("Only models created by Switch can be changed here.")
    if model.ephemeral or model.status not in ("stopped", "failed"):
        raise Problem("Stop the model before editing or deleting it.")
    info = inspect(model.id)[0]
    current = Model.from_docker(info)
    if (
        current.id != model.id
        or current.name != model.name
        or not current.managed
        or current.ephemeral
        or current.status != model.status
        or current.started != model.started
    ):
        raise Problem("The container changed. Refresh and retry.")
    return info


def replace_managed(model, replacement):
    """Stage before swapping names. Never force-remove or remove volumes."""
    backup = "switch-old-" + secrets.token_hex(8)
    renamed = False
    try:
        check_managed(model)
        docker("rename", model.id, backup)
        renamed = True
        docker("rename", replacement, model.name)
    except CommandTimeout:
        raise Problem(
            "Docker timed out during replacement. Check both containers before retrying."
        ) from None
    except Problem as error:
        try:
            if renamed:
                docker("rename", model.id, model.name)
            docker("rm", replacement, timeout=30)
        except Problem:
            raise Problem("Could not finish recovery. Check both containers in Docker.") from None
        raise Problem(f"{error} Original container kept.") from None
    try:
        docker("rm", model.id, timeout=30)
    except Problem:
        raise Problem(f"Changes saved. Check the previous container {backup} in Docker.") from None
