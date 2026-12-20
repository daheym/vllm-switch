"""Resolve LoRA adapters from a trusted local library or public Hugging Face repos."""

from __future__ import annotations

import http.client
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from runtime import Problem

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
RANKS = (1, 8, 16, 32, 64, 128, 256, 320, 512)
MAX_ADAPTERS = 8
CONFIG_LIMIT = 256 * 1024


def valid_name(value):
    return isinstance(value, str) and NAME.fullmatch(value) and ".." not in value


def library():
    directory = os.environ.get("VLLM_ADAPTERS_DIR")
    if not directory:
        return None
    root = Path(directory)
    if not root.is_absolute() or not root.is_dir() or root.resolve() == Path("/"):
        raise Problem("Check the configured adapter directory on the host.")
    return root.resolve()


@dataclass(frozen=True)
class Adapter:
    source: str
    base: str
    rank: int
    directory: Path | None = None

    def public(self):
        return {"source": self.source, "base": self.base, "rank": self.rank}


def metadata(source, config, directory=None):
    if not isinstance(config, dict) or config.get("peft_type") != "LORA":
        raise Problem("Expected a PEFT LoRA adapter.")
    ranks = config.get("rank_pattern") or {}
    rank = config.get("r")
    if (
        not isinstance(ranks, dict)
        or type(rank) is not int
        or not 1 <= rank <= RANKS[-1]
        or any(type(v) is not int or not 1 <= v <= RANKS[-1] for v in ranks.values())
    ):
        raise Problem("Invalid or unsupported LoRA rank.")
    if config.get("use_dora") or config.get("modules_to_save"):
        raise Problem("This adapter needs features outside standard LoRA support.")
    base = config.get("base_model_name_or_path")
    # Training metadata can contain private filesystem paths.
    if not isinstance(base, str) or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)?", base, re.ASCII):
        base = ""
    return Adapter(source, base, max([rank, *ranks.values()]), directory)


def local(root, name):
    if root is None or not valid_name(name):
        raise Problem("Choose an adapter from the local library.")
    folder = root / name
    # Some exported adapters keep the vLLM-compatible weights in a subdirectory.
    for path in (folder / "vllm", folder):
        config, weights = path / "adapter_config.json", path / "adapter_model.safetensors"
        if (
            path.resolve() != path
            or config.is_symlink()
            or weights.is_symlink()
            or not config.is_file()
            or not weights.is_file()
            or not weights.stat().st_size
            or config.stat().st_size > CONFIG_LIMIT
        ):
            continue
        return metadata(name, json.loads(config.read_bytes()), path)
    raise Problem("Expected adapter_config.json and adapter_model.safetensors in the library.")


def catalog():
    root = library()
    if not root:
        return []
    try:
        folders = sorted(root.iterdir())
    except OSError:
        raise Problem("Cannot read the configured LoRA adapter library.") from None
    entries = []
    for folder in folders:
        try:
            if valid_name(folder.name) and not folder.is_symlink() and folder.is_dir():
                entries.append(local(root, folder.name).public())
        except (Problem, OSError, ValueError, RuntimeError):
            continue
    return entries


def hub_json(path, limit):
    # No user-supplied host, redirects, authorization headers or local credentials.
    conn = http.client.HTTPSConnection("huggingface.co", timeout=6)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status != 200:
            raise Problem("Check that the Hugging Face adapter is public and available.")
        data = response.read(limit + 1)
        if len(data) > limit:
            raise Problem("Hugging Face adapter metadata is too large.")
        result = json.loads(data)
        if not isinstance(result, dict):
            raise Problem("Unexpected adapter metadata from Hugging Face.")
        return result
    except (OSError, ValueError, http.client.HTTPException):
        raise Problem("Could not read adapter metadata from Hugging Face.") from None
    finally:
        conn.close()


def resolve(source):
    if not isinstance(source, str):
        raise Problem("Choose a local adapter or a public Hugging Face repository.")
    if "/" not in source:
        try:
            return local(library(), source)
        except (OSError, ValueError, RuntimeError):
            raise Problem("Could not read the local adapter. Check the library.") from None
    parts = source.split("/")
    if len(parts) != 2 or not all(valid_name(p) for p in parts):
        raise Problem("Enter a Hugging Face adapter ID in owner/repository format.")
    info = hub_json("/api/models/" + source, 1_000_000)
    files = {
        f["rfilename"]
        for f in info.get("siblings") or []
        if isinstance(f, dict) and isinstance(f.get("rfilename"), str)
    }
    if info.get("gated") or not {"adapter_config.json", "adapter_model.safetensors"} <= files:
        raise Problem("Choose a public LoRA repo with config and safetensors at its root.")
    return metadata(source, hub_json(f"/{source}/raw/main/adapter_config.json", CONFIG_LIMIT))


def selection(item, base, taken):
    if not isinstance(item, dict):
        raise Problem("Invalid LoRA selection.")
    name = item.get("name")
    if not valid_name(name) or name in taken:
        raise Problem("Give each adapter a unique model ID using letters, digits, dot, - or _.")
    adapter = resolve(item.get("source"))
    matches = adapter.base and adapter.base.casefold() == base.casefold()
    if not matches and item.get("confirmBase") is not True:
        raise Problem("Confirm the adapter's base model before loading it.")
    return name, adapter


def mount(directory, path):
    if any(c in str(directory) for c in (",", '"', "\n")):
        raise Problem("Choose a simpler host path for the adapter library.")
    return ["--mount", f"type=bind,src={directory},dst={path},readonly"]


def startup(items, base, alias):
    """Return Docker mount options and vLLM arguments separately."""
    if not isinstance(items, list) or len(items) > MAX_ADAPTERS:
        raise Problem(f"Choose up to {MAX_ADAPTERS} LoRA adapters.")
    if not items:
        return [], []
    mounts, modules, taken = [], [], {alias, base}
    rank = 0
    for item in items:
        name, adapter = selection(item, base, taken)
        taken.add(name)
        rank = max(rank, adapter.rank)
        path = adapter.source
        if adapter.directory:
            path = f"/adapters/{name}"
            mounts.extend(mount(adapter.directory, path))
        modules.append(f"{name}={path}")
    return mounts, [
        "--enable-lora",
        "--max-lora-rank",
        str(next(r for r in RANKS if r >= rank)),
        "--max-loras",
        str(len(modules)),
        "--lora-modules",
        *modules,
    ]


def preserve_startup(extra, existing):
    """Keep Switch's startup modules without fetching remote metadata again."""
    mounts = []
    unsupported = Problem("Check the original startup adapters and mounts before editing.")
    bindings = {
        m["Destination"]: m for m in existing if m["Destination"] != "/root/.cache/huggingface"
    }
    if extra:
        if (
            not 1 <= len(extra) - 6 <= MAX_ADAPTERS
            or extra[:2] != ["--enable-lora", "--max-lora-rank"]
            or extra[2] not in map(str, RANKS)
            or extra[3:6] != ["--max-loras", str(len(extra) - 6), "--lora-modules"]
        ):
            raise unsupported
        for module in extra[6:]:
            name, _, source = module.partition("=")
            if not valid_name(name):
                raise unsupported
            if source == f"/adapters/{name}":
                binding = bindings.pop(source, None)
                root = library()
                if not binding or binding["Type"] != "bind" or binding["RW"] or not root:
                    raise unsupported
                directory = Path(binding["Source"])
                folder = directory.parent if directory.parent.parent == root else directory
                if folder.parent != root or resolve(folder.name).directory != directory:
                    raise unsupported
                mounts.extend(mount(directory, source))
            elif source.count("/") != 1 or not all(valid_name(p) for p in source.split("/")):
                raise unsupported
    if bindings:
        raise unsupported
    return mounts, extra


def location(model, adapter):
    if not adapter.directory:
        return adapter.source
    if not model.lora_local:
        raise Problem("This container needs the configured library mounted at /adapters.")
    return "/adapters/" + adapter.directory.relative_to(library()).as_posix()


def change(model, item, *, unload=False):
    """Change one adapter on a server that has explicitly opted in to runtime LoRA."""
    if not model.lora_runtime or model.status != "serving" or not model.listed:
        raise Problem("Select a serving model with runtime LoRA enabled and a visible model list.")
    if model.requests:
        raise Problem("Wait for active requests to finish before changing adapters.")
    if unload:
        name = item
        if not valid_name(name) or name not in model.removable:
            raise Problem("Only a live adapter can be unloaded. Refresh and retry.")
        path, body = "/v1/unload_lora_adapter", {"lora_name": name}
    else:
        name, adapter = selection(item, model.repo, {*model.weights, model.alias})
        if adapter.rank > model.lora_rank:
            raise Problem(
                f"Adapter rank {adapter.rank} exceeds the server limit {model.lora_rank}."
            )
        path = "/v1/load_lora_adapter"
        body = {"lora_name": name, "lora_path": location(model, adapter)}
    model.request(path, post=True, body=body)
    model.list_weights()
    if (name in model.weights) == unload:
        raise Problem("vLLM did not confirm the adapter change. Refresh and check Weights.")
    return f"{'Unloaded' if unload else 'Loaded'} {name} on {model.title}."
