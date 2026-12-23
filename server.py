#!/usr/bin/env python3
"""A local dashboard for Docker-hosted vLLM servers. Python 3.10+."""

import argparse
import ipaddress
import json
import logging
import mimetypes
import os
import re
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import adapters
import auth
import gb10
import presets
import runtime
from operations import Operations
from registration import Registration
from runtime import Problem

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
mimetypes.add_type("application/manifest+json", ".webmanifest")
# Browsers can fetch install metadata and icons without a session cookie.
PUBLIC_ASSETS = {
    "/style.css",
    "/mark.svg",
    "/inter.woff2",
    "/manifest.webmanifest",
    "/icon-192.png",
    "/icon-512.png",
    "/icon-maskable.png",
    "/apple-touch-icon.png",
}


class Dashboard(BaseHTTPRequestHandler):
    def send(self, code, payload, cookie=None):
        if isinstance(payload, Path):
            content_type = mimetypes.guess_type(payload.name)[0] or "application/octet-stream"
            body = payload.read_bytes()
        else:
            content_type = "application/json"
            body = json.dumps(payload, allow_nan=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; base-uri 'none'; "
            "frame-ancestors 'none'; object-src 'none'; form-action 'none'",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.handle_api()

    def do_POST(self):
        # Consume small bodies before returning a denial. Otherwise closing a
        # TLS socket with unread data can reset the connection before the 401.
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = -1
        if not 0 <= size <= 4096 or self.headers.get("Transfer-Encoding"):
            return self.send(400, {"error": "Invalid request size."})
        self.handle_api(self.rfile.read(size))

    def handle_api(self, body=None):
        post = body is not None
        path = self.path.partition("?")[0]
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        login = getattr(self.server, "login", None)
        if login:
            valid_host = host in self.server.hosts
            expected_origin = "https://" + host
        else:
            valid_host = re.fullmatch(r"(localhost|127\.0\.0\.1)(:\d{1,5})?", host)
            expected_origin = "http://" + host
        if (
            not valid_host
            or (origin and origin != expected_origin)
            or (
                path.startswith("/api/")
                and (
                    self.headers.get("Sec-Fetch-Site") == "cross-site"
                    or self.headers.get("X-Model-UI") != "1"
                )
            )
        ):
            return self.send(403, {"error": "Invalid dashboard origin or request."})
        ops = self.server.ops
        try:
            if not post and path in PUBLIC_ASSETS:
                return self.send(200, STATIC / path[1:])
            if login:
                cookie = self.headers.get("Cookie", "")
                if not post and path == "/login.js":
                    return self.send(200, STATIC / path[1:])
                if not post and path == "/api/session":
                    return self.send(200, {"setup": login.setup, "signedIn": login.valid(cookie)})
                if not login.valid(cookie) and not (post and path == "/api/login"):
                    if not post and path == "/":
                        return self.send(200, STATIC / "login.html")
                    return self.send(401, {"error": "Please sign in."})
            if post:
                if self.headers.get_content_type() != "application/json":
                    return self.send(415, {"error": "Expected JSON."})
                data = json.loads(body)
                if not isinstance(data, dict):
                    raise ValueError()
                if login and path == "/api/login":
                    return self.send(200, {}, login.login(self.client_address[0], data))
                if login and path == "/api/logout":
                    return self.send(200, {}, login.logout(cookie))
                if login and path == "/api/registration" and ops.registration:
                    ops.registration.configure(data)
                    return self.send(200, ops.registration.status())
                if path == "/api/reasoning/preview" or (
                    path == "/api/action" and data.get("action") == "reasoning"
                ):
                    if not login or not ops.registration:
                        return self.send(403, {"error": "Connect Open WebUI and sign in first."})
                    if path == "/api/reasoning/preview":
                        for model in runtime.discover()[0]:
                            if model.id == data.get("id"):
                                return self.send(200, ops.registration.reasoning(model))
                        raise Problem("Model changed. Refresh and retry.")
                if path == "/api/adapters/inspect":
                    return self.send(200, adapters.resolve(data.get("source")).public())
                if path == "/api/images/parsers":
                    return self.send(200, runtime.image_parsers(data.get("image")))
                if path == "/api/action" and data.get("action") == "variant" and not login:
                    return self.send(403, {"error": "Creating a linked variant requires sign-in."})
                if path == "/api/models/preview" and data.get("action") == "delete":
                    return self.send(200, ops.model_preview(data))
                if path in ("/api/adapters/preview", "/api/models/preview") or (
                    path == "/api/action"
                    and data.get("action") in ("save_lora", "edit_compose", "delete_compose")
                ):
                    if not login:
                        return self.send(403, {"error": "Compose changes require dashboard login."})
                    if path == "/api/adapters/preview":
                        return self.send(200, ops.adapter_preview(data))
                    if path == "/api/models/preview":
                        return self.send(200, ops.model_preview(data))
                if path == "/api/action":
                    return self.send(202, {"job": ops.submit(data)})
                if path == "/api/cancel":
                    ops.abort(data.get("id"))
                    return self.send(200, {})
            elif path == "/api/state":
                return self.send(
                    200,
                    {
                        "login": bool(login),
                        "compose_file": os.environ.get("VLLM_COMPOSE_FILE") if login else None,
                        "reasoning_repos": list(presets.REPOS) if login else [],
                        "tool_profiles": runtime.TOOL_PROFILES,
                        "profiles": gb10.PROFILES if gb10.pinned() else {},
                        "tuned_profiles": gb10.TUNED if gb10.pinned(gb10.TUNED_IMAGE) else {},
                        **ops.state(),
                        **runtime.snapshot(ops.names),
                    },
                )
            elif path == "/api/images":
                images = runtime.images()
                return self.send(
                    200,
                    {
                        "images": images,
                        "nemochonk": runtime.NEMOCHONK_REPO,
                        "gb10": gb10.IMAGE if gb10.IMAGE in images else None,
                    },
                )
            elif path == "/api/adapters":
                return self.send(200, {"adapters": adapters.catalog()})
            elif path in ("/", "/app.js", "/icons.js"):
                return self.send(200, STATIC / ("index.html" if path == "/" else path[1:]))
            self.send(404, {"error": "Not found."})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except auth.LoginError as e:
            self.send(e.status, {"error": str(e)})
        except Problem as e:
            self.send(409 if post else 503, {"error": str(e)})
        except ValueError:
            self.send(400, {"error": "Invalid data."})
        except Exception:
            logger.exception("Dashboard error")
            self.send(500, {"error": "Could not complete the request. Check the service log."})

    def log_message(self, fmt, *args):
        pass


class Redirect(BaseHTTPRequestHandler):
    """The plaintext port accepts navigation only. No dashboard code runs here."""

    def do_GET(self):
        self.send_response(302)
        self.send_header("Location", f"https://{self.server.canonical_host}/")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, fmt, *args):
        pass


class SecureServer(ThreadingHTTPServer):
    def __init__(self, interface, port, context, login, ops):
        self.network = interface.network
        self.context, self.login, self.ops = context, login, ops
        super().__init__((str(interface.ip), port), Dashboard)
        self.canonical_host = f"{interface.ip}:{self.server_port}"
        self.hosts = {self.canonical_host}
        if interface.ip.is_loopback:
            self.hosts.add(f"localhost:{self.server_port}")

    def verify_request(self, request, client_address):
        return ipaddress.ip_address(client_address[0]) in self.network

    def finish_request(self, request, client_address):
        # Perform handshakes in worker threads so idle clients cannot block accept().
        request.settimeout(10)
        try:
            if request.recv(1, socket.MSG_PEEK) != b"\x16":
                Redirect(request, client_address, self)
                return
            with self.context.wrap_socket(request, server_side=True) as tls:
                super().finish_request(tls, client_address)
        except (ssl.SSLError, ConnectionError, TimeoutError):
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "3030")))
    parser.add_argument(
        "--lan",
        type=ipaddress.IPv4Interface,
        help="Private IPv4 address with subnet prefix",
    )
    parser.add_argument(
        "--reset-login",
        action="store_true",
        help="Replace the password with a one-use setup code and exit",
    )
    parser.add_argument(
        "--startup-timeout",
        type=int,
        help="Override the profile's startup timeout in seconds",
    )
    args = parser.parse_args()
    credentials = auth.CONFIG / "login.json"
    if args.reset_login:
        print(auth.enroll(credentials))
        return
    ops = Operations(ROOT / ".data" / "history.json", args.startup_timeout)
    if args.lan:
        if not any(args.lan.network.subnet_of(net) for net in runtime.LAN_NETWORKS):
            parser.error("Use a private LAN IPv4 address and its subnet prefix.")
        if not credentials.exists():
            parser.error("Initialize the login with python3 server.py --reset-login first.")
        login = auth.Login(credentials)
        ops.lan_ip = str(args.lan.ip)
        if target := os.environ.get("OPEN_WEBUI_CONTAINER"):
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", target):
                parser.error("OPEN_WEBUI_CONTAINER must be a Docker container name.")
            ops.registration = Registration(auth.CONFIG / "registration.json", target)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(*auth.create_certificate(auth.CONFIG, args.lan.ip))
        loopback = ipaddress.IPv4Interface("127.0.0.1/8")
        with (
            SecureServer(args.lan, args.port, context, login, ops) as lan,
            SecureServer(loopback, args.port, context, login, ops) as local,
        ):
            threading.Thread(target=local.serve_forever, daemon=True).start()
            print(f"vLLM Switch on https://{lan.canonical_host}", flush=True)
            try:
                lan.serve_forever()
            finally:
                local.shutdown()
        return
    with ThreadingHTTPServer(("127.0.0.1", args.port), Dashboard) as server:
        server.ops = ops
        print(f"vLLM Switch on http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
