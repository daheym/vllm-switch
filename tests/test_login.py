"""Integration checks with a temporary TLS certificate and isolated account."""

import ipaddress
import json
import secrets
import ssl
import struct
import subprocess
import tempfile
import threading
import unittest
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from unittest.mock import Mock, patch

import auth
from server import SecureServer


class LoginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.folder = Path(tmp.name)
        cert, key = auth.create_certificate(cls.folder, "127.0.0.1")
        cls.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.context.load_cert_chain(cert, key)
        cls.client_context = ssl.create_default_context(
            cadata=(cls.folder / auth.CA_EXPORT).read_bytes()
        )

    def test_public_ca_and_separate_server_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cert, key = auth.create_certificate(root, "192.168.1.50")
            ca = root / auth.CA_EXPORT
            files = {path.name: path.read_bytes() for path in root.iterdir()}
            self.assertEqual(set(files), {cert.name, key.name, ca.name})
            self.assertEqual(key.stat().st_mode & 0o777, 0o600)
            ca_pem = ssl.DER_cert_to_PEM_cert(ca.read_bytes())
            self.assertTrue(cert.read_text().endswith(ca_pem))
            self.assertNotIn("PRIVATE KEY", cert.read_text())
            self.assertEqual(
                ssl.create_default_context(cadata=ca.read_bytes()).cert_store_stats()["x509_ca"], 1
            )
            for flag, name in (
                ("-verify_ip", "192.168.1.50"),
                ("-verify_ip", "127.0.0.1"),
                ("-verify_hostname", "localhost"),
            ):
                subprocess.run(
                    [
                        "openssl",
                        "verify",
                        "-x509_strict",
                        "-purpose",
                        "sslserver",
                        "-CAfile",
                        "/dev/stdin",
                        flag,
                        name,
                        cert,
                    ],
                    input=ca_pem.encode(),
                    capture_output=True,
                    check=True,
                )
            auth.create_certificate(root, "192.168.1.50")
            self.assertEqual(files, {path.name: path.read_bytes() for path in root.iterdir()})

    def setUp(self):
        self.path = self.folder / "login.json"
        self.code = auth.enroll(self.path)
        self.login = auth.Login(self.path)
        self.ops = Mock()
        self.ops.state.return_value = {"history": [], "job": None}
        self.http = SecureServer(
            ipaddress.IPv4Interface("127.0.0.1/8"), 0, self.context, self.login, self.ops
        )
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def api(self, path, data=None, cookie="", **headers):
        client = HTTPSConnection(*self.http.server_address, timeout=5, context=self.client_context)
        body = json.dumps(data) if data is not None else None
        client.request(
            "POST" if data is not None else "GET",
            path,
            body=body,
            headers={
                "X-Model-UI": "1",
                "Content-Type": "application/json",
                "Cookie": cookie,
                **headers,
            },
        )
        result = client.getresponse()
        text = result.read()
        client.close()
        return result.status, result.getheader("Set-Cookie"), text

    def test_install_assets_without_session(self):
        def asset(path, mime):
            client = HTTPSConnection(
                *self.http.server_address, timeout=5, context=self.client_context
            )
            client.request("GET", path)
            result = client.getresponse()
            body = result.read()
            client.close()
            self.assertEqual(result.status, 200, path)
            self.assertEqual(result.getheader("Content-Type"), mime)
            return body

        page = asset("/", "text/html")
        self.assertIn(b'rel="manifest" href="/manifest.webmanifest"', page)
        self.assertIn(b'href="/apple-touch-icon.png"', page)
        manifest = json.loads(asset("/manifest.webmanifest", "application/manifest+json"))
        self.assertEqual(manifest["name"], "vLLM Switch")
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["start_url"], "/")
        icons = manifest["icons"]
        sizes = {icon["sizes"] for icon in icons if icon.get("purpose", "any") == "any"}
        self.assertTrue({"192x192", "512x512"} <= sizes)
        for icon in [*icons, {"src": "/apple-touch-icon.png", "sizes": "180x180"}]:
            png = asset(icon["src"], "image/png")
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
            width, height = struct.unpack(">II", png[16:24])
            self.assertEqual(f"{width}x{height}", icon["sizes"])
        self.assertEqual(self.api("/manifest.webmanifest", Host="other.invalid")[0], 403)
        self.assertEqual(self.api("/manifest.webmanifest", {})[0], 401)

    def test_require_login(self):
        self.assertIn(b"login.js", self.api("/")[2])
        for route in ("/app.js", "/icons.js", "/api/state", "/api/images", "/api/adapters"):
            self.assertEqual(self.api(route)[0], 401)
        for route in (
            "/api/action",
            "/api/cancel",
            "/api/registration",
            "/api/adapters/inspect",
            "/api/adapters/preview",
        ):
            self.assertEqual(self.api(route, {})[0], 401)
        self.ops.adapter_preview.assert_not_called()
        self.ops.submit.assert_not_called()
        self.ops.abort.assert_not_called()
        self.ops.registration.configure.assert_not_called()
        self.ops.state.assert_not_called()
        self.assertEqual(self.api("/api/login", {}, Origin="https://other.invalid")[0], 403)
        self.assertEqual(self.api("/", Host="other.invalid")[0], 403)
        self.assertFalse(self.http.verify_request(None, ("10.0.0.1", 1234)))
        client = HTTPConnection(*self.http.server_address, timeout=5)
        client.request("GET", "/")
        result = client.getresponse()
        self.assertEqual(result.status, 302)
        self.assertEqual(result.getheader("Location"), "https://" + self.http.canonical_host + "/")
        self.assertEqual(result.read(), b"")
        client.close()

    @patch("runtime.snapshot", return_value={"models": []})
    def test_setup_and_session(self, snapshot):
        password = secrets.token_urlsafe(24)
        wrong_code = secrets.token_urlsafe(16)
        self.assertEqual(self.api("/api/login", {"password": wrong_code, "new": password})[0], 401)
        self.assertEqual(self.api("/api/login", {"password": self.code, "new": "short"})[0], 400)
        status, cookie, _ = self.api("/api/login", {"password": self.code, "new": password})
        self.assertEqual(status, 200)
        for attr in ("__Host-", "Secure", "HttpOnly", "SameSite=Strict"):
            self.assertIn(attr, cookie)
        cookie = cookie.split(";")[0]
        self.assertNotIn(password, self.path.read_text())
        self.assertNotIn(self.code, self.path.read_text())
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.api("/api/login", {"password": self.code})[0], 401)
        self.assertEqual(self.api("/api/state", cookie=cookie)[0], 200)
        snapshot.assert_called_once()
        self.assertEqual(self.api("/api/logout", {}, cookie)[0], 200)
        self.assertEqual(self.api("/api/state", cookie=cookie)[0], 401)
        self.http.login = auth.Login(self.path)
        self.assertFalse(self.http.login.setup)
        self.assertEqual(self.api("/api/login", {"password": password})[0], 200)

    def test_throttle(self):
        with patch("auth.derive", return_value="invalid"):
            for _ in range(5):
                self.assertEqual(self.api("/api/login", {"password": "no"})[0], 401)
            self.assertEqual(self.api("/api/login", {"password": "no"})[0], 429)
