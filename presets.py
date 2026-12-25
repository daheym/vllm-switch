"""Model-specific Open WebUI reasoning menus. Never accept arbitrary provider parameters."""

from __future__ import annotations

import hashlib
import json

import gb10
from runtime import MUSE_REPO, QWEN35_REPO, Problem

EFFORTS = {
    gb10.CHECKPOINT.lower(): ("low", "high", "max"),
    MUSE_REPO.lower(): ("low", "high", "xhigh"),
    "radixark/qwen4-35b-a3b-nvfp4": ("low", "high", "xhigh"),
    "thinkingmachines/inkling-2-mini": ("low", "high", "max"),
}
KEYS = ("fast", "standard", "deep")
DEFAULT_LABELS = {key: key.title() for key in KEYS}
THINKING = QWEN35_REPO.lower()
REPOS = (*EFFORTS, THINKING)


def defaults(repo):
    if repo.lower() == THINKING:
        return {"fast": "Fast", "standard": "Think"}
    return DEFAULT_LABELS.copy()


def build(repo, default, labels):
    thinking = repo.lower() == THINKING
    if repo.lower() not in REPOS:
        raise Problem("No verified reasoning profile for this base model.")
    keys = tuple(defaults(repo))
    if (
        default not in keys
        or not isinstance(labels, dict)
        or set(labels) != set(keys)
        or not all(
            isinstance(name, str) and name.isprintable() and 1 <= len(name.strip()) <= 32
            for name in labels.values()
        )
        or len({name.strip().casefold() for name in labels.values()}) != len(keys)
    ):
        raise Problem("Choose one default and distinct labels of up to 32 characters.")
    if thinking:
        choices = {k: {"chat_template_kwargs": {"enable_thinking": k == "standard"}} for k in keys}
    else:
        choices = {k: {"reasoning_effort": value} for k, value in zip(keys, EFFORTS[repo.lower()])}
    return {
        "label": "Thinking" if thinking else "Reasoning effort",
        "default": default,
        "options": {key: {"label": labels[key].strip(), "params": choices[key]} for key in keys},
    }


def sets_reasoning(params):
    template = params.get("chat_template_kwargs", {})
    return not isinstance(template, dict) or any(
        k in params or k in template for k in ("reasoning_effort", "enable_thinking")
    )


def preview(model, record):
    """Send only the menu and an opaque revision token to the browser."""
    params = record["params"]
    controls = params.get("model_controls", {})
    custom = params.get("custom_params") or {}
    if not isinstance(controls, dict) or not isinstance(custom, dict):
        raise Problem("Review the existing custom parameters in Open WebUI.")
    if sets_reasoning(params) or sets_reasoning(custom):
        raise Problem("A manual reasoning effort already exists. Review it in Open WebUI.")
    for key, existing in controls.items():
        if key == "reasoning":
            continue
        if not isinstance(existing, dict) or not isinstance(existing.get("options"), dict):
            raise Problem("Review the existing controls in Open WebUI.")
        for choice in existing["options"].values():
            if not isinstance(choice, dict) or not isinstance(choice.get("params"), dict):
                raise Problem("Review the existing options in Open WebUI.")
            if sets_reasoning(choice["params"]):
                raise Problem("Another control sets reasoning effort. Review it in Open WebUI.")
    current = controls.get("reasoning")
    menu = build(model.repo, "standard", defaults(model.repo))
    if "reasoning" in controls:
        conflict = Problem("A custom reasoning control already exists. Kept it unchanged.")
        try:
            labels = {key: current["options"][key]["label"] for key in menu["options"]}
            menu = build(model.repo, current["default"], labels)
        except (KeyError, TypeError, Problem):
            raise conflict from None
        if menu != current:
            raise conflict
    revision = hashlib.sha256(
        json.dumps([model.id, model.alias, record], sort_keys=True).encode()
    ).hexdigest()
    return {
        "revision": revision,
        "installed": current is not None,
        "menu": menu,
        "otherControls": len(controls) - int(current is not None),
    }
