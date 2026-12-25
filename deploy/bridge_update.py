#!/usr/bin/python3
"""Root-only, constrained broker for official Bridge releases and local rollback."""

import fcntl
import hashlib
import hmac
import json
import os
import pwd
import re
import secrets
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

ROOT = Path("/opt/tapo-bridge")
STATE = Path("/var/lib/tapo-bridge-updates")
DEPLOY_LOCK = Path("/run/tapo-bridge-deploy/lock")
REPO = "atem32/TP-Link-OnTapo-WEB"
API = f"https://api.github.com/repos/{REPO}"
GITHUB = f"https://github.com/{REPO}/releases/download"
HOSTS = {
    "api.github.com",
    "github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    "github-releases.githubusercontent.com",
}
MIN_VERSION = (0, 5, 0)
VERSION = re.compile(r"(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})\.(?:0|[1-9][0-9]{0,5})")
NONCE = re.compile(r"[a-f0-9]{32}")
DIGEST = re.compile(r"[a-f0-9]{64}")
MAX_ARCHIVE = 50_000_000
MAX_MANIFEST = 65_536
MAX_METADATA = 2_000_000
MAX_LOG = 1_000_000
MAX_REQUEST = 4096
MAX_CHALLENGES = 16
CHALLENGE_SECONDS = 180


class BrokerError(Exception):
    pass


def numeric(version):
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise BrokerError("bridge_version_invalid")
    value = tuple(map(int, version.split(".")))
    if value < MIN_VERSION:
        raise BrokerError("bridge_version_invalid")
    return value


def request_object(line):
    if not line.endswith(b"\n") or len(line) > MAX_REQUEST:
        raise BrokerError("bridge_request_invalid")

    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError()
            value[key] = item
        return value

    try:
        request = json.loads(line, object_pairs_hook=unique)
    except (ValueError, UnicodeError):
        raise BrokerError("bridge_request_invalid") from None
    if not isinstance(request, dict):
        raise BrokerError("bridge_request_invalid")
    action = request.get("action")
    if action in ("status", "check") and set(request) == {"action"}:
        return request
    if (
        action not in ("update", "rollback")
        or set(request) != {"action", "version", "confirmed", "nonce"}
        or request["confirmed"] is not True
        or not isinstance(request["nonce"], str)
        or not NONCE.fullmatch(request["nonce"])
    ):
        raise BrokerError("bridge_request_invalid")
    numeric(request["version"])
    return request


def trusted_dir(path, private=False):
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != 0
        or info.st_mode & (0o077 if private else 0o022)
    ):
        raise BrokerError("bridge_untrusted_path")
    return path


def trusted_file(path, private=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_nlink != 1
            or info.st_mode & (0o077 if private else 0o022)
        ):
            raise BrokerError("bridge_untrusted_path")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def read_limited(handle, maximum):
    data = handle.read(maximum + 1)
    if len(data) > maximum:
        raise BrokerError("bridge_asset_invalid")
    return data


def prepare_state():
    trusted_dir(STATE.parent)
    STATE.mkdir(mode=0o755, exist_ok=True)
    trusted_dir(STATE)
    staged = STATE / "staged"
    staged.mkdir(mode=0o700, exist_ok=True)
    trusted_dir(staged, private=True)


def state_read(name, default):
    try:
        with trusted_file(STATE / name) as handle:
            return json.loads(read_limited(handle, 65_536))
    except FileNotFoundError:
        return default


def state_write(name, value, mode=0o644):
    fd, scratch = tempfile.mkstemp(dir=STATE)
    try:
        with os.fdopen(fd, "w") as handle:
            os.fchmod(handle.fileno(), mode)
            json.dump(value, handle, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(scratch, STATE / name)
        directory = os.open(STATE, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(scratch).unlink(missing_ok=True)


@contextmanager
def locked(path, inherited=False):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise BrokerError("bridge_untrusted_path")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BrokerError("bridge_busy") from None
        if inherited and fd != 9:
            # No unrelated open descriptor may be silently overwritten.
            try:
                os.fstat(9)
            except OSError:
                os.dup2(fd, 9, inheritable=False)
            else:
                raise BrokerError("bridge_busy")
            os.close(fd)
            fd = 9
        yield fd
    finally:
        os.close(fd)


def release(link):
    trusted_dir(ROOT)
    trusted_dir(ROOT / "releases")
    alias = ROOT / link
    info = alias.lstat()
    if not stat.S_ISLNK(info.st_mode) or info.st_uid != 0:
        raise BrokerError("bridge_untrusted_path")
    target = alias.resolve(strict=True)
    if target.parent != ROOT / "releases" or not re.fullmatch(r"release\.[A-Za-z0-9]+", target.name):
        raise BrokerError("bridge_untrusted_path")
    for item in (target, target / "deploy", target / "environments"):
        trusted_dir(item)
    venv = target / "venv"
    if not venv.is_symlink() or venv.lstat().st_uid != 0:
        raise BrokerError("bridge_untrusted_path")
    env = venv.resolve(strict=True)
    if env.parent != target / "environments" or not re.fullmatch(r"base|ontapo-[a-f0-9]{32}", env.name):
        raise BrokerError("bridge_untrusted_path")
    lib = env / "lib/python3.13/site-packages"
    for item in (env, env / "lib", env / "lib/python3.13", lib):
        trusted_dir(item)
    matches = list(lib.glob("tapo_cloud_bridge-*.dist-info"))
    if len(matches) != 1:
        raise BrokerError("bridge_installation_unsupported")
    trusted_dir(matches[0])
    with trusted_file(matches[0] / "METADATA") as handle:
        metadata = BytesParser().parsebytes(read_limited(handle, 1_000_000), headersonly=True)
    version = metadata["Version"]
    numeric(version)
    return target, version


def versions():
    _, current = release("current")
    try:
        _, previous = release("previous")
    except FileNotFoundError:
        if (ROOT / "previous").is_symlink():
            raise BrokerError("bridge_untrusted_path") from None
        previous = None
    return current, previous


def asset_names(version):
    numeric(version)
    return f"tapo-cloud-bridge-v{version}.tar.gz", "SHA256SUMS"


def assert_url(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in HOSTS
        or parsed.port not in (None, 443)
        or (parsed.username is not None or parsed.password is not None or parsed.fragment)
    ):
        raise BrokerError("bridge_download_untrusted")


class Redirects(HTTPRedirectHandler):
    def __init__(self, metadata=False):
        self.metadata = metadata

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        assert_url(newurl)
        # Release metadata must be served by the fixed API endpoint, not
        # a redirect. Asset redirects must remain within artifact storage.
        if self.metadata or urlsplit(newurl).hostname in {"api.github.com", "github.com"}:
            raise BrokerError("bridge_download_untrusted")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url, destination, maximum):
    assert_url(url)
    opener = build_opener(ProxyHandler({}), Redirects(metadata=maximum == MAX_METADATA))
    deadline = time.monotonic() + (12 if maximum == MAX_METADATA else 180)
    request = Request(
        url,
        headers={
            "User-Agent": "Tapo-Bridge-Update",
            "Accept": "application/vnd.github+json"
            if maximum == MAX_METADATA
            else "application/octet-stream",
        },
    )
    digest = hashlib.sha256()
    size = 0
    with opener.open(request, timeout=8 if maximum == MAX_METADATA else 15) as response:
        assert_url(response.geturl())
        if maximum == MAX_METADATA and response.geturl() != url:
            raise BrokerError("bridge_download_untrusted")
        while block := response.read(65_536):
            size += len(block)
            if size > maximum or time.monotonic() > deadline:
                raise BrokerError("bridge_asset_invalid")
            digest.update(block)
            destination.write(block)
    if not size:
        raise BrokerError("bridge_asset_invalid")
    return digest.hexdigest()


def official_release_url(url, suffix):
    # GitHub owner/repository names are ASCII case-insensitive; the rest of
    # the URL must match exactly. Do not normalize paths, ports or queries.
    if not isinstance(url, str):
        return False
    pattern = rf"https://github\.com/(?i:{re.escape(REPO)})/{re.escape(suffix)}"
    return re.fullmatch(pattern, url, re.ASCII) is not None


def release_metadata(version=None):
    import io

    if version is not None:
        numeric(version)
    buffer = io.BytesIO()
    download(
        f"{API}/releases/" + ("latest" if version is None else f"tags/v{version}"), buffer, MAX_METADATA
    )
    data = json.loads(buffer.getvalue())
    if (
        not isinstance(data, dict)
        or data.get("draft") is not False
        or data.get("prerelease") is not False
    ):
        raise BrokerError("bridge_release_invalid")
    tag = data.get("tag_name")
    if not isinstance(tag, str) or not tag.startswith("v"):
        raise BrokerError("bridge_release_invalid")
    found = tag[1:]
    numeric(found)
    if version is not None and found != version:
        raise BrokerError("bridge_release_invalid")
    if not official_release_url(data.get("html_url"), f"releases/tag/v{found}"):
        raise BrokerError("bridge_release_invalid")
    assets = data.get("assets")
    if not isinstance(assets, list):
        raise BrokerError("bridge_release_invalid")
    selected = {}
    for name in asset_names(found):
        values = [asset for asset in assets if isinstance(asset, dict) and asset.get("name") == name]
        if len(values) != 1:
            raise BrokerError("bridge_release_invalid")
        asset = values[0]
        if (
            asset.get("state") != "uploaded"
            or not official_release_url(
                asset.get("browser_download_url"), f"releases/download/v{found}/{name}"
            )
            or type(asset.get("size")) is not int
            or not 0 < asset["size"] <= (MAX_MANIFEST if name == "SHA256SUMS" else MAX_ARCHIVE)
        ):
            raise BrokerError("bridge_release_invalid")
        digest = asset.get("digest")
        if digest is not None and (
            not isinstance(digest, str) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
        ):
            raise BrokerError("bridge_release_invalid")
        selected[name] = asset
    body = data.get("body")
    notes = (
        "".join(char for char in body if char.isprintable() or char in "\n\t")
        .encode("utf-8", errors="ignore")[:8192]
        .decode("utf-8", errors="ignore")
        if isinstance(body, str)
        else None
    )
    return found, selected, notes


def manifest_hash(manifest, name):
    lines = manifest.decode("ascii").splitlines()
    pattern = re.compile(r"([a-fA-F0-9]{64}) [ *](?:\./)?" + re.escape(name))
    values = [match[1].lower() for line in lines if (match := pattern.fullmatch(line))]
    if len(values) != 1:
        raise BrokerError("bridge_checksum_invalid")
    return values[0]


def staged_versions():
    folder = trusted_dir(STATE / "staged", private=True)
    found = []
    for path in folder.iterdir():
        try:
            numeric(path.name)
            trusted_dir(path, private=True)
            archive, manifest = asset_names(path.name)
            with trusted_file(path / archive, private=True) as handle:
                if not 0 < os.fstat(handle.fileno()).st_size <= MAX_ARCHIVE:
                    continue
            with trusted_file(path / manifest, private=True) as handle:
                manifest_hash(read_limited(handle, MAX_MANIFEST), archive)
            found.append(path.name)
        except (BrokerError, OSError, UnicodeError):
            continue
    return found


def select_available(current):
    # A newer root-staged package is an explicit offline operator choice.
    # Do not contact the public provider or replace it with another version.
    staged = [version for version in staged_versions() if numeric(version) > numeric(current)]
    if staged:
        return max(staged, key=numeric), "staged", None, None
    try:
        version, _, notes = release_metadata()
        if numeric(version) > numeric(current):
            return version, "github", notes, None
    except (BrokerError, OSError, ValueError):
        return None, "unavailable", None, "bridge_check_unavailable"
    return None, None, None, None


def stage_package(version, source, directory):
    archive, manifest = asset_names(version)
    results = {}
    names = (manifest, archive)
    if source == "github":
        _, metadata, _ = release_metadata(version)
    elif source == "staged":
        trusted_dir(STATE / "staged", private=True)
        origin = trusted_dir(STATE / "staged" / version, private=True)
    else:
        raise BrokerError("bridge_release_invalid")
    for name in names:
        maximum = MAX_MANIFEST if name == manifest else MAX_ARCHIVE
        with (directory / name).open("xb") as target:
            if source == "github":
                digest = download(metadata[name]["browser_download_url"], target, maximum)
                expected = metadata[name].get("digest")
                if target.tell() != metadata[name]["size"] or (
                    expected is not None and not hmac.compare_digest(expected, f"sha256:{digest}")
                ):
                    raise BrokerError("bridge_checksum_invalid")
            else:
                with trusted_file(origin / name, private=True) as handle:
                    digest_value = hashlib.sha256()
                    while block := handle.read(65_536):
                        if target.tell() + len(block) > maximum:
                            raise BrokerError("bridge_asset_invalid")
                        digest_value.update(block)
                        target.write(block)
                    digest = digest_value.hexdigest()
            target.flush()
            os.fsync(target.fileno())
            results[name] = digest
    expected = manifest_hash((directory / manifest).read_bytes(), archive)
    if not hmac.compare_digest(expected, results[archive]):
        raise BrokerError("bridge_checksum_invalid")
    return directory / archive, expected


def answer(
    *,
    state="idle",
    current=None,
    previous=None,
    available=None,
    nonce=None,
    error=None,
    source=None,
    action=None,
    target=None,
):
    return dict(
        state=state,
        current=current,
        previous=previous,
        available=available,
        nonce=nonce,
        error=error,
        source=source,
        action=action,
        target=target,
        notes=None,
        helper=True,
    )


def get_state():
    result = {**answer(), **state_read("status.json", {})}
    if result["state"] == "running":
        result.update(state="interrupted", error="bridge_update_interrupted")
    return result


def boot_id():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def challenge(current, previous, available, source):
    now = time.monotonic()
    boot = boot_id()
    saved = state_read("challenges.json", {})
    valid = {
        key: value
        for key, value in saved.items()
        if value.get("boot") == boot and value.get("expires", 0) > now
    }
    while len(valid) >= MAX_CHALLENGES:
        del valid[next(iter(valid))]
    nonce = secrets.token_hex(16)
    valid[nonce] = dict(
        current=current,
        previous=previous,
        available=available,
        source=source,
        expires=now + CHALLENGE_SECONDS,
        boot=boot,
    )
    state_write("challenges.json", valid, mode=0o600)
    return nonce


def consume(request, current, previous):
    saved = state_read("challenges.json", {})
    item = saved.pop(request["nonce"], None)
    state_write("challenges.json", saved, mode=0o600)
    if (
        not item
        or item.get("boot") != boot_id()
        or item["expires"] < time.monotonic()
        or item["current"] != current
        or item["previous"] != previous
    ):
        raise BrokerError("bridge_confirmation_expired")
    action, target = request["action"], request["version"]
    expected = item["available"] if action == "update" else item["previous"]
    if (
        target != expected
        or target == current
        or (action == "update" and numeric(target) <= numeric(current))
    ):
        raise BrokerError("bridge_confirmation_expired")
    # No previously issued confirmation survives an accepted mutation.
    state_write("challenges.json", {}, mode=0o600)
    return item


def run_installer(command, environment):
    # Keep one bounded root-private diagnostic log, never exposed by the API.
    fd, scratch = tempfile.mkstemp(dir=STATE, prefix=".installer-")
    try:
        os.fchmod(fd, 0o600)
        os.replace(scratch, STATE / "installer.log")
        with os.fdopen(fd, "wb") as log:
            fd = -1
            with subprocess.Popen(
                command,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                pass_fds=(9,),
            ) as process:
                written = 0
                while block := process.stdout.read(65_536):
                    retained = block[: max(0, MAX_LOG - written)]
                    if retained:
                        log.write(retained)
                        written += len(retained)
                if written >= MAX_LOG:
                    log.write(b"\n[Output truncated at 1 MB]\n")
                log.flush()
                os.fsync(log.fileno())
                if process.wait():
                    raise BrokerError("bridge_install_failed")
    finally:
        if fd >= 0:
            os.close(fd)
        Path(scratch).unlink(missing_ok=True)


def launch(request, current, previous, item, notify):
    action, target = request["action"], request["version"]
    active, version = release("current")
    if version != current:
        raise BrokerError("bridge_confirmation_expired")
    installer = active / "deploy/install.sh"
    with trusted_file(installer) as handle:
        if not os.fstat(handle.fileno()).st_mode & 0o100:
            raise BrokerError("bridge_untrusted_path")
    state = answer(
        state="running",
        current=current,
        previous=previous,
        available=item["available"],
        source=item["source"],
        action=action,
        target=target,
    )
    state_write("status.json", state)
    notify(state)
    result = state.copy()
    try:
        with tempfile.TemporaryDirectory(prefix="operation-", dir=STATE) as folder:
            command = ["/bin/bash", str(installer)]
            if action == "update":
                archive, digest = stage_package(target, item["source"], Path(folder))
                command += ["--archive", str(archive), digest]
            else:
                command.append("--rollback")
            environment = {
                "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                "LANG": "C.UTF-8",
                "TAPO_EXPECT_CURRENT": current,
                "TAPO_EXPECT_TARGET": target,
                "TAPO_DEPLOY_INHERITED_LOCK": "1",
            }
            run_installer(command, environment)
            new_current, new_previous = versions()
            if new_current != target or new_previous != current:
                raise BrokerError("bridge_install_failed")
            result.update(
                state="success", current=new_current, previous=new_previous, available=None, source=None
            )
    except BrokerError as exc:
        result.update(state="failed", error=str(exc))
    except (OSError, ValueError, subprocess.SubprocessError):
        result.update(state="failed", error="bridge_install_failed")
    finally:
        try:
            result["current"], result["previous"] = versions()
        except (OSError, BrokerError):
            result.update(current=None, previous=None)
        state_write("status.json", result)


def dispatch(request, notify):
    prepare_state()
    try:
        with locked(STATE / "broker.lock"):
            current, previous = versions()
            result = get_state()
            result.update(current=current, previous=previous, nonce=None)
            if request["action"] in ("status", "check"):
                if request["action"] == "check":
                    available, source, notes, error = select_available(current)
                    result.update(available=available, source=source, notes=notes)
                    if error:
                        result["error"] = error
                    elif result.get("error") == "bridge_check_unavailable":
                        result["error"] = None
                if result.get("available") and numeric(result["available"]) <= numeric(current):
                    result.update(available=None, source=None, notes=None)
                result["nonce"] = challenge(
                    current, previous, result.get("available"), result.get("source")
                )
                state_write("status.json", {**result, "nonce": None})
                notify(result)
                return
            # Keep the actual installer lock throughout deployment; it will
            # adopt descriptor 9 and verify expected version guards.
            trusted_dir(DEPLOY_LOCK.parent.parent)
            DEPLOY_LOCK.parent.mkdir(mode=0o700, exist_ok=True)
            trusted_dir(DEPLOY_LOCK.parent, private=True)
            with locked(DEPLOY_LOCK, inherited=True):
                current, previous = versions()
                item = consume(request, current, previous)
                launch(request, current, previous, item, notify)
    except BrokerError as exc:
        if str(exc) == "bridge_busy" and request["action"] in ("status", "check"):
            result = state_read("status.json", answer())
            result.update(nonce=None)
            if result.get("state") != "running":
                result["error"] = "bridge_busy"
            notify(result)
        else:
            notify(answer(state="failed", error=str(exc)))


def serve():
    os.umask(0o077)
    if os.geteuid() != 0:
        return 1
    with socket.socket(fileno=os.dup(0)) as conn:
        try:
            _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != pwd.getpwnam("tapo-bridge").pw_uid:
                return 1
            conn.settimeout(4)
            with conn.makefile("rb") as reader:
                request = request_object(reader.readline(MAX_REQUEST + 1))

            sent = False

            def notify(value):
                nonlocal sent
                if sent:
                    return
                sent = True
                try:
                    conn.sendall(json.dumps(value, separators=(",", ":")).encode() + b"\n")
                except OSError:
                    # An accepted mutation outlives the initiating browser.
                    pass

            dispatch(request, notify)
        except BrokerError as exc:
            try:
                conn.sendall(json.dumps(answer(state="failed", error=str(exc))).encode() + b"\n")
            except OSError:
                pass
        except (OSError, ValueError, KeyError, TypeError):
            try:
                conn.sendall(
                    json.dumps(answer(state="failed", error="bridge_update_failed")).encode() + b"\n"
                )
            except OSError:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(serve())
