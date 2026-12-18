"""One administrator, a one-use enrollment code and in-memory browser sessions."""

import hashlib
import hmac
import json
import os
import secrets
import subprocess
import threading
import time
from http.cookies import CookieError, SimpleCookie
from pathlib import Path

CONFIG = Path.home() / ".config" / "model-webui"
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
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    cert, key = directory / "cert.pem", directory / "key.pem"
    if not cert.exists() and not key.exists():
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-nodes",
                "-sha256",
                "-days",
                "365",
                "-subj",
                "/CN=vLLM Switch",
                "-addext",
                f"subjectAltName=IP:{address},IP:127.0.0.1,DNS:localhost",
                "-addext",
                "basicConstraints=critical,CA:FALSE",
                "-addext",
                "keyUsage=critical,digitalSignature",
                "-addext",
                "extendedKeyUsage=serverAuth",
                "-keyout",
                str(key),
                "-out",
                str(cert),
            ],
            check=True,
        )
        key.chmod(0o600)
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
