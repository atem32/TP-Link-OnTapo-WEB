import base64
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import time
from pathlib import Path


class SecretFiles:
    def __init__(self, path: Path):
        self.path = path

    def read(self, name):
        path = self.path / f"{name}.json"
        try:
            with path.open() as handle:
                return json.load(handle)
        except FileNotFoundError:
            return None

    def write(self, name, value):
        fd, scratch = tempfile.mkstemp(dir=self.path, prefix=".secret-")
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(value, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(scratch, self.path / f"{name}.json")
            parent = os.open(self.path, os.O_DIRECTORY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        finally:
            Path(scratch).unlink(missing_ok=True)

    def remove(self, name):
        self.write(name, None)


def password_digest(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024**2)


def store_admin(vault, password):
    if not 14 <= len(password) <= 256:
        raise ValueError("admin_password_length")
    salt = secrets.token_bytes(16)
    vault.write(
        "admin",
        {
            "salt": base64.b64encode(salt).decode(),
            "digest": base64.b64encode(password_digest(password, salt)).decode(),
        },
    )


class Admin:
    def __init__(self, vault):
        self.vault = vault
        self.sessions = {}
        self.authenticated_generation = None
        self.failures = 0
        self.next_login = 0.0

    def check_password(self, password):
        self.authenticated_generation = None
        record = self.vault.read("admin")
        if not record:
            return False
        digest = password_digest(password, base64.b64decode(record["salt"]))
        if not hmac.compare_digest(digest, base64.b64decode(record["digest"])):
            return False
        # The CLI creates a new random salt on every password change. Bind
        # issued sessions to the exact credential that was just verified.
        self.authenticated_generation = record["salt"]
        return True

    def issue(self):
        now = time.monotonic()
        if self.authenticated_generation is None:
            raise RuntimeError("administrator authentication required")
        self.sessions = {key: value for key, value in self.sessions.items() if value[0] > now}
        if len(self.sessions) >= 32:
            self.sessions.pop(next(iter(self.sessions)))
        token = secrets.token_urlsafe(32)
        self.sessions[self.key(token)] = (now + 12 * 3600, self.authenticated_generation)
        self.authenticated_generation = None
        return token

    @staticmethod
    def key(token):
        return hashlib.sha256(token.encode()).digest()

    def valid(self, token):
        if not token:
            return False
        key = self.key(token)
        session = self.sessions.get(key)
        if session is None:
            return False
        if session[0] > time.monotonic() and (self.vault.read("admin") or {}).get("salt") == session[1]:
            return True
        self.sessions.pop(key, None)
        return False

    def revoke(self, token):
        if token:
            self.sessions.pop(self.key(token), None)
