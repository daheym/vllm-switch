"""Offline browser test for linked GB10 variants and the preset editor."""

import ipaddress
import os
import secrets
import ssl
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import Mock, patch

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_gb10 import base

import auth
import gb10
import presets
import runtime
from server import SecureServer


def exercise(page, url, password, ops):
    errors = []
    page.on("pageerror", lambda exc: errors.append(type(exc).__name__))
    page.add_init_script("localStorage.setItem('switch.interval','0')")
    page.goto(url)
    page.locator("form [autocomplete=current-password]").fill(password)
    page.locator("form").get_by_role("button").click()
    expect(page.locator("article")).to_have_count(1)
    page.locator("article .more").click()
    page.locator("[data-click=reasoning]").click()
    dialog = page.locator("dialog")
    expect(dialog.locator("input[name=default]:checked")).to_have_value("standard")
    expect(dialog.locator("code").last).to_have_text("max")
    dialog.locator("input[name=label-deep]").fill("Fast")
    dialog.get_by_role("button", name="Publish presets").click()
    expect(dialog.locator("[role=alert]")).to_contain_text("three different")
    dialog.locator("input[name=label-deep]").fill("Detailed")
    dialog.locator("input[value=fast]").check()
    with page.expect_response("**/api/action"):
        dialog.get_by_role("button", name="Publish presets").click()
    data = ops.submit.call_args.args[0]
    assert data["action"] == "reasoning" and data["default"] == "fast"
    assert data["labels"]["deep"] == "Detailed" and data["revision"] == "preview"
    page.locator(".variants").click()
    dialog.locator("[data-variant=id-nemo-gb10]").click()
    expect(page.locator("article [data-click=start]")).to_have_count(0)
    page.locator("article [data-click=switch]").click()
    dialog.locator("input[name=release]").uncheck()
    expect(dialog.locator("[type=submit]")).to_be_disabled()
    dialog.get_by_role("button", name="Cancel").click()
    page.locator("article .more").click()
    page.locator("[data-click=edit]").click()
    expect(dialog.locator("[name=profile]")).to_have_value("nemochonk-e32")
    expect(dialog.locator("[name=port]")).to_have_attribute("readonly", "")
    expect(dialog.locator("[name=access]")).to_have_count(0)
    expect(dialog.locator("[name=draftTokens]")).to_have_value("3")
    expect(dialog.locator("[name=batchTokens]")).to_have_value("8192")
    expect(dialog.locator("[type=submit]")).to_be_disabled()
    dialog.locator("[name=draftTokens]").select_option("2")
    expect(dialog.locator("[type=submit]")).to_be_enabled()
    dialog.locator("[name=batchTokens]").select_option("4096")
    assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
    dialog.locator("[name=profile]").select_option("nemochonk-b")
    expect(dialog.locator("[name=image]")).to_have_value(gb10.IMAGE)
    with page.expect_response("**/api/action"):
        dialog.locator("[type=submit]").click()
    data = ops.submit.call_args.args[0]
    assert (
        data["id"] == "id-nemo-gb10"
        and data["action"] == "edit"
        and data["profile"] == "nemochonk-b"
    )
    assert "apiKey" not in data and data["port"] == 8003
    assert data["draftTokens"] == 2 and data["batchTokens"] == 4096 and data["offline"]
    page.locator("#add").click()
    dialog.locator("#add-adapter").click()
    dialog.locator("[name=profile]").select_option("nemochonk-e")
    assert not dialog.locator("[name=profile]").evaluate("el => el.checkValidity()")
    dialog.locator("[aria-label='Remove adapter']").click()
    assert dialog.locator("[name=profile]").evaluate("el => el.checkValidity()")
    expect(dialog.locator("[name=image]")).to_have_value(gb10.IMAGE)
    expect(dialog.locator("[name=repo]")).to_have_value(gb10.CHECKPOINT)
    expect(dialog.locator("[name=context]")).to_have_value("262144")
    expect(dialog.locator("#add-adapter")).to_be_hidden()
    dialog.locator("[name=profile]").select_option("nemochonk")
    expect(dialog.locator("[name=draftTokens]")).to_be_hidden()
    expect(dialog.locator("[name=batchTokens]")).to_be_disabled()
    expect(dialog.locator("[name=image]")).to_have_value("vllm/vllm-openai:local")
    dialog.locator("[name=profile]").select_option("qwen35")
    expect(dialog.locator("[name=repo]")).to_have_value("Qwen/Qwen3.5-4B")
    expect(dialog.locator("[name=budget]")).to_have_value("15")
    expect(dialog.locator("[name=context]")).to_have_value("131072")
    expect(dialog.locator("[name=draftTokens]")).to_be_hidden()
    profile = dialog.locator("[name=profile]")
    repo = dialog.locator("[name=repo]")
    image = dialog.locator("[name=image]")
    panel = dialog.locator(".parser-fields")
    repo.fill("google/gemma-4-E2B-it")
    expect(profile).to_have_value("gemma4")
    expect(dialog.locator("[name=budget]")).to_have_value("15")
    expect(dialog.locator("[name=context]")).to_have_value("128000")
    expect(panel).to_contain_text("template found")
    panel.locator("summary").click()
    for flag in (
        "--enable-auto-tool-choice",
        "--tool-call-parser gemma4",
        "--reasoning-parser gemma4",
        "--chat-template",
    ):
        expect(panel.locator("pre")).to_contain_text(flag)
    assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
    repo.fill("google/gemma-4-31B-it")
    expect(dialog.locator("[name=budget]")).to_have_value("30")
    dialog.locator("[name=context]").fill("65536")
    repo.fill("google/gemma-4-E2B-it")
    expect(dialog.locator("[name=context]")).to_have_value("65536")
    image.select_option("vllm/vllm-openai:old")
    expect(panel.locator(".warning")).to_contain_text("Missing")
    assert not image.evaluate("el => el.checkValidity()")
    profile.select_option("standard")
    expect(panel).to_be_hidden()
    expect(dialog.locator(".profile-note")).to_contain_text("Tool calling is off")
    assert image.evaluate("el => el.checkValidity()")
    image.select_option("vllm/vllm-openai:local")
    repo.fill("google/gemma-4-31B-it")
    expect(profile).to_have_value("gemma4")
    expect(repo).to_have_value("google/gemma-4-31B-it")
    repo.fill("Qwen/Qwen3.5-4B")
    expect(profile).to_have_value("qwen35")
    expect(panel.locator("pre")).to_contain_text("qwen3_coder")
    repo.fill("org/other-model")
    expect(profile).to_have_value("standard")
    profile.select_option("tools")
    expect(repo).to_have_value("org/other-model")
    tool = dialog.locator("[name=toolParser]")
    assert not tool.evaluate("el => el.checkValidity()")
    tool.select_option("hermes")
    expect(panel.locator("pre")).not_to_contain_text("--reasoning-parser")
    dialog.locator("[name=reasoningParser]").select_option("qwen3")
    expect(panel.locator("pre")).to_contain_text("--reasoning-parser qwen3")
    assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
    with page.expect_response("**/api/action"):
        dialog.locator("[type=submit]").click()
    data = ops.submit.call_args.args[0]
    assert data["action"] == "create" and data["profile"] == "tools"
    assert data["toolParser"] == "hermes" and data["reasoningParser"] == "qwen3"
    assert not errors, errors


def check_muse(page, snapshot, ops):
    dialog = page.locator("dialog")
    page.locator("#add").click()
    profile = dialog.locator("[name=profile]")
    context = dialog.locator("[name=context]")
    image = dialog.locator("[name=image]")
    repo = dialog.locator("[name=repo]")
    expect(image).to_have_value("vllm/vllm-openai:local")
    repo.fill(runtime.MUSE_REPO)
    expect(profile).to_have_value("muse_glimmer")
    expect(image).to_have_value(runtime.MUSE_IMAGE)
    expect(dialog.locator("[name=budget]")).to_have_value("70")
    expect(context).to_have_value("")
    expect(context).to_have_attribute("placeholder", "Auto")
    expect(dialog.locator(".parser-fields")).to_contain_text("Required parsers found")
    dialog.locator(".parser-fields summary").click()
    expect(dialog.locator("pre")).to_contain_text(runtime.MUSE_REPO + "-assistant")
    assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
    profile.select_option("standard")
    expect(image).to_have_value("vllm/vllm-openai:local")
    expect(context).to_have_value("32768")
    repo.fill("org/other")
    profile.select_option("muse_glimmer")
    expect(repo).to_have_value(runtime.MUSE_REPO)
    with page.expect_response("**/api/action"):
        dialog.locator("[type=submit]").click()
    data = ops.submit.call_args.args[0]
    assert (
        data["context"] == "auto" and data["budget"] == 70 and data["image"] == runtime.MUSE_IMAGE
    )
    assert data["profile"] == "muse_glimmer" and "draftTokens" not in data
    muse = base("muse", "muse_glimmer")
    muse.image, muse.repo, muse.alias = runtime.MUSE_IMAGE, runtime.MUSE_REPO, "muse"
    muse.budget, muse.context = 0.7, None
    with patch.dict(snapshot, models=[muse.public()]):
        page.reload()
        page.locator("article .more").click()
        page.locator("[data-click=edit]").click()
        expect(profile).to_have_value("muse_glimmer")
        expect(dialog.locator("[type=submit]")).to_be_disabled()
        context.fill("131072")
        with page.expect_response("**/api/action"):
            dialog.locator("[type=submit]").click()
        data = ops.submit.call_args.args[0]
        assert data["action"] == "edit" and data["context"] == 131072


def check_tuned(page, snapshot):
    stock, alt = snapshot["models"]
    fast = base("nemo-gb10-fast", "nemochonk-fast")
    fast.variant_of = "nemo"
    fast.image = gb10.TUNED_IMAGE
    fast.title = "NemoChonk · GB10 Fast"
    fast.context, fast.budget, fast.draft_tokens = 304640, 0.75, 2
    models = [{**stock, "status": "stopped"}, {**alt, "status": "serving"}, fast.public()]
    with patch.dict(snapshot, models=models):
        page.reload()
        card, dialog = page.locator("article"), page.locator("dialog")
        card.locator(".variants").click()
        dialog.locator("[data-variant=id-nemo-gb10-fast]").click()
        expect(card.locator("[data-click=start]")).to_have_count(0)
        card.locator("[data-click=switch]").click()
        release = dialog.locator("input[name=release]")
        expect(release).to_be_checked()
        expect(release).to_have_value("id-nemo-gb10")
        release.uncheck()
        expect(dialog.locator("[type=submit]")).to_be_disabled()
        dialog.get_by_role("button", name="Cancel").click()
        card.locator(".more").click()
        expect(card.locator("[data-click=edit]")).to_have_count(0)
        card.locator(".menu [data-click=details]").click()
        expect(dialog).to_contain_text("FP8 head")
        page.keyboard.press("Escape")
        card.locator(".variants").click()
        dialog.locator("[data-variant=id-nemo]").click()
        card.locator(".more").click()
        card.locator("[data-click=variant]").click()
        expect(dialog.locator("[name=profile] option")).to_have_count(1)
        expect(dialog.locator("[name=profile]")).to_have_value("nemochonk-bf16head")
        assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
        page.keyboard.press("Escape")


def check_unverified(page, snapshot):
    stock, alt = snapshot["models"]
    models = [
        {**stock, "status": "stopped"},
        {**alt, "status": "running", "managed": False, "unverified": True, "has_key": False},
    ]
    with patch.dict(snapshot, models=models):
        page.reload()
        card = page.locator("article")
        expect(card).to_contain_text("GB10 engine is read-only")
        expect(card.locator("[data-click=stop]")).to_have_count(0)
        card.locator(".more").click()
        expect(
            card.locator("[data-click=edit], [data-click=delete], [data-click=rename]")
        ).to_have_count(0)
        page.keyboard.press("Escape")
        card.locator(".variants").click()
        page.locator("[data-variant=id-nemo]").click()
        expect(card.locator("[data-click=start], [data-click=switch]")).to_have_count(0)
        expect(card).to_contain_text("Restore its approved image pin")


def main():
    with tempfile.TemporaryDirectory() as folder, sync_playwright() as pw:
        root = Path(folder)
        password = secrets.token_urlsafe(24)
        auth.write_secret(root / "login.json", password, False)
        login = auth.Login(root / "login.json")
        cert, key = auth.create_certificate(root, "127.0.0.1")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert, key)
        nss = ["certutil", "-d", f"sql:{root}/.pki/nssdb"]
        (root / ".pki/nssdb").mkdir(parents=True)
        subprocess.run([*nss, "-N", "--empty-password"], check=True)
        subprocess.run(
            [*nss, "-A", "-n", "Switch", "-t", "C,,", "-i", root / auth.CA_EXPORT], check=True
        )
        model = base()
        model.status = "serving"
        model.listed = True
        model.weights = [model.alias]
        model.requests = 0
        model.internal_url = "http://nemo:8000/v1"
        alt = base("nemo-gb10", "nemochonk-e32")
        alt.variant_of = model.name
        alt.image = gb10.IMAGE
        alt.title = "NemoChonk · GB10 E32"
        ops = Mock()
        ops.state.return_value = {
            "job": None,
            "history": [],
            "registration": {"connected": True, "target": "web"},
            "lan_ip": "192.168.10.2",
        }
        ops.registration.reasoning.return_value = {
            "installed": False,
            "revision": "preview",
            "otherControls": 0,
            "menu": presets.build(model.repo, "standard", presets.DEFAULT_LABELS),
        }
        ops.submit.return_value = 1
        snapshot = {
            "models": [model.public(), alt.public()],
            "network": "lab",
            "webui": "https://192.168.10.2:3000",
            "host": "test",
            "gpu": {
                "name": "GB10",
                "total": 120,
                "available": 42,
                "kind": "Unified memory",
                "util": 0,
            },
            "services": {"web": "healthy"},
        }
        with (
            SecureServer(ipaddress.IPv4Interface("127.0.0.1/8"), 0, ctx, login, ops) as http,
            patch("runtime.snapshot", return_value=snapshot),
            patch("runtime.discover", return_value=([model, alt], "web", "lab")),
            patch(
                "runtime.images",
                return_value=[runtime.MUSE_IMAGE, model.image, "vllm/vllm-openai:old", gb10.IMAGE],
            ),
            patch(
                "runtime.image_parsers",
                side_effect=lambda image: {
                    "tools": ["mistral", "hermes", "qwen3_coder", "gemma4", "muse_glimmer"],
                    "reasoning": ["mistral", "qwen3", "gemma4", "muse_glimmer"],
                    "gemma4_template": image == model.image,
                },
            ),
            patch("gb10.pinned", return_value="test"),
            patch("adapters.catalog", return_value=[]),
            pw.chromium.launch(env={**os.environ, "HOME": folder}) as browser,
        ):
            threading.Thread(target=http.serve_forever, daemon=True).start()
            try:
                for width in (1360, 390):
                    pg = browser.new_page(viewport={"width": width, "height": 850})
                    pg.set_default_timeout(6000)
                    exercise(pg, f"https://{http.canonical_host}/", password, ops)
                    check_muse(pg, snapshot, ops)
                    check_tuned(pg, snapshot)
                    check_unverified(pg, snapshot)
                    pg.close()
                    print("Preset and variant browser checks passed at", width)
            finally:
                http.shutdown()


if __name__ == "__main__":
    main()
