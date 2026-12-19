"""Opt-in browser + real Docker smoke test. Never targets existing containers.

Run from project root with python tests/docker_smoke.py and Playwright installed.
Only the generated names are discoverable by this test's server.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import Dashboard, Operations, ThreadingHTTPServer

STUB = r"""
const http = require("node:http");
process.on('SIGTERM', () => process.exit(0));
let asleep = false;
let adapter;
if (process.env.MODE === 'fail') process.exit(1);
http.createServer((req, res) => {
  const name = process.env.MODE;
  if (req.url === '/sleep?level=1') asleep = true;
  if (req.url === '/wake_up') asleep = false;
  if (req.url === '/health' && name === 'slow') res.statusCode = 503;
  if (req.url === '/is_sleeping') return res.end(JSON.stringify({is_sleeping: asleep}));
  if (req.url === '/v1/models') return res.end(JSON.stringify({
    data:[{id:name, max_model_len:16384}, {id:name+'-adapter',parent:name},
      ...(adapter ? [{id:adapter,parent:name}] : [])]}));
  if (req.url === '/v1/load_lora_adapter' || req.url === '/v1/unload_lora_adapter') {
    let data = '';
    req.on('data', chunk => data += chunk);
    req.on('end', () => {
      const body = JSON.parse(data);
      if (body.lora_name !== 'extra' || req.method !== 'POST' ||
          req.headers['content-type'] !== 'application/json') return res.writeHead(400).end();
      if (req.url === '/v1/load_lora_adapter') {
        if (body.lora_path !== '/adapters/extra') return res.writeHead(400).end();
        adapter = body.lora_name;
      } else adapter = null;
      res.end('OK');
    });
    return;
  }
  if (req.url === '/metrics') return res.end('vllm:num_requests_running 0\nvllm:num_requests_waiting 0\n');
  res.end();
}).listen(8000, '0.0.0.0');
"""


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def exercise(page, base, names):
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda e: errors.append(e.text) if e.type == "error" else None)
    # No links or browser requests outside the test dashboard.
    page.route(
        "**/*",
        lambda route: route.continue_() if route.request.url.startswith(base) else route.abort(),
    )
    page.goto(base)
    page.set_default_timeout(12000)
    expect(page.locator("article")).to_have_count(len(names))
    for name in names.values():
        expect(page.get_by_text(name, exact=True)).to_be_visible()

    def card(mode):
        return page.locator("article").filter(has_text=names[mode])

    def click(area, label):
        area.get_by_role("button", name=label, exact=True).click()

    def message(text):
        expect(page.locator("#toast")).to_contain_text(text, timeout=22000)

    def switch(mode):
        click(card(mode), "Switch")
        click(page, "Switch model")

    expect(card("alpha").locator(".status")).to_have_text("Serving")
    click(card("alpha"), "Choose weights for Alpha")
    click(page, "Load adapter")
    page.locator("dialog select.source").select_option("extra")
    expect(page.locator("dialog")).to_contain_text("Rank 8")
    click(page, "Load adapter")
    message("Loaded extra")
    click(card("alpha"), "Choose weights for Alpha")
    page.locator('input[value="extra"]').check()
    click(page, "Unload selected")
    click(page, "Unload adapter")
    message("Unloaded extra")
    click(card("alpha"), "Choose weights for Alpha")
    expect(page.locator('input[value="extra"]')).to_have_count(0)
    page.locator('input[value="alpha-adapter"]').check()
    expect(page.locator("#unload-lora")).to_be_hidden()
    click(page, "Save")
    page.reload()
    expect(card("alpha").locator(".weight")).to_have_text("alpha-adapter")
    click(card("alpha"), "Alpha options")
    click(page, "Model details")
    expect(page.locator("dialog")).to_contain_text("alpha-adapter")
    page.keyboard.press("Escape")
    click(card("alpha"), "Alpha options")
    click(page, "Sleep")
    click(page, "Sleep")
    message("Offloaded Alpha")
    expect(card("alpha").locator(".status")).to_have_text("Sleeping")
    click(card("alpha"), "Wake")
    click(page.locator("dialog"), "Wake model")
    message("Alpha is ready")
    switch("beta")
    message("Switched to Beta")
    expect(card("alpha").locator(".status")).to_have_text("Stopped")
    expect(card("beta").locator(".status")).to_have_text("Serving")
    switch("fail")
    message("Previous containers restarted")
    page.wait_for_timeout(600)
    click(page, "Refresh status")
    expect(card("beta").locator(".status")).to_have_text("Serving", timeout=8000)
    switch("slow")
    click(page, "Cancel")
    click(page, "Cancel load")
    message("Canceled loading Slow")
    page.wait_for_timeout(600)
    click(page, "Refresh status")
    expect(card("beta").locator(".status")).to_have_text("Serving", timeout=8000)
    expect(card("alpha").get_by_role("button", name="Switch", exact=True)).to_be_visible()
    click(card("alpha"), "Start")
    dialog = page.locator("dialog")
    expect(dialog.locator("input[name=release]")).to_have_count(0)
    expect(dialog).to_contain_text("Beta will keep running.")
    expect(dialog.locator("#forecast")).to_contain_text("60%")
    with page.expect_request("**/api/action") as req:
        click(dialog, "Start model")
    assert req.value.post_data_json == {
        "action": "start",
        "id": card("alpha").get_attribute("data-id"),
    }
    message("Alpha is ready")
    expect(card("beta").locator(".status")).to_have_text("Serving")
    click(card("alpha"), "Serve only")
    click(page, "Stop selected")
    message("Switched to Alpha")
    expect(card("beta").locator(".status")).to_have_text("Stopped")
    click(card("alpha"), "Stop")
    click(page, "Stop model")
    message("Stopped Alpha")
    expect(card("alpha").get_by_role("button", name="Start", exact=True)).to_be_visible()
    expect(card("alpha").get_by_role("button", name="Switch", exact=True)).to_have_count(0)
    click(page, "Activity")
    expect(page.locator("dialog")).to_contain_text("Stopped Alpha")
    assert not errors, errors


def main():
    prefix = "model-webui-test-" + uuid.uuid4().hex[:8] + "-"
    names = {name: prefix + name for name in ("alpha", "beta", "fail", "slow")}
    os.environ["VLLM_CONTAINERS"] = ",".join(names.values())
    library = tempfile.TemporaryDirectory()
    os.environ["VLLM_ADAPTERS_DIR"] = library.name
    directory = Path(library.name) / "extra"
    directory.mkdir()
    (directory / "adapter_config.json").write_text(
        json.dumps({"peft_type": "LORA", "r": 8, "base_model_name_or_path": "test/model"})
    )
    (directory / "adapter_model.safetensors").write_bytes(b"fixture")
    created = []
    try:
        for mode, name in names.items():
            ident = docker(
                "create",
                "--pull=never",
                "--init",
                "--name",
                name,
                "--env",
                "MODE=" + mode,
                "--env",
                "VLLM_ALLOW_RUNTIME_LORA_UPDATING=1",
                "--mount",
                f"type=bind,src={library.name},dst=/adapters,readonly",
                "-p",
                "127.0.0.1::8000",
                "node:22-bookworm-slim",
                "node",
                "-e",
                STUB,
                "--",
                "--model",
                "test/model",
                "--served-model-name",
                mode,
                "--enable-lora",
                "--lora-modules",
                f"{mode}-adapter=/startup",
                "--enable-sleep-mode",
                "--gpu-memory-utilization",
                "0.3",
            )
            created.append(ident)
        docker("start", created[0])
        time.sleep(0.5)
        with (
            tempfile.TemporaryDirectory() as tmp,
            ThreadingHTTPServer(("127.0.0.1", 0), Dashboard) as http,
        ):
            http.ops = Operations(Path(tmp) / "history.json", startup_timeout=45)
            threading.Thread(target=http.serve_forever, daemon=True).start()
            try:
                with sync_playwright() as pw:
                    browser = pw.chromium.launch()
                    exercise(browser.new_page(), f"http://127.0.0.1:{http.server_port}/", names)
                    browser.close()
            finally:
                http.shutdown()
                for item in reversed(http.ops.history):
                    print(item["message"])
    finally:
        if created:
            docker("rm", "--force", *created)
        library.cleanup()
    print("Docker + browser smoke test passed.")


if __name__ == "__main__":
    main()
