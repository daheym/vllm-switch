"""NemoChonk profiles for independently pinned GB10 images."""

import json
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
TUNED_IMAGE = "switch-local/mistral5-gb10:d85f0c0-v1"
TUNED_RUNTIME = "mistral5-tuned-v1"
TUNED_CACHE = "model-webui-gb10-d85f0c0"
TUNED = {
    "nemochonk-fast": "GB10 · Fast · MXFP8 with FP8 head",
    "nemochonk-bf16head": "GB10 · BF16 head · MXFP8 with BF16 head",
}
TUNED_CONTEXT = 304640
TUNED_BUDGET = 75
DISABLED = (
    "FlashInferCutedslMxfp8LinearKernel,FlashInferCutlassMxfp8LinearKernel,"
    "MarlinMxfp8LinearKernel,B12xNvFp4W4A16LinearKernel,FlashInferCuteDslNvFp4W4A16LinearKernel,"
    "MarlinNvFp4LinearKernel,MarlinLinearKernel,ConchLinearKernel,CutlassW4A8LinearKernel,MacheteLinearKernel"
)


def pinned(image=IMAGE):
    if image == IMAGE:
        variable, filename = "VLLM_GB10_IMAGE_ID", "gb10-image-id"
    elif image == TUNED_IMAGE:
        variable, filename = "VLLM_GB10_TUNED_IMAGE_ID", "gb10-tuned-image-id"
    else:
        return None
    ident = os.environ.get(variable)
    if ident is None:
        try:
            ident = (Path.home() / ".config/model-webui" / filename).read_text().strip()
        except (OSError, UnicodeError):
            return None
    return ident if re.fullmatch("sha256:[a-f0-9]{64}", ident) else None


def declared(container):
    """Identify a Switch engine for inventory, even if its approval pin is missing."""
    config = container["Config"]
    labels = config.get("Labels") or {}
    if labels.get("model-webui.created") != "true":
        return False
    profile = labels.get("model-webui.profile")
    runtime = labels.get("local.switch.runtime")
    if config["Image"] == TUNED_IMAGE:
        return runtime == TUNED_RUNTIME and profile in TUNED
    return config["Image"] == IMAGE and runtime == RUNTIME and profile in PROFILES


def recognized(container):
    ident = pinned(container["Config"]["Image"])
    return bool(ident and container.get("Image") == ident and declared(container))


def docker_options(profile):
    """Use read-only model metadata and content-addressed blobs, never the Hub token or the Docker socket."""
    disabled = DISABLED
    if profile in TUNED:
        variables = []
    elif profile == "nemochonk-b":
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
    if profile not in TUNED:
        variables.extend(["VLLM_DISABLED_KERNELS=" + disabled, "HF_HOME=/work/hfcache"])
    return [
        "--mount",
        "type=volume,source=model-webui-cache,target=/models/hub/nemo,readonly,"
        "volume-subpath=hub/models--" + CHECKPOINT.replace("/", "--"),
        "--mount",
        "type=volume,source=model-webui-cache,target=/models/hub/blobs,readonly,volume-subpath=hub/blobs",
        "--volume",
        TUNED_CACHE + ":/root/.cache" if profile in TUNED else CACHE + ":/work/cache",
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


def tuned_command(profile, alias):
    """Mirror d85f0c0/engine.sh for the pinned checkpoint, keeping Switch's API ID."""
    if profile not in TUNED:
        raise ValueError("Unsupported profile")
    # Gated DeltaProduct layers in the 40-block pattern of revision 8b1fcd4.
    linear = "|".join(str(i) for i in range(40) if i not in (3, 7, 12, 17, 22, 27, 32, 36))
    prefix = r"re:^language_model\.model\.layers\."
    targets = {
        prefix + rf"({linear})\.self_attn\.(wqkv_gate|o_proj)$": "mxfp8",
        prefix + r"\d+\.mlp\.routed_expert_(down|up)_proj$": "mxfp8",
    }
    if profile == "nemochonk-fast":
        targets[r"re:^language_model\.lm_head$"] = "fp8_per_channel"
    spec = {
        "method": "mtp",
        "num_speculative_tokens": 2,
        "num_speculative_tokens_per_batch_size": [[1, 4, 2], [5, 10, 1]],
        "draft_lm_head_quantization": "nvfp4",
    }
    return [
        SNAPSHOT,
        "--served-model-name",
        alias,
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--config-format",
        "mistral",
        "--tokenizer-mode",
        "mistral",
        "--load-format",
        "mistral",
        "--tool-call-parser",
        "mistral",
        "--reasoning-parser",
        "mistral",
        "--enable-auto-tool-choice",
        "--gpu-memory-utilization",
        str(TUNED_BUDGET / 100),
        "--kv-cache-memory-bytes",
        "17179869184",
        "--max-model-len",
        str(TUNED_CONTEXT),
        "--max-num-seqs",
        "10",
        "--max-num-batched-tokens",
        "8192",
        "--enable-prefix-caching",
        "--enable-chunked-prefill",
        "--kernel-config",
        '{"linear_backend_per_quant":{"mxfp8":"b12x"}}',
        "--speculative-config",
        json.dumps(spec, separators=(",", ":")),
        "--override-generation-config",
        '{"temperature":1.0,"top_p":1.0,"min_p":0.005,"max_new_tokens":65536}',
        "--quantization-config",
        json.dumps({"targets": targets}),
    ]
