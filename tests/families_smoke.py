"""Playwright checks for model families with a fake inventory and no Docker calls."""

import json
import sys
import threading
from pathlib import Path
from unittest.mock import Mock, patch

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test_dashboard import fixture

from runtime import pretty
from server import Dashboard, ThreadingHTTPServer


def model(ident, repo, alias, status):
    item = fixture(ident)
    item.repo, item.alias, item.title = repo, alias, pretty(alias)
    item.status = status
    item.weights = [alias, alias + "-adapter"]
    return item.public()


def exercise(page, url, snapshot, submit):
    models, gpu = snapshot["models"], snapshot["gpu"]
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("localStorage.setItem('switch.interval', '0')")
    page.goto(url)
    cards = page.locator("article")
    picker = page.locator(".variants")
    dialog = page.locator("dialog")

    def click(area, label):
        area.get_by_role("button", name=label, exact=True).click()

    def refresh():
        with page.expect_response("**/api/state"):
            click(page, "Refresh status")

    def pattern(card):
        return card.locator(".art path").first.evaluate(
            """path => {
                const style = getComputedStyle(path);
                return [path.getAttribute('d'), style.translate, style.rotate];
            }"""
        )

    # Memory and GPU load are independent. Zero load is a valid reading.
    memory = page.get_by_role("meter", name="Unified memory used")
    utilization = page.get_by_role("meter", name="GPU utilization")
    expect(memory).to_have_attribute("aria-valuenow", "75")
    expect(utilization).to_have_attribute("aria-valuenow", "50")
    meters = page.get_by_role("meter")
    assert meters.evaluate_all("([memory, gpu]) => memory.offsetTop === gpu.offsetTop")
    expect(meters.locator(".warm, .hot")).to_have_count(0)
    gpu.update(available=24, util=90)
    refresh()
    expect(memory.locator(".lit.warm")).to_have_count(1)
    expect(memory.locator(".hot")).to_have_count(0)
    expect(utilization.locator(".lit.hot")).to_have_count(1)
    expect(meters.locator("i:not(.lit):is(.warm,.hot)")).to_have_count(0)
    gpu["util"] = 0
    refresh()
    expect(utilization).to_have_attribute("aria-valuenow", "0")
    expect(utilization.locator(".lit")).to_have_count(0)
    split_width = memory.bounding_box()["width"]
    gpu["util"] = None
    refresh()
    expect(utilization).to_have_count(0)
    assert memory.bounding_box()["width"] > split_width
    gpu["util"] = 100
    refresh()
    expect(utilization).to_have_attribute("aria-valuenow", "100")
    expect(utilization.locator("i:not(.lit)")).to_have_count(0)
    expect(utilization.locator("i:first-child")).to_have_class("lit")
    expect(utilization.locator("i:last-child")).to_have_class("lit hot")

    # A single size and an unrelated model keep their individual cards.
    expect(cards).to_have_count(2)
    expect(picker).to_have_count(0)
    small = page.locator("#card-small")
    small_pattern = pattern(small)
    models.extend(
        [
            model("big", "Qwen/Qwen4-35B-A3B-FP8", "primary", "serving"),
            model("sleep", "/weights/qwen4_8b_AWQ", "standby", "sleeping"),
        ]
    )
    refresh()
    expect(cards).to_have_count(2)
    expect(picker).to_contain_text("3 variants · 1 serving")
    expect(page.locator("#running")).to_have_text("2 of 4 serving")
    big = page.locator("#card-big")
    expect(big).to_be_visible()
    assert pattern(big) != small_pattern

    # Only the busy variant moves, and count changes keep the same animation.
    art = big.locator(".art")
    assert not art.evaluate("svg => svg.getAnimations().length")
    models[2]["requests"] = 1
    refresh()
    expect(big.locator(".requests")).to_have_text("· 1 active")
    motion = art.evaluate_handle("svg => svg.getAnimations()[0]")
    assert motion.evaluate("animation => animation.playState === 'running'")
    assert not page.locator("#card-other .art").evaluate("svg => svg.getAnimations().length")
    models[2]["requests"] = 3
    refresh()
    expect(big.locator(".requests")).to_have_text("· 3 active")
    assert art.evaluate("(svg, motion) => svg.getAnimations().includes(motion)", motion)
    page.emulate_media(reduced_motion="reduce")
    assert not art.evaluate("svg => svg.getAnimations().length")
    page.emulate_media(reduced_motion="no-preference")
    models[2]["requests"] = 0
    refresh()
    expect(big.locator(".requests")).to_be_hidden()
    assert not art.evaluate("svg => svg.getAnimations().length")

    picker.click()
    expect(dialog.locator(".variant")).to_have_count(3)
    expect(dialog).to_contain_text("Sleeping")
    dialog.locator('[data-variant="small"]').click()
    refresh()
    assert pattern(small) == small_pattern
    click(small, "Start")
    expect(dialog.locator("#forecast")).to_contain_text("105%")
    click(dialog, "Cancel")
    # A protected sibling must not cause another family to be stopped instead.
    models[2]["ephemeral"] = True
    refresh()
    click(small, "Switch")
    expect(dialog.locator('[value="big"]')).to_have_count(0)
    expect(dialog.locator('[value="other"]')).not_to_be_checked()
    click(dialog, "Cancel")
    models[2]["ephemeral"] = False
    refresh()
    click(small, "Switch")
    expect(dialog.locator('[value="big"]')).to_be_checked()
    expect(dialog.locator('[value="other"]')).not_to_be_checked()
    expect(dialog.locator("#forecast")).to_contain_text("70%")
    submit.assert_not_called()
    with page.expect_response("**/api/state"):
        click(dialog, "Switch model")
    submit.assert_called_once_with({"action": "switch", "id": "small", "release": ["big"]})

    # Two serving variants still have independent weights and controls.
    models[0]["status"] = "serving"
    refresh()
    expect(picker).to_contain_text("2 serving")
    click(small, "Choose weights for Small")
    dialog.locator('[value="small-adapter"]').check()
    click(dialog, "Save")
    page.evaluate("() => { navigator.clipboard.writeText = async s => { window.copied = s }; }")
    click(small, "Small options")
    click(small, "Copy Pi JSON")
    adapter_entry = {
        "id": "small-adapter",
        "name": "Small · small-adapter",
    }
    assert json.loads(page.evaluate("window.copied")) == adapter_entry
    # Neither the public HTTPS address nor an editable chat link should
    # override a local HTTP provider in Pi.
    snapshot["webui"] = "https://web.invalid:3000"
    page.evaluate("localStorage.setItem('switch.webui', 'https://other.invalid')")
    refresh()
    click(small, "Small options")
    click(small, "Copy Pi JSON")
    assert json.loads(page.evaluate("window.copied")) == adapter_entry
    page.evaluate("localStorage.removeItem('switch.webui')")
    picker.click()
    dialog.locator('[data-variant="big"]').click()
    expect(page.locator("#card-big .weight")).to_have_text("Base model")
    click(page, "Primary options")
    click(page, "Model family")
    dialog.get_by_role("checkbox").check()
    click(dialog, "Save changes")
    page.reload()
    expect(cards).to_have_count(3)
    expect(small.locator(".weight")).to_have_text("small-adapter")
    assert pattern(small) == small_pattern
    expect(picker).to_contain_text("2 variants · 1 serving")

    # The override can be cleared, and a custom name can join a detected family.
    click(page, "Primary options")
    click(page, "Model family")
    dialog.get_by_role("checkbox").uncheck()
    click(dialog, "Save changes")
    expect(cards).to_have_count(2)
    click(page, "Other options")
    click(page, "Model family")
    dialog.locator("[name=family]").fill("Qwen4")
    click(dialog, "Save changes")
    page.reload()
    expect(cards).to_have_count(1)
    expect(picker).to_contain_text("4 variants · 3 serving")
    page.set_viewport_size({"width": 320, "height": 700})
    picker.click()
    dialog.locator('[data-variant="sleep"]').click()
    expect(page.locator("#card-sleep [data-click=start]")).to_have_text("Wake")
    assert meters.evaluate_all("([memory, gpu]) => memory.offsetTop < gpu.offsetTop")
    models.pop()
    refresh()
    expect(picker).to_contain_text("3 variants · 3 serving")
    expect(small).to_be_visible()

    # Quantization alone can distinguish variants, including a served alias.
    models[:] = [
        model("base", "org/Example", "default", "stopped"),
        model("bf16", "org/Example-BF16", "full", "stopped"),
        model("q4", "/models/local", "example-Q4_K_M", "stopped"),
        model("coder", "org/Example-Coder-1.5B", "code", "stopped"),
    ]
    refresh()
    expect(cards).to_have_count(2)
    expect(picker).to_contain_text("3 variants · 0 serving")
    expect(page.locator("#card-coder")).to_be_visible()
    # The preview and clipboard fallback should also inherit Pi's provider.
    name = 'NemoChonk "Nano" <95B> & tools'
    models[:] = [
        {
            **model("nano", "org/NemoChonk", "vllm-nano", "serving"),
            "title": name,
            "profile": "nemochonk",
            "context": 262144,
        }
    ]
    refresh()
    click(page, name + " options")
    click(page, "Model details")
    dialog.locator(".pi-config summary").click()
    preview = dialog.locator(".pi-json").input_value()
    assert json.loads(preview) == {
        "id": "vllm-nano",
        "name": name,
        "contextWindow": 262144,
        "input": ["text", "image"],
        "reasoning": True,
        "thinkingLevelMap": {"off": None, "minimal": None, "medium": None, "max": "max"},
    }
    assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth")
    page.evaluate("() => { navigator.clipboard.writeText = async () => { throw Error() }; }")
    click(dialog, "Copy Pi JSON")
    expect(dialog).to_contain_text("manually")
    expect(dialog.locator(".pi-json")).to_have_value(preview)
    assert dialog.locator(".pi-json").evaluate(
        "el => el.selectionStart === 0 && el.selectionEnd === el.value.length"
    )
    assert submit.call_count == 1
    assert not errors, errors


def main():
    models = [
        model("small", "Qwen/Qwen4-4B", "small", "stopped"),
        model("other", "Qwen/Qwen4.5-4B", "other", "serving"),
    ]
    gpu = {
        "name": "NVIDIA GB10",
        "kind": "Unified memory",
        "total": 120,
        "available": 30,
        "util": 50,
    }
    snapshot = {"models": models, "gpu": gpu, "host": "test"}
    with (
        ThreadingHTTPServer(("127.0.0.1", 0), Dashboard) as http,
        patch("runtime.snapshot", return_value=snapshot),
        sync_playwright() as pw,
    ):
        http.ops = Mock()
        http.ops.state.return_value = {"job": None, "history": []}
        http.ops.submit.return_value = 1
        threading.Thread(target=http.serve_forever, daemon=True).start()
        try:
            browser = pw.chromium.launch()
            exercise(
                browser.new_page(),
                f"http://127.0.0.1:{http.server_port}/",
                snapshot,
                http.ops.submit,
            )
            browser.close()
        finally:
            http.shutdown()
    print("Model family browser checks passed.")


if __name__ == "__main__":
    main()
