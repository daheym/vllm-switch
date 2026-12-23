"""Exercise setup and sign-in with a trusted server certificate in a temporary home."""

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

import auth
from server import SecureServer


def exercise(page, url, code):
    password = secrets.token_urlsafe(24)
    page.goto(url)
    assert page.evaluate("isSecureContext")
    form = page.locator("form")
    expect(form.locator("[autocomplete=username]")).to_have_value("admin")
    form.locator("[autocomplete=one-time-code]").fill(code)
    new = form.locator("[autocomplete=new-password]")
    new.first.fill(password)
    new.last.fill(password + "x")
    form.get_by_role("button").click()
    expect(page.get_by_role("alert")).to_contain_text("do not match")
    new.last.fill(password)
    form.get_by_role("button").click()
    expect(page.locator("footer")).to_be_visible()
    expect(page.locator("link[rel=manifest]")).to_have_attribute("href", "/manifest.webmanifest")
    page.get_by_role("button", name="Settings").click()
    # Headless browsers don't offer a native install dialog. Simulate an offer
    # arriving while Settings is open and verify it can be used only once.
    install = page.get_by_role("button", name="Install vLLM Switch")
    offer = """() => {
        const event = new Event('beforeinstallprompt', {cancelable: true});
        event.prompt = () => { window.prompted = true; };
        window.dispatchEvent(event);
        return event.defaultPrevented;
    }"""
    assert page.evaluate(offer)
    install.click()
    assert page.evaluate("window.prompted")
    expect(install).to_be_hidden()
    assert page.evaluate(offer)
    expect(install).to_be_visible()
    page.evaluate("window.dispatchEvent(new Event('appinstalled'))")
    expect(install).to_be_hidden()
    page.get_by_role("button", name="Sign out").click()

    current = form.locator("[autocomplete=current-password]")
    expect(current).to_be_visible()
    expect(form.locator("[type=password]")).to_have_count(1)
    expect(form.locator("[autocomplete=username]")).to_have_value("admin")
    current.fill("incorrect")
    form.get_by_role("button").click()
    expect(page.get_by_role("alert")).to_contain_text("Incorrect password")
    current.fill(password)
    form.get_by_role("button").click()
    expect(page.get_by_role("heading", name="Models")).to_be_visible()


def main():
    with tempfile.TemporaryDirectory() as folder, sync_playwright() as pw:
        root = Path(folder)
        code = auth.enroll(root / "login.json")
        login = auth.Login(root / "login.json")
        cert, key = auth.create_certificate(root, "127.0.0.1")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        # Trust only the public CA in this browser's isolated NSS database.
        db = root / ".pki/nssdb"
        db.mkdir(parents=True)
        nss = ["certutil", "-d", f"sql:{db}"]
        subprocess.run([*nss, "-N", "--empty-password"], check=True)
        subprocess.run(
            [*nss, "-A", "-n", "Switch", "-t", "C,,", "-i", root / auth.CA_EXPORT], check=True
        )
        ops = Mock()
        ops.state.return_value = {"history": [], "job": None}
        snapshot = {"host": "test", "models": [], "gpu": {"name": "test", "total": 0}}
        with (
            SecureServer(ipaddress.IPv4Interface("127.0.0.1/8"), 0, context, login, ops) as http,
            patch("runtime.snapshot", return_value=snapshot),
            pw.chromium.launch(env={**os.environ, "HOME": folder}) as browser,
        ):
            threading.Thread(target=http.serve_forever, daemon=True).start()
            try:
                exercise(browser.new_page(), f"https://{http.canonical_host}/", code)
            finally:
                http.shutdown()


if __name__ == "__main__":
    main()
