import base64
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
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


class AdminSessionInvalid(Exception):
    pass


class AdminPasswordInvalid(Exception):
    pass


@dataclass(frozen=True)
class AdminRecord:
    salt: str = field(repr=False)
    digest: str = field(repr=False)
    require_password: bool
    generation: str = field(repr=False)

    def valid_password(self, password: str) -> bool:
        digest = password_digest(password, base64.b64decode(self.salt, validate=True))
        return hmac.compare_digest(digest, base64.b64decode(self.digest, validate=True))

    def stored(self) -> dict:
        return {
            "salt": self.salt,
            "digest": self.digest,
            "require_password": self.require_password,
            "generation": self.generation,
        }


def read_admin(vault) -> AdminRecord | None:
    try:
        record = vault.read("admin")
        if not isinstance(record, dict):
            return None
        salt = record["salt"]
        digest = record["digest"]
        if (
            len(base64.b64decode(salt, validate=True)) != 16
            or len(base64.b64decode(digest, validate=True)) != 64
        ):
            return None
        if set(record) == {"salt", "digest"}:
            # 0.5.2 and earlier had no mode. Never infer passwordless access.
            return AdminRecord(salt, digest, True, salt)
        required = record["require_password"]
        generation = record["generation"]
        if (
            set(record) != {"salt", "digest", "require_password", "generation"}
            or type(required) is not bool
            or not isinstance(generation, str)
            or len(base64.b64decode(generation, validate=True)) != 16
        ):
            return None
        return AdminRecord(salt, digest, required, generation)
    except (OSError, KeyError, TypeError, ValueError):
        # A missing/damaged credential or mode record never grants access.
        return None


def fresh_generation() -> str:
    return base64.b64encode(secrets.token_bytes(16)).decode()


def new_record(password, *, require_password=True):
    if not 14 <= len(password) <= 256:
        raise ValueError("admin_password_length")
    salt = secrets.token_bytes(16)
    return AdminRecord(
        base64.b64encode(salt).decode(),
        base64.b64encode(password_digest(password, salt)).decode(),
        require_password,
        fresh_generation(),
    )


@contextmanager
def admin_write_lock(vault):
    # The live service and the local admin CLI both use the same lock. Do not
    # read-modify-write the JSON over a concurrent local password reset.
    fd = os.open(vault.path / ".admin.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def store_admin(vault, password):
    # CLI reset (and a new installation) always restore password protection.
    with admin_write_lock(vault):
        vault.write("admin", new_record(password).stored())


class Admin:
    def __init__(self, vault):
        self.vault = vault
        self.sessions = {}
        self.failures = 0
        self.next_login = 0.0

    def record(self):
        return read_admin(self.vault)

    def authenticate(self, password):
        record = self.record()
        if record is None:
            raise AdminPasswordInvalid()
        if password is None:
            if record.require_password:
                raise AdminPasswordInvalid()
        elif not record.valid_password(password):
            raise AdminPasswordInvalid()
        return record

    def change(self, token, current_password, new_password=None, require_password=None):
        with admin_write_lock(self.vault):
            record = self.record()
            if not self.valid_for(token, record):
                raise AdminSessionInvalid()
            if not record.valid_password(current_password):
                raise AdminPasswordInvalid()
            required = record.require_password if require_password is None else require_password
            updated = (
                new_record(new_password, require_password=required)
                if new_password is not None
                else AdminRecord(record.salt, record.digest, required, fresh_generation())
            )
            self.vault.write("admin", updated.stored())
            return updated

    def issue(self, record, *, invalidate=False):
        if self.record() != record:
            # The local reset won a race after authentication/change. Never
            # issue a valid session for a credential we did not verify.
            raise AdminSessionInvalid()
        now = time.monotonic()
        if invalidate:
            self.sessions.clear()
        else:
            self.sessions = {
                key: value
                for key, value in self.sessions.items()
                if value[0] > now and value[1] == record
            }
        if len(self.sessions) >= 32:
            self.sessions.pop(next(iter(self.sessions)))
        token = secrets.token_urlsafe(32)
        self.sessions[self.key(token)] = (now + 12 * 3600, record)
        return token

    @staticmethod
    def key(token):
        return hashlib.sha256(token.encode()).digest()

    def valid_for(self, token, record):
        if not token or record is None:
            return False
        session = self.sessions.get(self.key(token))
        return bool(session and session[0] > time.monotonic() and session[1] == record)

    def valid(self, token):
        if self.valid_for(token, self.record()):
            return True
        self.revoke(token)
        return False

    def status(self, token=None):
        record = self.record()
        return {
            "require_password": record is None or record.require_password,
            "authenticated": self.valid_for(token, record),
        }

    def revoke(self, token):
        if token:
            self.sessions.pop(self.key(token), None)
