"""Opt-in browser test against a private Compose project, no GPUs or model weights."""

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

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import adapters
import auth
import runtime
from operations import Operations
from server import SecureServer

FIXTURE = """
const http = require('node:http');
process.on('SIGTERM', () => process.exit(0));
const args = process.argv.slice(2);
const modules = args.filter(a => a.includes('=')).map(a => a.split('=')[0]);
if(modules.includes('broken') || process.env.PENDING) process.exit(1);
http.createServer((req, res) => {
  if(req.url === '/v1/models') return res.end(JSON.stringify({
    data:[{id:'base'}, ...modules.map(id => ({id, parent:'base'}))]}));
  if(req.url === '/metrics') return res.end('vllm:num_requests_running 0');
  if(req.url === '/health') return res.end();
  res.writeHead(404);
  res.end();
}).listen(8000,'0.0.0.0')
"""


def exercise(root, ops, name, peer):
    password = secrets.token_urlsafe(27)
    auth.write_secret(root / "login.json", password, False)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(*auth.create_certificate(root, "127.0.0.1"))
    login = auth.Login(root / "login.json")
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
                page.click("[data-click=settings]")
                compose_path = page.get_by_label("Trusted Compose file")
                expect(compose_path).to_have_value(str(root / "compose.yaml"))
                expect(compose_path).not_to_be_editable()
                page.keyboard.press("Escape")
                page.get_by_role("button", name="Base options").click()
                expect(page.locator("[data-click=edit]")).to_be_disabled()
                expect(page.locator("[data-click=delete]")).to_be_disabled()
                page.keyboard.press("Escape")
                page.get_by_role("button", name="Add LoRA adapter to Base").click()
                expect(page.locator("dialog select.source")).to_be_visible()
                page.keyboard.press("Escape")
                page.get_by_role("button", name="Choose weights for Base").click()
                page.get_by_role("button", name="Add LoRA adapter", exact=True).click()
                page.locator("select.source").select_option("code")
                expect(page.locator(".adapter-meta")).to_contain_text("Rank 32")
                page.get_by_role("button", name="Review changes").click()
                expect(page.locator("dialog")).to_contain_text("Pending environment edits")
                assert not (root / "compose.previous.yaml").exists()
                page.get_by_role("button", name="Cancel", exact=True).click()
                old = runtime.inspect(name)[0]["Id"]
                page.get_by_role("button", name="Base options").click()
                page.get_by_role("button", name="Add LoRA adapter", exact=True).click()
                page.locator("select.source").select_option("code")
                page.get_by_role("button", name="Review changes").click()
                confirm = page.get_by_role("button", name="Save and restart")
                expect(confirm).to_be_visible()
                assert runtime.inspect(name)[0]["Id"] == old
                confirm.click()
                expect(page.locator("#toast")).to_contain_text("Added code", timeout=35000)
                page.get_by_role("button", name="Choose weights for Base").click()
                expect(page.locator("input[value=code]")).to_be_visible()
                expect(page.locator("input[value=before]")).to_be_visible()
                assert runtime.inspect(name)[0]["Id"] != old
                assert runtime.discover()[0][0].restart_policy == "unless-stopped"
                page.keyboard.press("Escape")
                page.get_by_role("button", name="Stop", exact=True).click()
                page.get_by_role("button", name="Stop model", exact=True).click()
                expect(page.locator("#toast")).to_contain_text("Stopped Base")
                page.get_by_role("button", name="Base options").click()
                page.locator("[data-click=edit]").click()
                expect(page.locator("[name=budget]")).to_have_value("30")
                page.fill("[name=budget]", "15")
                page.fill("[name=context]", "8192")
                page.get_by_role("button", name="Review changes").click()
                expect(page.locator("dialog")).to_contain_text("30% → 15%")
                page.get_by_role("button", name="Save changes").click()
                expect(page.locator("#toast")).to_contain_text("Updated " + name, timeout=25000)
                edited = runtime.discover()[0][0]
                assert (edited.status, edited.budget, edited.context) == (
                    "stopped",
                    0.15,
                    8192,
                )
                page.get_by_role("button", name="Start", exact=True).click()
                page.get_by_role("button", name="Start model").click()
                expect(page.locator("#toast")).to_contain_text("Base is ready")
                browser.close()
        finally:
            http.shutdown()
    modified = (root / "compose.yaml").read_text()
    assert (
        "PENDING" in modified and "# keep comment" in modified and "code=/adapters/code" in modified
    )
    assert '"0.30"  # budget' in (root / "compose.previous.yaml").read_text()
    assert '"0.15"  # budget' in modified
    model = runtime.discover()[0][0]
    assert model.lora_rank == 32
    assert model.weights == ["base", "before", "code"]
    ops.job = {}
    data = {
        "action": "save_lora",
        "adapter": {"name": "broken", "source": "org/test"},
        "id": model.id,
    }
    with patch("adapters.resolve", return_value=adapters.Adapter("org/test", "org/model", 8)):
        data["confirmation"] = ops.adapter_preview(data)
        try:
            ops.run(data)
        except runtime.Problem as error:
            assert "Previous configuration restored" in str(error), error
        else:
            raise AssertionError("Bad adapter should trigger rollback")
    assert (root / "compose.yaml").read_text() == modified
    model = runtime.discover()[0][0]
    assert model.weights == ["base", "before", "code"]
    assert model.restart_policy == "unless-stopped"
    ops.run({"action": "stop", "id": model.id})
    data.update(id=model.id, adapter={"name": "offline", "source": "org/test"})
    with patch("adapters.resolve", return_value=adapters.Adapter("org/test", "org/model", 8)):
        data["confirmation"] = ops.adapter_preview(data)
        assert not data["confirmation"]["restart"]
        assert "Start it" in ops.run(data)
    updated = runtime.discover()[0][0]
    assert updated.status == "stopped"
    ops.run({"action": "start", "id": updated.id})
    assert runtime.discover()[0][0].weights == ["base", "before", "code", "offline"]
    ops.run({"action": "stop", "id": updated.id})
    delete = {"action": "delete_compose", "id": updated.id, "confirmName": name}
    delete["confirmation"] = ops.model_preview(delete)
    assert "Deleted" in ops.run(delete)
    assert not runtime.discover()[0]
    assert "  llm:" not in (root / "compose.yaml").read_text()
    assert "  llm:" in (root / "compose.previous.yaml").read_text()
    assert (root / "adapters/code/adapter_model.safetensors").read_bytes() == b"fixture"
    sibling = runtime.inspect(peer["Id"])[0]
    assert (
        sibling["State"]["StartedAt"] == peer["State"]["StartedAt"] and sibling["State"]["Running"]
    )
    print("Compose preview, restart, environment preservation, rollback, edit and delete passed.")


def main(root):
    project = "switch-lora-" + secrets.token_hex(5)
    name = project + "-model"
    folder = root / "adapters" / "code"
    folder.mkdir(parents=True)
    (folder / "adapter_config.json").write_text(
        json.dumps({"r": 32, "peft_type": "LORA", "base_model_name_or_path": "org/model"})
    )
    (folder / "adapter_model.safetensors").write_bytes(b"fixture")
    (root / "server.js").write_text(FIXTURE)
    path = root / "compose.yaml"
    path.write_text(f"""services:
  llm:
    image: node:22-bookworm-slim
    profiles: ["models"]
    restart: "no"
    container_name: {name}
    ports:
      - "127.0.0.1::8000"
    environment:
      EXAMPLE: "keep me"
    volumes:
      - ./adapters:/adapters:ro
      - ./server.js:/app.js:ro
    command:
      - node
      - /app.js
      - --model
      - org/model
      - --served-model-name
      - base
      - --gpu-memory-utilization
      - "0.30"  # budget
      - --max-model-len
      - "4096"
      - --enable-lora
      - --max-lora-rank
      - "16"
      - --lora-modules
      # keep comment
      - before=/adapters/before
      - --max-num-seqs
      - "4"
  peer:
    image: node:22-bookworm-slim
    container_name: {project}-peer
    command: ["node", "-e", "setInterval(()=>0,10000)"]
""")
    cmd = ["docker", "compose", "--profile", "models", "-p", project, "-f", str(path)]
    try:
        subprocess.run(cmd + ["up", "--pull", "never", "-d"], check=True, capture_output=True)
        runtime.docker("update", "--restart", "unless-stopped", name)
        path.write_text(path.read_text().replace("EXAMPLE:", 'PENDING: "defer"\n      EXAMPLE:'))
        peer = runtime.inspect(project + "-peer")[0]
        with (
            patch.object(auth, "CONFIG", root),
            patch.dict(
                os.environ,
                {
                    "VLLM_CONTAINERS": name,
                    "VLLM_RESTORE_SELECTED": "1",
                    "VLLM_COMPOSE_FILE": str(path),
                    "VLLM_ADAPTERS_DIR": str(root / "adapters"),
                },
            ),
        ):
            time.sleep(0.5)
            exercise(root, Operations(root / "history.json", startup_timeout=20), name, peer)
    finally:
        subprocess.run(cmd + ["down", "--timeout", "1"], check=True, capture_output=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        main(Path(temp))
