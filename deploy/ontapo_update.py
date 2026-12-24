#!/usr/bin/python3
"""Narrow privileged controller for installing official OnTapo wheels."""

import fcntl
import json
import os
import pwd
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from email.parser import BytesParser
from pathlib import Path
from runpy import run_path
from urllib.request import ProxyHandler, build_opener

INDEX = run_path(str(Path(__file__).with_name("ontapo_index.py")))
IndexErrorCode = INDEX["IndexErrorCode"]
APP_ROOT = Path("/opt/tapo-bridge")
APP_STATE = Path("/var/lib/tapo-bridge")
STATE = Path("/var/lib/tapo-ontapo")
LOCK = Path("/run/tapo-bridge-deploy/lock")
UNIT = "tapo-bridge.service"
SYSTEMCTL = "/usr/bin/systemctl"
STAGER = "tapo-ontapo-stage"
ENV_PATTERN = re.compile(r"(?:base|ontapo-[0-9a-f]{32})")


class UpdateError(Exception):
    pass


def read(name, default=None):
    try:
        return json.loads((STATE / f"{name}.json").read_text())
    except FileNotFoundError:
        return default


def sync_directory(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write(name, value, mode=0o644):
    fd, scratch = tempfile.mkstemp(dir=STATE, prefix=f".{name}-")
    try:
        with os.fdopen(fd, "w") as file:
            os.fchmod(file.fileno(), mode)
            json.dump(value, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(scratch, STATE / f"{name}.json")
        sync_directory(STATE)
    finally:
        Path(scratch).unlink(missing_ok=True)


def forget(name):
    (STATE / f"{name}.json").unlink(missing_ok=True)
    sync_directory(STATE)


@contextmanager
def locked():
    with LOCK.open("a") as file:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def trusted_release(path):
    path = Path(path).resolve(strict=True)
    if path.parent != APP_ROOT / "releases" or not re.fullmatch(r"release\.[A-Za-z0-9]+", path.name):
        raise UpdateError("ontapo_installation_unsupported")
    for directory in (APP_ROOT, path.parent, path, path / "environments"):
        info = directory.stat()
        if info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISDIR(info.st_mode):
            raise UpdateError("ontapo_installation_unsupported")
    return path


def env_path(release, name):
    if not isinstance(name, str) or not ENV_PATTERN.fullmatch(name):
        raise UpdateError("ontapo_installation_unsupported")
    path = release / "environments" / name
    # The environment directory itself is never a link.
    if path.is_symlink():
        raise UpdateError("ontapo_installation_unsupported")
    return path


def active_environment(release):
    path = (release / "venv").resolve(strict=True)
    if path != env_path(release, path.name) or path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
        raise UpdateError("ontapo_installation_unsupported")
    return path


def installed(path, package):
    matches = list((path / "lib/python3.13/site-packages").glob(f"{package}-*.dist-info/METADATA"))
    if len(matches) != 1:
        raise UpdateError("ontapo_compatibility_failed")
    with matches[0].open("rb") as handle:
        return BytesParser().parse(handle, headersonly=True)["Version"]


def switch(release, name):
    path = env_path(release, name)
    if not path.is_dir() or path.stat().st_uid != 0:
        raise UpdateError("ontapo_installation_unsupported")
    temporary = release / f".venv-{uuid.uuid4().hex}"
    try:
        temporary.symlink_to(Path("environments") / name, target_is_directory=True)
        os.replace(temporary, release / "venv")
        sync_directory(release)
    finally:
        temporary.unlink(missing_ok=True)


def environment_files(root):
    for directory, subdirs, files in os.walk(root, followlinks=False):
        for name in (*subdirs, *files):
            entry = Path(directory) / name
            yield entry, entry.lstat()


def run_stager(*command, stage):
    args = [
        "/usr/bin/systemd-run",
        "--quiet",
        "--wait",
        "--collect",
        f"--unit=tapo-ontapo-stage-{stage.name}-{uuid.uuid4().hex[:8]}",
        f"--property=User={STAGER}",
        f"--property=Group={STAGER}",
        "--property=NoNewPrivileges=yes",
        "--property=ProtectSystem=strict",
        "--property=ProtectHome=yes",
        "--property=PrivateTmp=yes",
        "--property=RestrictAddressFamilies=AF_UNIX",
        f"--property=InaccessiblePaths=-/run/systemd/private -/run/dbus/system_bus_socket -/run/tapo-ontapo-update.sock {APP_STATE}",
        f"--property=ReadWritePaths={stage}",
        "--property=RuntimeMaxSec=90",
        "--property=KillMode=control-group",
        "--property=StandardOutput=null",
        "--property=StandardError=null",
        "--setenv=HOME=/nonexistent",
        "--setenv=PIP_CONFIG_FILE=/dev/null",
        "--",
        *map(str, command),
    ]
    completed = subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=110)
    return completed.returncode == 0


def stage_environment(release, source, target, version):
    stage_account = pwd.getpwnam(STAGER)
    with tempfile.TemporaryDirectory(prefix="download-", dir=STATE) as folder:
        folder = Path(folder)
        wheel, digest = INDEX["download_wheel"](version, folder)
        requirements = folder / "wheel.txt"
        requirements.write_text(f"{wheel.as_uri()} --hash=sha256:{digest}\n")
        folder.chmod(0o755)
        wheel.chmod(0o644)
        requirements.chmod(0o644)

        shutil.copytree(source, target, symlinks=True)
        if target != env_path(release, target.name):
            raise UpdateError("ontapo_installation_unsupported")
        links = {}
        # Repoint console scripts copied from the old environment. The main
        # service itself starts the module directly using the selected Python.
        for script in (target / "bin").iterdir():
            if script.is_symlink() or not script.is_file():
                continue
            with script.open("rb") as handle:
                first = handle.readline(4096)
                if first.startswith(b"#!" + os.fsencode(source) + b"/bin/"):
                    script.write_bytes(
                        first.replace(os.fsencode(source), os.fsencode(target), 1) + handle.read()
                    )
        for entry, info in environment_files(target):
            if stat.S_ISLNK(info.st_mode):
                links[entry.relative_to(target)] = os.readlink(entry)
            os.chown(entry, stage_account.pw_uid, stage_account.pw_gid, follow_symlinks=False)
        os.chown(target, stage_account.pw_uid, stage_account.pw_gid)
        python = target / "bin/python"
        if not run_stager(
            python,
            "-I",
            "-m",
            "pip",
            "--isolated",
            "--disable-pip-version-check",
            "install",
            "--no-deps",
            "--no-index",
            "--only-binary=:all:",
            "--require-hashes",
            "--no-cache-dir",
            "--no-input",
            "--force-reinstall",
            "-r",
            requirements,
            stage=target,
        ):
            raise UpdateError("ontapo_stage_failed")
        if not run_stager(python, "-I", "-m", "pip", "--isolated", "check", stage=target):
            raise UpdateError("ontapo_dependencies_failed")
        if not run_stager(python, "-I", "-m", "tapo_bridge.ontapo_compat", version, stage=target):
            raise UpdateError("ontapo_compatibility_failed")

        # systemd has stopped both the processes and their control groups.
        # Seal a validated tree. Do not follow links or touch other directories.
        for entry, info in environment_files(target):
            if stat.S_ISLNK(info.st_mode):
                if links.get(entry.relative_to(target)) != os.readlink(entry):
                    raise UpdateError("ontapo_unsafe_environment")
            elif not stat.S_ISDIR(info.st_mode) and not (
                stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            ):
                raise UpdateError("ontapo_unsafe_environment")
        for entry, info in environment_files(target):
            os.chown(entry, 0, 0, follow_symlinks=False)
            if not stat.S_ISLNK(info.st_mode):
                entry.chmod(0o755 if info.st_mode & 0o111 else 0o644, follow_symlinks=False)
        os.chown(target, 0, 0)
        target.chmod(0o755)


def systemctl(*args, check=True):
    return (
        subprocess.run(
            (SYSTEMCTL, *args),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=55,
            check=check,
        ).returncode
        == 0
    )


def health_endpoint(path=Path("/etc/tapo-bridge/bridge.env")):
    # Match the installer's simple EnvironmentFile assignments (including
    # quoted values and repeated keys). Never evaluate the file as shell.
    config = {}
    if path.exists():
        for line in path.read_text().splitlines():
            match = re.fullmatch(r"\s*TAPO_(BIND|PORT)\s*=\s*(.*?)\s*", line)
            if match:
                value = match[2]
                if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
                    value = value[1:-1]
                config[match[1]] = value
    bind = config.get("BIND") or "127.0.0.1"
    port = config.get("PORT") or "8080"
    if not re.fullmatch(r"[a-zA-Z0-9.:-]+", bind) or not re.fullmatch(r"[0-9]{1,5}", port):
        raise ValueError("Invalid configured listener")
    if not 1 <= int(port) <= 65535:
        raise ValueError("Invalid configured listener")
    bind = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(bind, bind)
    if ":" in bind:
        bind = f"[{bind}]"
    return f"http://{bind}:{port}/healthz"


def healthy(version):
    opener = build_opener(ProxyHandler({}), INDEX["NoRedirect"]())
    until = time.monotonic() + 40
    good_once = False
    while time.monotonic() < until:
        try:
            with opener.open(health_endpoint(), timeout=2) as response:
                correct = (
                    response.status == 200
                    and response.headers.get("X-Tapo-OnTapo") == version
                    and json.loads(response.read(1024)) == {"status": "ok"}
                )
                if correct and systemctl("is-active", "--quiet", UNIT, check=False):
                    if good_once:
                        return True
                    good_once = True
                else:
                    good_once = False
        except (OSError, ValueError):
            good_once = False
        time.sleep(1)
    return False


QUEUE_CHECK = """
import sqlite3
import sys
from pathlib import Path

with sqlite3.connect(Path(sys.argv[1]).as_uri() + "?mode=ro", uri=True, timeout=2) as db:
    busy = db.execute(
        "SELECT 1 FROM jobs WHERE state IN ('preparing','sending') "
        "UNION ALL SELECT 1 FROM camera_alerts WHERE state='sending' LIMIT 1"
    ).fetchone()
sys.exit(bool(busy))
"""


def drain():
    until = time.monotonic() + 35
    idle_once = False
    while time.monotonic() < until:
        # The queue database is writable by the web service. Inspect it using
        # that service's identity, never through an elevated SQLite process.
        try:
            result = subprocess.run(
                (
                    "/usr/sbin/runuser",
                    "-u",
                    "tapo-bridge",
                    "--",
                    "/usr/bin/python3",
                    "-I",
                    "-c",
                    QUEUE_CHECK,
                    str(APP_STATE / "bridge.sqlite3"),
                ),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=4,
            )
            if result.returncode == 0:
                if idle_once:
                    return
                idle_once = True
            else:
                idle_once = False
        except subprocess.TimeoutExpired:
            idle_once = False
        time.sleep(1)
    raise UpdateError("ontapo_queue_busy")


def summary(job, state, reason=None):
    result = {key: job[key] for key in ("id", "from", "to", "bridge", "requested", "started")}
    result.update(state=state, reason=reason, at=int(time.time()))
    return result


def complete(job, state, reason=None):
    entry = summary(job, state, reason)
    history = [item for item in read("history", []) if item["id"] != job["id"]]
    history.insert(0, entry)
    write("history", history[:100])
    write("status", entry)


def restore(*, live, reason="ontapo_interrupted"):
    job = read("transaction")
    if not job:
        return
    release = trusted_release(job["release"])
    if job["phase"] == "validated":
        write("selection", {"version": job["to"]})
        complete(job, "succeeded")
    else:
        if job["phase"] == "switching":
            switch(release, job["old_env"])
            if live and (not systemctl("restart", UNIT, check=False) or not healthy(job["from"])):
                reason = "ontapo_recovery_health_failed"
        complete(job, "rolled_back" if job["phase"] == "switching" else "failed", reason)
        target = env_path(release, job["new_env"])
        if job["phase"] == "staging":
            systemctl("stop", f"tapo-ontapo-stage-{target.name}-*.service", check=False)
        shutil.rmtree(target, ignore_errors=True)
    if job["phase"] in {"draining", "switching", "validated"}:
        (APP_STATE / ".maintenance").unlink(missing_ok=True)
    forget("transaction")


def activate(job):
    release = trusted_release(job["release"])
    stage_environment(
        release,
        env_path(release, job["old_env"]),
        env_path(release, job["new_env"]),
        job["to"],
    )
    marker = APP_STATE / ".maintenance"
    if marker.exists():
        raise UpdateError("ontapo_update_busy")
    job["phase"] = "draining"
    write("transaction", job, 0o600)
    write("status", summary(job, "draining"))
    with marker.open("x"):
        pass
    drain()
    job["phase"] = "switching"
    write("transaction", job, 0o600)
    write("status", summary(job, "switching"))
    systemctl("stop", UNIT)
    switch(release, job["new_env"])
    systemctl("start", UNIT)
    if not healthy(job["to"]):
        raise UpdateError("ontapo_health_failed")

    job["phase"] = "validated"
    write("transaction", job, 0o600)
    restore(live=True)
    # Keep the built-in environment and the previous known-good selection.
    for path in (release / "environments").iterdir():
        if ENV_PATTERN.fullmatch(path.name) and path.name not in {
            "base",
            job["old_env"],
            job["new_env"],
        }:
            shutil.rmtree(path, ignore_errors=True)


def job_for(version, requested):
    release = trusted_release(APP_ROOT / "current")
    active = active_environment(release)
    return {
        "id": uuid.uuid4().hex,
        "from": installed(active, "ontapo"),
        "to": version,
        "bridge": installed(active, "tapo_cloud_bridge"),
        "release": str(release),
        "started": int(time.time()),
        "requested": requested,
        "phase": "staging",
        "old_env": active.name,
        "new_env": f"ontapo-{uuid.uuid4().hex}",
    }


def request():
    signal.alarm(6)
    message = sys.stdin.buffer.readline(1025)
    signal.alarm(0)
    if len(message) > 1024 or not message.endswith(b"\n"):
        raise UpdateError("ontapo_invalid_request")
    try:
        body = json.loads(message)
    except (ValueError, UnicodeError):
        raise UpdateError("ontapo_invalid_request") from None
    if (
        not isinstance(body, dict)
        or set(body) != {"version", "requested"}
        or not INDEX["canonical_version"](body["version"])
        or body["requested"] not in ("manual", "patch", "stable")
    ):
        raise UpdateError("ontapo_invalid_request")
    return body


def reply(data):
    sys.stdout.write(json.dumps(data) + "\n")
    sys.stdout.flush()


def on_socket():
    acknowledged = False
    try:
        with socket.fromfd(0, socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer_info = peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        uid = int.from_bytes(peer_info[4:8], sys.byteorder, signed=True)
        if uid not in {0, pwd.getpwnam("tapo-bridge").pw_uid}:
            raise UpdateError("ontapo_invalid_request")
        body = request()
        with locked():
            restore(live=True)
            job = job_for(body["version"], body["requested"])
            write("transaction", job, 0o600)
            write("status", summary(job, "staging"))
            reply({"id": job["id"], "state": "staging"})
            acknowledged = True
            try:
                activate(job)
            except (UpdateError, IndexErrorCode) as exc:
                restore(live=True, reason=str(exc))
            except Exception:
                restore(live=True, reason="ontapo_update_failed")
    except BlockingIOError:
        if not acknowledged:
            reply({"error": "ontapo_update_busy"})
    except (UpdateError, OSError) as exc:
        if not acknowledged:
            reply({"error": str(exc) if isinstance(exc, UpdateError) else "ontapo_helper_unavailable"})
        else:
            raise


def preserve(release, version):
    """Called under the main deploy lock by the administrator's release updater."""
    if not INDEX["canonical_version"](version):
        raise UpdateError("ontapo_invalid_version")
    release = trusted_release(release)
    original = active_environment(release)
    if installed(original, "ontapo") == version:
        return
    target = env_path(release, f"ontapo-{uuid.uuid4().hex}")
    try:
        stage_environment(release, original, target, version)
        switch(release, target.name)
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        raise


def main():
    os.umask(0o077)
    if os.geteuid() != 0:
        raise SystemExit(1)
    mode = sys.argv[1:]
    if mode == ["socket"]:
        on_socket()
    elif mode in (["recover"], ["recover-live"]):
        if read("transaction"):
            try:
                with locked():
                    restore(live=mode == ["recover-live"])
            except BlockingIOError:
                # A separate updater already owns recovery.
                return
    elif len(mode) == 3 and mode[0] == "preserve":
        preserve(mode[1], mode[2])
    elif mode == ["selection"]:
        value = read("selection", {}).get("version")
        if value is not None:
            if not INDEX["canonical_version"](value):
                raise UpdateError("ontapo_invalid_version")
            print(value)
    else:
        raise SystemExit(2)


if __name__ == "__main__":
    try:
        main()
    except (IndexErrorCode, UpdateError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
