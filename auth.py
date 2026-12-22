"""One administrator, a one-use enrollment code and in-memory browser sessions."""

import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import ssl
import subprocess
import tempfile
import threading
import time
from http.cookies import CookieError, SimpleCookie
from pathlib import Path

CONFIG = Path.home() / ".config" / "model-webui"
CA_EXPORT = "vllm-switch-ca.crt"
COOKIE = "__Host-vllm-switch"
LIFETIME = 12 * 60 * 60


def derive(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 600_000).hex()


def write_secret(path, password, setup):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    salt = secrets.token_hex(16)
    record = {"setup": setup, "salt": salt, "hash": derive(password, salt)}
    temp = path.with_suffix(".tmp")
    with os.fdopen(os.open(temp, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600), "w") as file:
        json.dump(record, file)
    temp.replace(path)
    return record


def enroll(path):
    code = secrets.token_urlsafe(16)
    write_secret(path, code, True)
    return code


def create_certificate(directory, address):
    """Keep installed credentials intact. New installations get a single-use local CA."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    cert, key = directory / "cert.pem", directory / "key.pem"
    if cert.exists() or key.exists():
        return cert, key
    address = ipaddress.IPv4Address(address)
    names = ["IP:127.0.0.1", "DNS:localhost"]
    if str(address) != "127.0.0.1":
        names.insert(0, f"IP:{address}")
    request = [
        "openssl",
        "req",
        "-x509",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:P-256",
        "-nodes",
        "-sha256",
    ]
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        work = Path(tmp)
        ca = work / "ca.pem"
        # Only the public CA goes to disk. Pass the signing key through a pipe
        # to OpenSSL once, so the server can never use its TLS key to issue certs.
        signing_key = subprocess.check_output(
            [
                *request,
                "-days",
                "366",
                "-subj",
                f"/CN=vLLM Switch Local CA {secrets.token_hex(4)}",
                "-addext",
                "basicConstraints=critical,CA:TRUE,pathlen:0",
                "-addext",
                "keyUsage=critical,keyCertSign,cRLSign",
                "-keyout",
                "-",
                "-out",
                ca,
            ]
        )
        subprocess.run(
            [
                *request,
                "-CA",
                ca,
                "-CAkey",
                "/dev/stdin",
                "-days",
                "365",
                "-subj",
                "/CN=vLLM Switch",
                "-addext",
                "subjectAltName=" + ",".join(names),
                "-addext",
                "basicConstraints=critical,CA:FALSE",
                "-addext",
                "keyUsage=critical,digitalSignature",
                "-addext",
                "extendedKeyUsage=serverAuth",
                "-keyout",
                work / key.name,
                "-out",
                work / cert.name,
            ],
            input=signing_key,
            check=True,
        )
        del signing_key
        # Keep cert.pem usable as a trust bundle for existing host health checks.
        with (work / cert.name).open("ab") as chain:
            chain.write(ca.read_bytes())
        (work / CA_EXPORT).write_bytes(ssl.PEM_cert_to_DER_cert(ca.read_text()))
        (work / key.name).chmod(0o600)
        (work / CA_EXPORT).replace(directory / CA_EXPORT)
        (work / key.name).replace(key)
        (work / cert.name).replace(cert)
    return cert, key


class LoginError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Login:
    def __init__(self, path):
        self.path = path
        self.record = json.loads(path.read_text())
        self.lock = threading.Lock()
        self.sessions = {}
        self.failures = {}

    @property
    def setup(self):
        return self.record["setup"]

    @staticmethod
    def token(header):
        try:
            jar = SimpleCookie(header)
            return jar[COOKIE].value
        except (CookieError, KeyError):
            return ""

    @staticmethod
    def cookie(token):
        age = LIFETIME if token else 0
        return f"{COOKIE}={token}; Max-Age={age}; Path=/; Secure; HttpOnly; SameSite=Strict"

    def valid(self, header):
        token = self.token(header)
        with self.lock:
            return self.sessions.get(token, 0) > time.monotonic()

    def logout(self, header):
        with self.lock:
            self.sessions.pop(self.token(header), None)
        return self.cookie("")

    def login(self, ip, data):
        with self.lock:
            now = time.monotonic()
            attempts = [t for t in self.failures.get(ip, []) if now - t < 60]
            if len(attempts) >= 5:
                raise LoginError(429, "Too many attempts. Try again in a minute.")
            password, new = data.get("password"), data.get("new")
            if (
                not isinstance(password, str)
                or not password
                or len(password) > 256
                or not hmac.compare_digest(
                    derive(password, self.record["salt"]), self.record["hash"]
                )
            ):
                self.failures[ip] = [*attempts, now]
                raise LoginError(
                    401, "Incorrect setup code." if self.setup else "Incorrect password."
                )
            if self.setup:
                if not isinstance(new, str) or not 12 <= len(new) <= 256 or new == password:
                    raise LoginError(400, "Choose a separate password of 12 to 256 characters.")
                self.record = write_secret(self.path, new, False)
            self.failures.pop(ip, None)
            self.sessions = {key: expiry for key, expiry in self.sessions.items() if expiry > now}
            token = secrets.token_urlsafe(32)
            self.sessions[token] = now + LIFETIME
            return self.cookie(token)
