"""Fixed GB10 profiles for one local, operator-pinned NemoChonk image."""

import os
import re
from pathlib import Path

IMAGE = "switch-local/mistral5-gb10:340d87d-v1"
RUNTIME = "mistral5-gb10-v1"
CHECKPOINT = "mistralai/NemoChonk-Nano-95B-A7B-Preview"
REVISION = "8b1fcd46eae2d962c3ccdab0d1dc929990ac2a07"
SNAPSHOT = f"/models/hub/nemo/snapshots/{REVISION}"
CACHE = "model-webui-gb10-340d87d"
PROFILES = {
    "nemochonk-e32": "GB10 · E32 · mixed INT4 (group 32)",
    "nemochonk-e": "GB10 · E · mixed INT4 (group 16)",
    "nemochonk-b": "GB10 · B · MXFP8",
}
DISABLED = (
    "FlashInferCutedslMxfp8LinearKernel,FlashInferCutlassMxfp8LinearKernel,"
    "MarlinMxfp8LinearKernel,B12xNvFp4W4A16LinearKernel,FlashInferCuteDslNvFp4W4A16LinearKernel,"
    "MarlinNvFp4LinearKernel,MarlinLinearKernel,ConchLinearKernel,CutlassW4A8LinearKernel,MacheteLinearKernel"
)


def pinned():
    ident = os.environ.get("VLLM_GB10_IMAGE_ID")
    if ident is None:
        try:
            ident = (Path.home() / ".config/model-webui/gb10-image-id").read_text().strip()
        except (OSError, UnicodeError):
            return None
    return ident if re.fullmatch("sha256:[a-f0-9]{64}", ident) else None


def declared(container):
    """Identify a Switch engine for inventory, even if its approval pin is missing."""
    config = container["Config"]
    labels = config.get("Labels") or {}
    return (
        config["Image"] == IMAGE
        and labels.get("local.switch.runtime") == RUNTIME
        and labels.get("model-webui.created") == "true"
        and labels.get("model-webui.profile") in PROFILES
    )


def recognized(container):
    ident = pinned()
    return bool(ident and container.get("Image") == ident and declared(container))


def docker_options(profile):
    """Use read-only model metadata and content-addressed blobs, never the Hub token or the Docker socket."""
    disabled = DISABLED
    if profile == "nemochonk-b":
        variables = ["VLLM_ML5_ONLINE_MXFP8=1", "VLLM_ML5_MXFP8_LM_HEAD=1"]
    elif profile in ("nemochonk-e32", "nemochonk-e"):
        variables = [
            "VLLM_ML5_ONLINE_INT4=1",
            "VLLM_ML5_INT4_LM_HEAD=1",
            "VLLM_ML5_INT4_GROUP_SIZE=" + ("32" if profile == "nemochonk-e32" else "16"),
            "VLLM_ML5_KEEP_ATTN=1",
            "VLLM_ML5_KEEP_LATENT=1",
        ]
        disabled += ",B12xMxfp8LinearKernel,EmulationMxfp8LinearKernel"
    else:
        raise ValueError("Unsupported profile")
    variables.extend(["VLLM_DISABLED_KERNELS=" + disabled, "HF_HOME=/work/hfcache"])
    return [
        "--mount",
        "type=volume,source=model-webui-cache,target=/models/hub/nemo,readonly,"
        "volume-subpath=hub/models--" + CHECKPOINT.replace("/", "--"),
        "--mount",
        "type=volume,source=model-webui-cache,target=/models/hub/blobs,readonly,volume-subpath=hub/blobs",
        "--volume",
        CACHE + ":/work/cache",
        "--label",
        "model-webui.profile=" + profile,
        "--security-opt",
        "no-new-privileges",
        "--log-opt",
        "max-size=20m",
        "--log-opt",
        "max-file=3",
        *(item for var in variables for item in ("--env", var)),
    ]


def verified_mounts(mounts):
    return len(mounts) == 3 and {
        (m.get("Type"), m.get("Destination"), m.get("Name"), m.get("RW")) for m in mounts
    } == {
        ("volume", "/models/hub/nemo", "model-webui-cache", False),
        ("volume", "/models/hub/blobs", "model-webui-cache", False),
        ("volume", "/work/cache", CACHE, True),
    }


def tuning(batch_tokens=8192):
    return [
        "--mm-encoder-attn-backend",
        "TORCH_SDPA",
        "--max-num-seqs",
        "4",
        "--max-num-batched-tokens",
        str(batch_tokens),
    ]
