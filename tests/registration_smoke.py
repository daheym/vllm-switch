"""Integration with an unmodified local Open WebUI image on a disposable internal network."""

import http.client
import ipaddress
import json
import os
import secrets
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import auth
from operations import Operations
from registration import CONFIGS, KEYS, URLS, OpenWebUI, Registration
from server import SecureServer

FIXTURE = """
const http = require("node:http");
process.on('SIGTERM', () => process.exit(0));
http.createServer((req, res) => {
  if(req.url === '/health') return res.end();
  if(req.headers.authorization !== 'Bearer '+process.env.VLLM_API_KEY) {
    res.writeHead(401);
    return res.end('unauthorized');
  }
  res.setHeader('Content-Type','application/json');
  if(req.url === '/v1/models') return res.end(JSON.stringify({
    object:'list',data:[process.env.MODEL,process.env.MODEL+'-adapter'].map(
      id=>({id,object:'model',owned_by:'local',created:1}))}));
  if(req.url === '/metrics') return res.end('vllm:num_requests_running 0');
  if(req.url === '/v1/chat/completions') return res.end(JSON.stringify({
    id:'test',object:'chat.completion',model:process.env.MODEL+'-adapter',created:1,
    choices:[{index:0,message:{role:'assistant',content:'OK'},finish_reason:'stop'}]}));
  res.writeHead(404);
  res.end();
}).listen(8000,'0.0.0.0')
"""


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def api(ip, path, token=None, body=None):
    client = http.client.HTTPConnection(ip, 8080, timeout=10)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    client.request(
        "GET" if body is None else "POST", path, None if body is None else json.dumps(body), headers
    )
    response = client.getresponse()
    content = response.read()
    client.close()
    if response.status not in (200, 201):
        raise RuntimeError(f"{path} HTTP {response.status}")
    return json.loads(content)


def browser_start(root, ops, key):
    from playwright.sync_api import expect, sync_playwright

    password = secrets.token_urlsafe(27)
    auth.write_secret(root / "login.json", password, False)
    login = auth.Login(root / "login.json")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(*auth.create_certificate(root, "127.0.0.1"))
    with SecureServer(ipaddress.IPv4Interface("127.0.0.1/8"), 0, ctx, login, ops) as http:
        threading.Thread(target=http.serve_forever, daemon=True).start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                page = browser.new_page(ignore_https_errors=True)
                page.set_default_timeout(12000)
                page.goto(f"https://{http.canonical_host}/")
                page.fill("[name=password]", password)
                page.click("[type=submit]")
                expect(page.locator("article")).to_have_count(2)
                page.click("[data-click=settings]")
                page.click("[data-click=connect]")
                page.fill("[name=key]", "bad-key")
                page.click("dialog [type=submit]")
                expect(page.locator("#link-error")).to_contain_text("administrator")
                page.fill("[name=key]", key)
                page.click("dialog [type=submit]")
                expect(page.locator("#toast")).to_contain_text("Open WebUI connected")
                assert key not in page.evaluate("JSON.stringify(localStorage)")
                assert (
                    key
                    not in page.context.request.get(
                        f"https://{http.canonical_host}/api/state", headers={"X-Model-UI": "1"}
                    ).text()
                )
                page.get_by_role("button", name="Start", exact=True).click()
                page.click("dialog [type=submit]")
                expect(page.locator("#toast")).to_contain_text(
                    "Registered in Open WebUI", timeout=30000
                )
                expect(page.locator(".serving")).to_have_count(2)
                page.get_by_role("button", name="Second options").click()
                page.get_by_role("button", name="Rename model").click()
                page.fill("[name=displayName]", "Second Test")
                page.get_by_role("checkbox", name="Also update Open WebUI").check()
                page.get_by_role("button", name="Save name").click()
                expect(page.locator("#toast")).to_contain_text("Display name set to Second Test")
                expect(page.get_by_role("heading", name="Second Test")).to_be_visible()
                browser.close()
        finally:
            http.shutdown()


def exercise(root, server, models):
    link = Registration(root / "link.json", server)
    _, _, ip = link.target()
    for _ in range(120):
        try:
            if api(ip, "/ready"):
                break
        except (OSError, ValueError, RuntimeError, http.client.HTTPException):
            time.sleep(1)
    else:
        raise RuntimeError("Test Open WebUI did not become ready")
    version = api(ip, "/api/version")["version"]
    print("Testing isolated Open WebUI", version, flush=True)
    token = api(
        ip,
        "/api/v1/auths/signup",
        body={"name": "Test", "email": "test@example.org", "password": secrets.token_urlsafe(27)},
    )["token"]
    key = api(ip, "/api/v1/auths/api_key", token, {})["api_key"]
    client = OpenWebUI(ip, key)
    before = client.config()
    assert before[URLS] == ["http://baseline:8000/v1"]
    assert before[KEYS] == ["fixture-key"]
    ops = Operations(root / "history.json", startup_timeout=30, registration=link)
    if "--browser" in sys.argv:
        browser_start(root, ops, key)
    else:
        link.configure({"key": key})
        ops.job = {}
        message = ops.run({"action": "start", "id": models[1]})
        assert "Registered in Open WebUI" in message, message
    ops.job = {}
    after = client.config()
    assert "Already registered" in ops.run({"action": "register", "id": models[0]})
    assert after == client.config()
    assert after[URLS] == before[URLS] + [f"http://{server}-second:8000/v1"]
    assert after[KEYS] == before[KEYS] + ["second-key"]
    assert after[CONFIGS]["0"] == before[CONFIGS]["0"]
    assert after[CONFIGS]["1"]["provider"] == "vllm"
    assert after[CONFIGS]["1"]["model_ids"] == []
    visible = {m["id"]: m["name"] for m in api(ip, "/api/models", token)["data"]}
    assert visible["second"] == ("Second Test" if "--browser" in sys.argv else "Second")
    assert {"first", "first-adapter", "second", "second-adapter"} <= visible.keys(), visible
    # Create and then update a display name without changing the existing IDs,
    # provider settings or adapter names.
    for label in ("First Mini", "First Mini 4B"):
        ops.run({"action": "rename", "id": models[0], "displayName": label, "openWebUI": True})
        rows = {m["id"]: m["name"] for m in api(ip, "/api/models", key)["data"]}
        assert rows["first"] == label and rows["first-adapter"] == "first-adapter"
        assert after == client.config()
    # Test both a pre-existing Compose alias and a Switch-created provider.
    # Simulate opening Open WebUI while one provider is down, then using an
    # API-only client immediately after restart, without another model listing.
    for ident, adapter in zip(models, ("first-adapter", "second-adapter")):
        ops.run({"action": "stop", "id": ident})
        offline = api(ip, "/api/models?refresh=true", key)["data"]
        assert offline and adapter not in {m["id"] for m in offline}
        assert after == client.config()
        assert "Already registered" in ops.run({"action": "start", "id": ident})
        response = api(
            ip,
            "/api/v1/chat/completions",
            key,
            {"model": adapter, "messages": [{"role": "user", "content": "Hello"}]},
        )
        assert response["choices"][0]["message"]["content"] == "OK"
        assert after == client.config()
    link.configure({"disconnect": True})
    assert not link.status()["connected"]
    assert after == client.config()
    print(
        "Registration, model discovery, chat after both restarts and disconnect passed.",
        flush=True,
    )


def main(image):
    server = "switch-test-" + secrets.token_hex(5)
    net = server + "-internal"
    created = []
    docker("network", "create", "--internal", net)
    try:
        for name, key in [("first", "fixture-key"), ("second", "second-key")]:
            created.append(
                docker(
                    "create",
                    "--pull=never",
                    "--network",
                    net,
                    "--name",
                    server + "-" + name,
                    "--network-alias",
                    "baseline" if name == "first" else name,
                    "--label",
                    f"model-webui.created={'true' if name == 'second' else 'false'}",
                    "--init",
                    "-e",
                    "VLLM_API_KEY=" + key,
                    "-e",
                    "MODEL=" + name,
                    "node:22-bookworm-slim",
                    "node",
                    "-e",
                    FIXTURE,
                    "--",
                    "--served-model-name",
                    name,
                )
            )
        docker("start", created[0])
        created.append(
            docker(
                "run",
                "--pull=never",
                "--network",
                net,
                "--name",
                server,
                "--memory=5g",
                "--cpus=2",
                "-d",
                "-e",
                "OFFLINE_MODE=true",
                "-e",
                "ENABLE_OLLAMA_API=false",
                "-e",
                "ENABLE_OPENAI_API=true",
                "-e",
                "ENABLE_API_KEYS=true",
                "-e",
                "AIOHTTP_CLIENT_TIMEOUT_MODEL_LIST=2",
                "-e",
                "WEBUI_AUTH=true",
                "-e",
                "OPENAI_API_BASE_URL=http://baseline:8000/v1",
                "-e",
                "OPENAI_API_KEY=fixture-key",
                "-e",
                'OPENAI_API_CONFIGS={"0":{"enable":true,"tags":["keep"]}}',
                image,
            )
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                os.environ,
                {
                    "VLLM_CONTAINERS": server + "-first," + server + "-second",
                    "OPEN_WEBUI_CONTAINER": server,
                },
            ),
        ):
            exercise(Path(tmp), server, created[:2])
    finally:
        if created:
            docker("rm", "-fv", *created)
        docker("network", "rm", net)


if __name__ == "__main__":
    main(sys.argv[1])
