"""Edit and delete a disposable Switch container with no GPU or model downloads."""

import os
import secrets
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import model_cache
import runtime
from server import Dashboard, Operations, ThreadingHTTPServer


def exercise(page, base, name, history):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.set_default_timeout(12000)
    page.goto(base)
    dialog = page.locator("dialog")
    menu = page.locator(".more")
    expect(page.locator("article")).to_have_count(1)
    expect(page.locator(".status")).to_have_text("Failed")
    before = runtime.inspect(name)[0]
    page.set_viewport_size({"width": 320, "height": 700})
    menu.click()
    page.get_by_role("button", name="Edit model", exact=True).click()
    expect(dialog.locator("[name=budget]")).to_have_value("30")
    expect(dialog.locator("[name=context]")).to_have_value("128000")
    expect(dialog.locator("[name=repo]")).to_have_value("test/model")
    expect(dialog.locator("[name=port]")).to_have_value("18002")
    expect(dialog.locator("option[value=lan]")).to_be_disabled()
    expect(dialog.locator("option[value=webui]")).to_be_disabled()
    expect(dialog.locator("[type=submit]")).to_be_disabled()
    dialog.locator("[name=offline]").check()
    expect(dialog.locator("[type=submit]")).to_be_enabled()
    dialog.locator("[name=budget]").fill("15")
    expect(dialog.locator(".budget-hint")).to_contain_text("18.3 GiB")
    assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
    dialog.locator("[name=context]").fill("32768")
    dialog.locator("[name=port]").fill("18003")
    dialog.get_by_role("button", name="Save changes").click()
    expect(page.locator("#toast")).to_contain_text("Updated " + name)
    expect(page.locator(".status")).to_have_text("Stopped")
    expect(page.locator("article")).to_contain_text("18.3 GiB")
    after = runtime.inspect(name)[0]
    saved = runtime.Model.from_docker(after)
    assert saved.offline
    assert saved.id != before["Id"] and saved.name == saved.alias == name
    assert (saved.context, saved.endpoint, saved.budget) == (
        32768,
        ("127.0.0.1", 18003),
        0.15,
    )
    assert after["Mounts"] == before["Mounts"]
    preview = {"state": "remove", "bytes": 8 * 1024**3, "revisions": 2}
    with patch.object(model_cache.Cleanup, "plan", return_value=preview):
        menu.click()
        page.locator("[data-click=delete]").click()
        expect(dialog.locator(".delete-warning")).to_contain_text("This cannot be undone")
        expect(dialog).to_contain_text("all 2 cached revisions")
        expect(dialog.locator(".delete-size")).to_contain_text("8.0 GiB")
        assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
    expect(dialog.locator("[type=submit]")).to_be_disabled()
    dialog.locator("[name=confirmName]").fill("wrong")
    expect(dialog.locator("[type=submit]")).to_be_disabled()
    dialog.get_by_role("button", name="Cancel").click()
    assert runtime.inspect(name)[0]["Id"] == saved.id
    menu.click()
    page.locator("[data-click=delete]").click()
    expect(dialog).to_contain_text("Any mounted weights will stay on disk")
    dialog.locator("[name=confirmName]").fill(name)
    dialog.get_by_role("button", name="Delete model").click()
    expect(page.locator("#toast")).to_contain_text("Deleted " + name)
    expect(page.locator(".empty")).to_be_visible()
    assert [entry["ok"] for entry in history] == [True, True]
    assert not errors, errors


def exercise_profile(page, base, name):
    """Test the profile with a disposable Node image. No inference or model downloads."""
    page.goto(base)
    page.set_viewport_size({"width": 320, "height": 700})
    page.locator("#add").click()
    dialog = page.locator("dialog")
    profile = dialog.locator("[name=profile]")
    repo = dialog.locator("[name=repo]")
    expect(profile).to_have_value("standard")
    profile.select_option("nemochonk")
    expect(repo).to_have_value(runtime.NEMOCHONK_REPO)
    expect(dialog.locator("[name=name]")).to_have_value("vllm-nemochonk-nano-95b-a7b")
    expect(dialog.locator("[name=budget]")).to_have_value("65")
    expect(dialog.locator("[name=context]")).to_have_value("262144")
    expect(dialog.locator(".profile-note")).to_be_visible()
    assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
    repo.fill("test/model")
    expect(profile).to_have_value("standard")
    expect(dialog.locator("[name=budget]")).to_have_value("30")
    dialog.locator("[name=name]").fill(name)
    repo.fill(runtime.NEMOCHONK_REPO)
    expect(profile).to_have_value("nemochonk")
    expect(dialog.locator("[name=name]")).to_have_value(name)
    dialog.locator("[name=displayName]").fill("Nano <95B> & tools")
    dialog.locator("[name=port]").fill("18005")
    dialog.locator("[type=submit]").click()
    expect(page.locator("#toast")).to_contain_text("Added " + name)
    expect(page.locator("article h2")).to_have_text("Nano <95B> & tools")
    info = runtime.inspect(name)[0]
    assert info["State"]["Status"] == "created"
    assert runtime.option(info["Config"]["Cmd"], "--load-format") == "mistral"
    page.locator(".more").click()
    page.locator("[data-click=edit]").click()
    expect(profile).to_have_value("nemochonk")
    expect(dialog.locator("[type=submit]")).to_be_disabled()
    dialog.locator("[name=context]").fill("65536")
    dialog.locator("[type=submit]").click()
    expect(page.locator("#toast")).to_contain_text("Updated " + name)
    saved = runtime.Model.from_docker(runtime.inspect(name)[0])
    assert saved.profile == "nemochonk" and saved.context == 65536
    page.reload()
    expect(page.locator("article h2")).to_have_text("Nano <95B> & tools")
    page.locator(".more").click()
    page.locator("[data-click=rename]").click()
    expect(dialog.locator("[name=openWebUI]")).to_have_count(0)
    dialog.locator("[name=displayName]").fill("")
    dialog.locator("[type=submit]").click()
    expect(page.locator("article h2")).to_have_text(saved.title)
    assert runtime.inspect(name)[0]["Id"] == saved.id
    runtime.docker("rm", saved.id)


def exercise_access(page, base, name, network):
    """Only inspect published ports on stopped containers. Never open a LAN listener."""
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.set_default_timeout(12000)
    page.goto(base)
    dialog = page.locator("dialog")
    access = dialog.locator("[name=access]")
    key = dialog.locator("[name=apiKey]")
    preview = dialog.locator(".endpoint-preview")
    page.locator("#add").click()
    dialog.locator("[name=repo]").fill("test/model")
    dialog.locator("[name=name]").fill(name)
    expect(access).to_have_value("local")
    expect(key).to_be_hidden()
    access.select_option("webui")
    expect(preview).to_have_text(f"http://{name}:8000/v1")
    access.select_option("lan")
    expect(preview).to_have_text("http://192.168.10.5:8000/v1")
    dialog.locator("[name=port]").fill("18004")
    expect(preview).to_have_text("http://192.168.10.5:18004/v1")
    dialog.locator("[type=submit]").click()
    expect(dialog).to_be_visible()
    assert key.evaluate("input => input.validity.valueMissing")
    dialog.get_by_role("button", name="Generate").click()
    secret = key.input_value()
    assert secret.startswith("sk-") and len(secret) > 32
    page.evaluate("navigator.clipboard.writeText = async value => { window.copied = value }")
    dialog.get_by_role("button", name="Copy new key").click()
    assert page.evaluate("window.copied") == secret
    dialog.locator("[type=submit]").click()
    expect(page.locator("#toast")).to_contain_text("Added " + name)

    def check(mode, ip, shared, expected):
        model = runtime.Model.from_docker(runtime.inspect(name)[0])
        assert model.status == "stopped" and model.access == mode
        assert model.endpoint == (ip, 18004)
        assert model.api_network == shared and model.key == expected
        response = page.request.get(base + "/api/state", headers={"X-Model-UI": "1"})
        assert secret not in response.text() and secret not in page.evaluate(
            "JSON.stringify(localStorage)"
        )
        page.locator(".more").click()
        page.locator("[data-click=edit]").click()
        expect(access).to_have_value(mode)
        expect(key).to_have_value("")
        expect(dialog.locator("[type=submit]")).to_be_disabled()
        return model.id

    def save(ident):
        dialog.locator("[type=submit]").click()
        expect(page.locator("#card-" + ident)).to_have_count(0)
        expect(page.locator("article")).to_have_count(1)

    page.set_viewport_size({"width": 320, "height": 700})
    ident = check("lan", "192.168.10.5", None, secret)
    dialog.locator("[name=network]").check()
    assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
    save(ident)
    ident = check("lan", "192.168.10.5", network, secret)
    access.select_option("webui")
    save(ident)
    ident = check("webui", "127.0.0.1", network, secret)
    access.select_option("local")
    save(ident)
    check("local", "127.0.0.1", None, "")
    page.keyboard.press("Escape")
    assert not errors, errors


def main(root):
    name = "switch-test-" + secrets.token_hex(5)
    label = "model-webui.test=" + name
    docker = runtime.docker
    cache = root / "cache"
    cache.mkdir()
    (cache / "weights").write_text("keep")
    created = []

    def isolated(*args, **kwargs):
        if args[0] == "ps":
            return docker(*args, "--filter", "label=" + label)
        if args[0] == "create":
            cmd = list(args)
            i = cmd.index("--gpus")
            cmd[i : i + 2] = ["--label", label]
            cmd[cmd.index("--volume") + 1] = f"{cache}:/root/.cache/huggingface"
            ident = docker(*cmd, **kwargs)
            created.append(ident)
            return ident
        if args[0] in ("rename", "rm"):
            assert args[1] in created
        return docker(*args, **kwargs)

    try:
        with (
            patch.dict(os.environ, {"VLLM_CONTAINERS": "", "OPEN_WEBUI_CONTAINER": ""}),
            patch.object(runtime, "IMAGE", "node"),
            patch.object(runtime, "docker", side_effect=isolated),
            patch.object(
                runtime,
                "hardware",
                return_value={
                    "kind": "Unified memory",
                    "total": 121.7,
                    "available": 72,
                },
            ),
            ThreadingHTTPServer(("127.0.0.1", 0), Dashboard) as http,
        ):
            runtime.create(
                {
                    "name": name,
                    "repo": "test/model",
                    "port": 18002,
                    "budget": 30,
                    "context": 128000,
                    "image": "node:22-bookworm-slim",
                }
            )
            # The fixture has no test/model script, so the first start fails.
            docker("start", created[0])
            assert docker("wait", created[0]) == "1"
            http.ops = Operations(root / "history.json")
            threading.Thread(target=http.serve_forever, daemon=True).start()
            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch()
                    exercise(
                        browser.new_page(),
                        f"http://127.0.0.1:{http.server_port}/",
                        name,
                        http.ops.history,
                    )
                    assert not docker("ps", "-aq", "--filter", "label=" + label)
                    exercise_profile(
                        browser.new_page(), f"http://127.0.0.1:{http.server_port}/", name
                    )
                    network = name + "-net"
                    discover = runtime.discover

                    def with_network(probe=True):
                        models, webui, _ = discover(probe)
                        return models, webui, network

                    docker("network", "create", "--internal", network)
                    try:
                        http.ops.lan_ip = "192.168.10.5"
                        with patch.object(runtime, "discover", side_effect=with_network):
                            exercise_access(
                                browser.new_page(),
                                f"http://127.0.0.1:{http.server_port}",
                                name,
                                network,
                            )
                    finally:
                        for ident in created:
                            if docker("ps", "-aq", "--filter", "id=" + ident):
                                docker("rm", ident)
                        docker("network", "rm", network)
                    browser.close()
            finally:
                http.shutdown()
            assert not docker("ps", "-aq", "--filter", "label=" + label)
            assert (cache / "weights").read_text() == "keep"
    finally:
        for ident in created:
            if docker("ps", "-aq", "--filter", "id=" + ident):
                docker("rm", ident)
    print("Edit, delete, cache preservation, LAN, localhost and Open WebUI access passed.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        main(Path(directory))
