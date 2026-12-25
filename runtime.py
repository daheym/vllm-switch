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
from functools import lru_cache
from pathlib import Path

import gb10


class Problem(Exception):
    """A message safe to display in the UI."""


class CommandTimeout(Problem):
    """The client timed out and Docker might still be working."""


def command(*args, timeout=8, env=None, stdin=None):
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
            env=env,
            input=stdin,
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
                total=numeric(total) / 1024,
                available=numeric(free) / 1024,
                kind="GPU memory",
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
    for candidate in (
        upstream,
        re.sub(r"[-_]preview$", "", upstream, flags=re.IGNORECASE),
    ):
        if candidate and re.sub(r"[^a-z0-9]+", "-", candidate.lower()) == label.lower():
            label = candidate
            break
    words = label.replace("_", " ").replace("-", " ").split()
    return " ".join(
        w.upper() if re.fullmatch(r"a?\d+[bm]", w.lower()) else w[:1].upper() + w[1:] for w in words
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
    restart_policy: str = "no"
    variant_of: str | None = None
    unverified: bool = False
    offline: bool = False
    draft_tokens: int = 3
    batch_tokens: int = 8192
    tool_parser: str = ""
    reasoning_parser: str = ""

    @classmethod
    def from_docker(cls, c):
        cfg, host, state = c["Config"], c["HostConfig"], c["State"]
        args = cfg["Cmd"] or []
        env = dict(s.split("=", 1) for s in cfg["Env"] or [] if "=" in s)
        name = c["Name"].lstrip("/")
        labels = cfg.get("Labels") or {}
        is_gb10 = gb10.declared(c)
        unverified = cfg["Image"] in (gb10.IMAGE, gb10.TUNED_IMAGE) and not gb10.recognized(c)
        managed = (
            not unverified
            and labels.get("model-webui.created") == "true"
            and not any(k.startswith("com.docker.compose.") for k in labels)
        )
        mode = host["NetworkMode"]
        pos = args[2:] if args[:2] == ["vllm", "serve"] else args
        default_repo = (
            pos[0]
            if pos and re.fullmatch(r"[\w./-]+", pos[0]) and not pos[0].startswith("-")
            else name
        )
        repo = option(args, "--model", default_repo)
        if repo == gb10.SNAPSHOT and is_gb10:
            repo = gb10.CHECKPOINT
        alias = option(args, "--served-model-name", repo)
        context = numeric(option(args, "--max-model-len"))
        rank = numeric(option(args, "--max-lora-rank", 16)) if "--enable-lora" in args else 0
        live = env.get("VLLM_ALLOW_RUNTIME_LORA_UPDATING", "").strip().lower() in (
            "1",
            "true",
        )
        library = os.environ.get("VLLM_ADAPTERS_DIR")
        status = {
            "created": "stopped",
            "exited": "failed" if state.get("ExitCode") not in (0, 137, 143) else "stopped",
            "dead": "dead",
        }.get(state["Status"], state["Status"])
        variant_of = labels.get("model-webui.variant-of") if is_gb10 else None
        drafts, batch = 3, 8192
        if is_gb10:
            try:
                # The command is checked for an exact match again before any edit.
                speculative = json.loads(option(args, "--speculative-config", "{}"))
                drafts = int(speculative.get("num_speculative_tokens", drafts))
                batch = int(option(args, "--max-num-batched-tokens", batch))
            except (TypeError, ValueError, AttributeError, OverflowError):
                drafts, batch = 3, 8192
        title = pretty(alias, repo)
        if variant_of:
            profile = labels["model-webui.profile"]
            suffix = {"nemochonk-fast": "Fast", "nemochonk-bf16head": "BF16 head"}
            title += " · GB10 " + suffix.get(profile, profile.split("-")[-1].upper())
        restart = host.get("RestartPolicy") or {}
        policy = restart.get("Name") or "no"
        if policy == "on-failure" and restart.get("MaximumRetryCount"):
            policy += f":{restart['MaximumRetryCount']}"
        return cls(
            id=c["Id"],
            name=name,
            title=title,
            image=cfg["Image"],
            repo=repo,
            alias=alias,
            status=status,
            endpoint=address(c, int(numeric(option(args, "--port")) or 8000)),
            budget=numeric(option(args, "--gpu-memory-utilization")),
            context=int(context) if context else None,
            ephemeral=host["AutoRemove"],
            sleep_enabled="--enable-sleep-mode" in args,
            key="" if unverified else option(args, "--api-key", env.get("VLLM_API_KEY", "")),
            weights=[alias],
            managed=managed,
            profile=labels.get("model-webui.profile", "standard")
            if managed or is_gb10
            else "standard",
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
            compose_service=None if unverified else compose_service(labels),
            restart_policy=policy,
            variant_of=variant_of,
            unverified=unverified,
            offline=env.get("HF_HUB_OFFLINE", "").strip().lower() in ("1", "yes", "on", "true"),
            draft_tokens=drafts,
            batch_tokens=batch,
            tool_parser=option(args, "--tool-call-parser", "")
            if "--enable-auto-tool-choice" in args
            else "",
            reasoning_parser=option(args, "--reasoning-parser", ""),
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
                "restart_policy",
                "variant_of",
                "unverified",
                "offline",
            )
        }
        result["has_key"] = bool(self.key)
        if self.managed and self.profile == "tools":
            result.update(tool_parser=self.tool_parser, reasoning_parser=self.reasoning_parser)
        if self.profile in gb10.PROFILES or self.profile in gb10.TUNED:
            result.update(draft_tokens=self.draft_tokens, batch_tokens=self.batch_tokens)
        if self.profile in gb10.TUNED:
            result["fixed_profile"] = True
        result["default_title"] = self.title
        result["display_name"] = (display_names or {}).get(self.name, "")
        result["title"] = result["display_name"] or self.title
        return result

    @property
    def active(self):
        return self.status in (
            "running",
            "serving",
            "loading",
            "sleeping",
            "restarting",
        )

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
        if self.unverified or self.status != "running" or not self.endpoint:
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
NEMOCHONK_REPO = gb10.CHECKPOINT
QWEN35_REPO = "Qwen/Qwen3.5-4B"
MUSE_REPO = "meta-models/Muse-Glimmer-1.5-30B-NVFP4"
MUSE_IMAGE = IMAGE + ":muse-glimmer-15"
GEMMA4_REPOS = (
    "google/gemma-4-E2B-it",
    "google/gemma-4-E4B-it",
    "google/gemma-4-26B-A4B-it",
    "google/gemma-4-31B-it",
)
GEMMA4_TEMPLATE = "examples/tool_chat_template_gemma4.jinja"
# The dashboard previews the same options that create and edit use. Keep the
# original ordering for existing profiles so command verification still works.
TOOL_PROFILES = {
    "gemma4": {
        "title": "Gemma 4 · reasoning and tools",
        "repos": GEMMA4_REPOS,
        "flags": (
            "--enable-auto-tool-choice",
            "--tool-call-parser",
            "gemma4",
            "--reasoning-parser",
            "gemma4",
            "--chat-template",
            GEMMA4_TEMPLATE,
        ),
    },
    "qwen35": {
        "title": "Qwen3.5 4B · reasoning and tools",
        "repos": (QWEN35_REPO,),
        "flags": (
            "--reasoning-parser",
            "qwen3",
            "--enable-auto-tool-choice",
            "--tool-call-parser",
            "qwen3_coder",
        ),
    },
    "muse_glimmer": {
        "title": "Muse Glimmer 1.5 30B NVFP4 · DFlash",
        "repos": (MUSE_REPO,),
        "image": MUSE_IMAGE,
        "flags": (
            "--generation-config",
            "auto",
            "--tensor-parallel-size",
            "1",
            "--enable-auto-tool-choice",
            "--tool-call-parser",
            "muse_glimmer",
            "--reasoning-parser",
            "muse_glimmer",
            "--max-num-seqs",
            "64",
            "--speculative-config",
            json.dumps(
                {
                    "method": "dflash",
                    "model": MUSE_REPO + "-assistant",
                    "num_speculative_tokens": 15,
                },
                separators=(",", ":"),
            ),
            # Avoid profiling a 600-frame video on every switch. Keep vision enabled.
            "--skip-mm-profiling",
        ),
    },
    "nemochonk": {
        "title": "Mistral · NemoChonk Nano (GB10)",
        "repos": (NEMOCHONK_REPO,),
        "flags": (
            "--enable-auto-tool-choice",
            "--tool-call-parser",
            "mistral",
            "--reasoning-parser",
            "mistral",
        ),
    },
}
WEBUI_IMAGE = "ghcr.io/open-webui/open-webui"
LAN_NETWORKS = tuple(
    ipaddress.IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


def inspect(*ids):
    return json.loads(docker("inspect", "--type=container", *ids)) if ids else []


def discover(probe=True):
    ids, gb10_ids, webids = [], [], []
    allowed = set(os.environ.get("VLLM_CONTAINERS", "").split(",")) - {""}
    target = os.environ.get("OPEN_WEBUI_CONTAINER")
    # Docker can display an image ID instead of the original tag after a retag.
    lines = docker(
        "ps",
        "--all",
        "--no-trunc",
        "--format",
        '{{.ID}} {{.Names}} {{.Image}} {{.Label "local.switch.runtime"}}',
    )
    for line in lines.splitlines():
        ident, name, detail = line.split(" ", 2)
        image, _, label = detail.partition(" ")
        if label == "parser-check":
            continue
        repo = image.split("@")[0].split(":")[0].removeprefix("docker.io/")
        if (target and name == target) or (not target and repo == WEBUI_IMAGE):
            webids.append(ident)
        elif (allowed and name in allowed) or (not allowed and repo == IMAGE):
            ids.append(ident)
        elif not allowed and (
            image in (gb10.IMAGE, gb10.TUNED_IMAGE) or label in (gb10.RUNTIME, gb10.TUNED_RUNTIME)
        ):
            gb10_ids.append(ident)
    models, webui, network = [], None, None
    containers = inspect(*ids, *gb10_ids, *webids)
    for c in containers:
        if c["Id"] in ids or c["Id"] in gb10_ids:
            if c["Id"] in gb10_ids and not gb10.declared(c):
                continue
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
            if model.unverified:
                continue
            c = by_id[model.id]
            if network in c["NetworkSettings"]["Networks"]:
                port = int(numeric(option(c["Config"]["Cmd"] or [], "--port")) or 8000)
                aliases = c["NetworkSettings"]["Networks"][network].get("Aliases") or []
                # Persist the shared Docker DNS name so a newly registered provider
                # also reaches stock when the linked engine is stopped.
                if model.variant_of and model.variant_of not in aliases:
                    continue
                model.internal_url = f"http://{model.variant_of or model.name}:{port}/v1"
                model.internal_urls = (
                    model.internal_url,
                    *(f"http://{alias}:{port}/v1" for alias in aliases),
                )
                model.webui_network = network
    if probe and models:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(Model.probe, models))
    return sorted(models, key=lambda x: x.title.lower()), webui, network


def auto_restore():
    return os.environ.get("VLLM_RESTORE_SELECTED") == "1"


def budget_limit():
    """Optional host limit on combined vLLM memory fractions."""
    setting = os.environ.get("VLLM_MAX_TOTAL_BUDGET", "")
    if not setting:
        return None
    if not re.fullmatch(r"[1-9][0-9]?|100", setting):
        raise Problem("Use an integer from 1 to 100 for VLLM_MAX_TOTAL_BUDGET.")
    return int(setting)


def select_restart(model):
    """Only the last successfully started, trusted model follows Docker on reboot."""
    inventory = {m.id: m for m in discover(probe=False)[0]}
    selected = inventory.get(model.id)
    if not (
        selected
        and selected.name == model.name
        and selected.status == "running"
        and (selected.managed or selected.compose_service)
        and not selected.ephemeral
    ):
        raise Problem("Model changed before the Docker restart policy could be saved.")
    if selected.probe().status != "serving":
        raise Problem("Model is no longer ready. Check its restart policy.")
    changes = []
    if selected.restart_policy != "unless-stopped":
        changes.append((selected, "unless-stopped"))
    for other in inventory.values():
        if other.id == selected.id or other.restart_policy not in ("unless-stopped", "always"):
            continue
        if other.unverified:
            raise Problem("Verify the GB10 image pin before changing automatic restart.")
        if not other.ephemeral and (other.managed or other.compose_service):
            changes.append((other, "no"))

    # Save the new selection first. If clearing a peer fails, undo completed
    # updates by container ID without stopping any running models.
    changed = []
    try:
        for item, policy in changes:
            docker("update", "--restart", policy, item.id)
            changed.append(item)
    except Problem as error:
        uncertain = isinstance(error, CommandTimeout)
        for item in changed:
            try:
                docker("update", "--restart", item.restart_policy, item.id)
            except Problem:
                uncertain = True
        if uncertain:
            raise Problem(f"{error} Verify Docker restart policies before rebooting.") from None
        raise


def services():
    """Monitor only the configured companion containers. They have no action endpoints."""
    names = [
        name
        for name in os.environ.get("VLLM_SHARED_SERVICES", "").split(",")
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name)
    ]
    if not names:
        return {}
    values = dict.fromkeys(names, "missing")
    for line in docker("ps", "-a", "--format", "{{.Names}} {{.State}} {{.Status}}").splitlines():
        name, _, detail = line.partition(" ")
        if name in values:
            status, _, info = detail.partition(" ")
            values[name] = next(
                (s for s in ("healthy", "unhealthy", "health: starting") if f"({s})" in info),
                status,
            )
    return values


def snapshot(display_names=None):
    with ThreadPoolExecutor(max_workers=1) as pool:
        gpu = pool.submit(hardware)
        models, webui, network = discover()
        return {
            "models": [m.public(display_names) for m in models],
            "gpu": gpu.result(),
            "host": socket.gethostname(),
            "webui": (os.environ.get("OPEN_WEBUI_PUBLIC_URL") or webui) if webui else None,
            "network": network,
            "restricted": bool(os.environ.get("VLLM_CONTAINERS")),
            "restore_selected": auto_restore(),
            "budget_limit": budget_limit(),
            "services": services(),
        }


def images():
    tags = docker("image", "ls", IMAGE, "--format", "{{.Repository}}:{{.Tag}}")
    # Keep Docker's newest-first order so new models default to the newest local build.
    result = list(
        dict.fromkeys(
            tag for tag in tags.splitlines() if tag.startswith(IMAGE + ":") and "<" not in tag
        )
    )
    if gb10.pinned():
        try:
            if docker("image", "inspect", "-f", "{{.Id}}", gb10.IMAGE) == gb10.pinned():
                result.append(gb10.IMAGE)
        except Problem:
            pass  # A missing optional image must not prevent use of stock builds.
    return result


def image_parsers(image):
    """Only inspect a stock local image. Cache by immutable ID, never by tag."""
    if (
        os.environ.get("VLLM_CONTAINERS")
        or not isinstance(image, str)
        or not image.startswith(IMAGE + ":")
        or image not in images()
    ):
        raise Problem("Select an installed vLLM image.")
    ident = docker("image", "inspect", "-f", "{{.Id}}", image)
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", ident):
        raise Problem("Could not verify the local image.")
    return _parser_inventory(ident)


@lru_cache(maxsize=32)
def _parser_inventory(ident):
    try:
        result = json.loads(
            docker(
                "run",
                "--rm",
                "--pull=never",
                "--log-driver=none",
                "--network=none",
                "--runtime=runc",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--pids-limit=32",
                "--memory=128m",
                "--user=65534:65534",
                "--label",
                "local.switch.runtime=parser-check",
                "-i",
                "--entrypoint",
                "python3",
                ident,
                "-I",
                "-B",
                "-",
                GEMMA4_TEMPLATE,
                stdin=Path(__file__).with_name("parser_inventory.py").read_text(),
                timeout=12,
            )
        )
        if not isinstance(result, dict) or type(result.get("gemma4_template")) is not bool:
            raise ValueError()
        for key in ("tools", "reasoning"):
            names = result.get(key)
            if not isinstance(names, list) or not names or not all(parser_name(n) for n in names):
                raise ValueError()
        return {key: result[key] for key in ("tools", "reasoning", "gemma4_template")}
    except (OSError, ValueError, Problem):
        raise Problem("Could not read the parser registry in this vLLM image.") from None


def parser_name(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", value)


def check_parsers(image, args, *, manual):
    try:
        available = image_parsers(image)
    except Problem:
        if manual:
            raise
        # Older images may have different registries. Keep existing named profiles usable.
        return
    for flag, key in (("--tool-call-parser", "tools"), ("--reasoning-parser", "reasoning")):
        name = option(args, flag)
        if name and name not in available[key]:
            raise Problem(
                f"This image does not include {flag} {name}. Choose another image or profile."
            )
    if option(args, "--chat-template") == GEMMA4_TEMPLATE and not available["gemma4_template"]:
        raise Problem(
            "This image lacks the Gemma 4 chat template. Choose another image or profile."
        )


def validate_limits(budget, context, *, allow_auto=False):
    if not (
        type(budget) is int
        and 1 <= budget <= 100
        and (
            (allow_auto and context == "auto")
            or (type(context) is int and 128 <= context <= 2097152)
        )
    ):
        raise Problem("Use 1–100% memory and a context of 128–2,097,152 tokens.")


def server_command(
    repo, name, budget, context, profile="standard", *, drafts=3, batch=8192, tool="", reasoning=""
):
    if type(drafts) is not int or drafts not in (1, 2, 3):
        raise Problem("Choose one, two or three MTP draft tokens.")
    if type(batch) is not int or batch not in (4096, 8192):
        raise Problem("Choose a batch limit of 4,096 or 8,192 tokens.")
    if (drafts, batch) != (3, 8192) and (
        not isinstance(profile, str) or profile not in gb10.PROFILES
    ):
        raise Problem("Draft and batch settings require a GB10 launch profile.")
    args = [
        repo,
        "--served-model-name",
        name,
        "--gpu-memory-utilization",
        str(budget),
        "--max-model-len",
        str(context),
    ]
    if profile == "tools":
        if not parser_name(tool) or (reasoning != "" and not parser_name(reasoning)):
            raise Problem("Choose valid parsers for this image.")
        return [
            *args,
            "--load-format",
            "safetensors",
            "--enable-auto-tool-choice",
            "--tool-call-parser",
            tool,
            *(["--reasoning-parser", reasoning] if reasoning else []),
        ]
    if tool != "" or reasoning != "":
        raise Problem("Custom parsers require the manual tool calling profile.")
    if profile == "standard":
        return [*args, "--load-format", "safetensors"]
    if profile in ("gemma4", "qwen35", "muse_glimmer"):
        settings = TOOL_PROFILES[profile]
        if repo.lower() not in (model.lower() for model in settings["repos"]):
            raise Problem("Choose a launch profile that matches the model ID.")
        return [*args, "--load-format", "safetensors", *settings["flags"]]
    if not isinstance(profile, str) or (
        (profile != "nemochonk" and profile not in gb10.PROFILES)
        or repo.lower() != NEMOCHONK_REPO.lower()
    ):
        raise Problem("Choose a launch profile that matches the model ID.")
    if profile in gb10.PROFILES:
        args[0] = gb10.SNAPSHOT
        args.extend(gb10.tuning(batch))
    # Mistral's consolidated checkpoint uses params.json, Tekken and a separate index.
    return [
        *args,
        "--tokenizer-mode",
        "mistral",
        "--config-format",
        "mistral",
        "--load-format",
        "mistral",
        *TOOL_PROFILES["nemochonk"]["flags"],
        "--speculative-config",
        json.dumps({"method": "mtp", "num_speculative_tokens": drafts}, separators=(",", ":")),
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


def create_variant(model, profile):
    """Make an interchangeable GB10 engine. Credentials stay on this server."""
    if not isinstance(profile, str) or (profile not in gb10.PROFILES and profile not in gb10.TUNED):
        raise Problem("Choose an installed GB10 profile.")
    if not model.endpoint or not model.budget or not model.context:
        raise Problem("The original model has no fixed endpoint, budget or context.")
    tuned = profile in gb10.TUNED
    suffix = "-" + profile.removeprefix("nemochonk-") if tuned else ""
    return create(
        {
            "name": model.name + "-gb10" + suffix,
            "repo": model.repo,
            "profile": profile,
            "image": gb10.TUNED_IMAGE if tuned else gb10.IMAGE,
            "budget": gb10.TUNED_BUDGET if tuned else round(model.budget * 100),
            "port": model.endpoint[1],
            "context": gb10.TUNED_CONTEXT if tuned else model.context,
            "access": "webui",
            "network": model.api_network,
        },
        variant_of=model.name,
    )


def create(data, *, registration=False, previous=None, lan_ip=None, variant_of=None):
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
    profile = data.get("profile", previous.profile if previous else "standard")
    if not isinstance(profile, str):
        raise Problem("Choose a valid launch profile.")
    validate_limits(budget, context, allow_auto=profile == "muse_glimmer")
    if previous and previous.profile in gb10.TUNED:
        raise Problem("This GB10 profile has fixed settings. Add a separate variant instead.")
    tuned = profile in gb10.TUNED
    keep_tuning = previous and profile in gb10.PROFILES
    drafts = data.get("draftTokens", previous.draft_tokens if keep_tuning else 3)
    batch = data.get("batchTokens", previous.batch_tokens if keep_tuning else 8192)
    if type(port) is not int or not 1024 <= port <= 65535:
        raise Problem("Choose a host port between 1024 and 65535.")
    if tuned:
        # Only the authenticated variant action supplies variant_of. Never take it from data.
        if (
            not variant_of
            or previous
            or image != gb10.TUNED_IMAGE
            or repo != gb10.CHECKPOINT
            or budget != gb10.TUNED_BUDGET
            or context != gb10.TUNED_CONTEXT
            or "draftTokens" in data
            or "batchTokens" in data
        ):
            raise Problem("Add this fixed GB10 profile from the stock NemoChonk model.")
        pin = gb10.pinned(image)
        if not pin or docker("image", "inspect", "-f", "{{.Id}}", image) != pin:
            raise Problem("Check the installed tuned GB10 image and its approved pin.")
    elif image not in images():
        raise Problem("Select an installed vLLM image.")
    optimized = profile in gb10.PROFILES or tuned
    offline = data.get("offline", previous.offline if previous else False)
    if not isinstance(offline, bool):
        raise Problem("Choose whether to use cached Hugging Face files only.")
    offline = offline or optimized
    if not tuned and optimized != (image == gb10.IMAGE):
        raise Problem("Select the pinned GB10 image only with a GB10 launch profile.")
    if optimized and (data.get("adapters") or (previous and previous.fixed_adapters)):
        raise Problem("The GB10 launch profiles do not support startup adapters.")
    models, _, network = discover(probe=False)
    variant_of = previous.variant_of if previous else variant_of
    alias = variant_of or name
    was_manual = previous and previous.profile == "tools"
    keep_parsers = was_manual and profile == "tools"
    tool = data.get("toolParser", previous.tool_parser if keep_parsers else "")
    reasoning = data.get("reasoningParser", previous.reasoning_parser if keep_parsers else "")
    command = (
        gb10.tuned_command(profile, alias)
        if tuned
        else server_command(
            repo,
            alias,
            budget / 100,
            context,
            profile,
            drafts=drafts,
            batch=batch,
            tool=tool,
            reasoning=reasoning,
        )
    )
    if profile == "tools" or profile in TOOL_PROFILES:
        check_parsers(image, command, manual=profile == "tools")
    if variant_of:
        base = next((m for m in models if m.name == variant_of), None)
        if not (
            base
            and optimized
            and base.managed
            and base.profile == "nemochonk"
            and base.name == base.alias
            and base.repo == repo
            and not base.lora_rank
            and base.access == "webui"
            and network
            and network == base.api_network
            and base.key
            and base.endpoint == ("127.0.0.1", port)
            and not data.get("apiKey")
            and data.get("access", "webui") == "webui"
            and data.get("network", network) == network
            and (not previous or (previous.key == base.key and previous.api_network == network))
        ):
            raise Problem("The GB10 variant must share the original model’s private endpoint.")
        host, shared, key = "127.0.0.1", network, base.key
    else:
        host, shared, key = api_settings(
            data,
            lan_ip=lan_ip,
            network=network,
            registration=registration,
            previous=previous,
        )
    for m in models:
        if previous and m.id == previous.id:
            continue
        if variant_of and m.name == variant_of:
            continue
        if variant_of and m.variant_of == variant_of:
            if (
                not m.managed
                or m.alias != alias
                or m.repo != repo
                or m.key != key
                or m.endpoint != (host, port)
                or m.api_network != shared
            ):
                raise Problem("Verify the other GB10 variant’s pin and private endpoint.")
            if m.profile == profile or (not tuned and m.profile in gb10.PROFILES):
                raise Problem("This GB10 variant already exists. Select it under Variants.")
            continue
        if previous and m.variant_of == previous.name:
            if (
                m.endpoint != (host, port)
                or m.api_network != shared
                or m.key != key
                or m.repo != repo
                or profile != "nemochonk"
            ):
                raise Problem("The GB10 variant uses this model’s endpoint and credentials.")
            continue
        if m.endpoint and m.endpoint[1] == port:
            raise Problem("Choose a port that is not already assigned to another model.")
    if previous:
        info = check_managed(previous)
        if name != previous.name or previous.alias != alias:
            raise Problem("The container name and served ID must stay the same.")
        # A stopped server has no resolved token count for --max-model-len auto.
        previous_context = previous.context
        if previous.profile == "muse_glimmer" and previous_context is None:
            previous_context = "auto"
        if (
            previous.repo == repo
            and previous.profile == profile
            and previous.image == image
            and previous_context == context
            and previous.budget == budget / 100
            and previous.endpoint == (host, port)
            and previous.api_network == shared
            and previous.key == key
            and previous.offline == offline
            and previous.draft_tokens == drafts
            and previous.batch_tokens == batch
            and (
                not keep_parsers
                or (tool, reasoning) == (previous.tool_parser, previous.reasoning_parser)
            )
        ):
            raise Problem("Change a model setting before saving.")
        if (
            image == previous.image
            and docker("image", "inspect", "-f", "{{.Id}}", image) != info["Image"]
        ):
            raise Problem("The local image tag changed. Restore it or choose another image.")
        args = info["Config"]["Cmd"]
        original = server_command(
            previous.repo,
            alias,
            previous.budget,
            previous_context,
            previous.profile,
            drafts=previous.draft_tokens,
            batch=previous.batch_tokens,
            tool=previous.tool_parser if was_manual else "",
            reasoning=previous.reasoning_parser if was_manual else "",
        )
        if args[: len(original)] != original:
            raise Problem("The existing command differs from Switch’s settings. Check Docker.")
        if set(info["NetworkSettings"]["Networks"]) != {previous.api_network or "bridge"}:
            raise Problem("The container network changed. Check Docker before editing.")
        if previous.fixed_adapters and repo != previous.repo:
            raise Problem("Keep the original base model for its startup adapters.")
        existing = info.get("Mounts", [])
        if previous.profile in gb10.PROFILES:
            if not gb10.recognized(info) or not gb10.verified_mounts(existing):
                raise Problem("Verify the pinned GB10 image and mounts before editing.")
            existing = []
        mounts, modules = adapters.preserve_startup(args[len(original) :], existing)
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
        *(
            gb10.docker_options(profile)
            if optimized
            else [
                "--volume",
                "model-webui-cache:/root/.cache/huggingface",
                "--security-opt",
                "no-new-privileges",
                "--log-opt",
                "max-size=20m",
                "--log-opt",
                "max-file=3",
            ]
        ),
        *(["--env", "HF_HUB_OFFLINE=1"] if offline else []),
        "--env",
        "VLLM_NO_USAGE_STATS=1",
        "--env",
        "HF_HUB_DISABLE_TELEMETRY=1",
        "--env",
        "DO_NOT_TRACK=1",
        "--label",
        "model-webui.created=true",
        *(
            ["--label", f"model-webui.profile={profile}"]
            if profile == "tools" or profile in TOOL_PROFILES
            else []
        ),
        *(
            ["--env", "HF_HUB_DOWNLOAD_TIMEOUT=120"]
            if profile in ("nemochonk", "muse_glimmer")
            else []
        ),
        *mounts,
        *(["--network", shared] if shared else []),
        *(
            [
                "--network-alias",
                variant_of,
                "--label",
                "model-webui.variant-of=" + variant_of,
            ]
            if variant_of
            else []
        ),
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
