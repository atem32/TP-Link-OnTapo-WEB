"""Exercise the released entry points offline without touching the host service."""

import hashlib
import io
import os
import runpy
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "deploy/install.sh"


def run_script(*args, **kwargs):
    return subprocess.run(["bash", *map(str, args)], capture_output=True, text=True, **kwargs)


def archive(tmp_path, *, extra=None, missing=None):
    payload = tmp_path / "release.tar.gz"
    version = "0.5.2"
    prefix = f"tapo-cloud-bridge-v{version}"
    files = [
        "pyproject.toml",
        "requirements-runtime.txt",
        "deploy/common.sh",
        "deploy/update.sh",
        "deploy/install.sh",
        "deploy/tapo-bridge.service",
        "deploy/ontapo_update.py",
        "deploy/tapo-ontapo-recover.service",
        "deploy/tapo-ontapo-update@.service",
        "deploy/tapo-ontapo-update.socket",
        "tapo_bridge/__main__.py",
        "tapo_bridge/ontapo_index.py",
    ]
    with tarfile.open(payload, "w:gz") as output:
        for name in files:
            if name == missing:
                continue
            data = (
                f'[project]\nversion = "{version}"\n'.encode()
                if name == "pyproject.toml"
                else b"fixture"
            )
            member = tarfile.TarInfo(f"{prefix}/{name}")
            member.size = len(data)
            output.addfile(member, io.BytesIO(data))
        if extra is not None:
            name, kind = extra
            member = tarfile.TarInfo(name.replace("$PREFIX", prefix))
            member.type = kind
            member.linkname = "/nonexistent" if kind == tarfile.SYMTYPE else ""
            output.addfile(member)
    return payload, hashlib.sha256(payload.read_bytes()).hexdigest()


def test_standalone_archive_check_is_offline_and_unprivileged(tmp_path):
    path, digest = archive(tmp_path)
    result = run_script(INSTALL, "--check", "--archive", path, digest)
    assert result.returncode == 0, result.stderr
    assert "0.5.2 archive checksum and layout verified. Nothing installed." in result.stdout
    bad = run_script(INSTALL, "--check", "--archive", path, "a" * 64)
    assert bad.returncode and "checksum mismatch" in bad.stderr
    mixed = run_script(INSTALL, "--check", "--archive", path, digest, "--port", "8081")
    assert mixed.returncode


@pytest.mark.parametrize(
    "entry",
    [
        ("$PREFIX/other", tarfile.SYMTYPE),
        ("$PREFIX/../outside", tarfile.REGTYPE),
        ("$PREFIX/pyproject.toml", tarfile.REGTYPE),
    ],
)
def test_archive_check_rejects_nonregular_traversal_and_duplicate(tmp_path, entry):
    path, digest = archive(tmp_path, extra=entry)
    result = run_script(INSTALL, "--check", "--archive", path, digest)
    assert result.returncode and "unsafe release archive" in result.stderr


def test_archive_check_requires_all_installer_files(tmp_path):
    path, digest = archive(tmp_path, missing="deploy/update.sh")
    result = run_script(INSTALL, "--check", "--archive", path, digest)
    assert result.returncode and "missing required files" in result.stderr


def common_command(tmp_path, config, command):
    envfile = tmp_path / "bridge.env"
    envfile.write_text(config)
    common = ROOT / "deploy/common.sh"
    return run_script("-c", 'source "$1"; environment_file=$2; ' + command, "bash", common, envfile)


@pytest.mark.parametrize(
    ("config", "address"),
    [
        ("TAPO_PORT=8081\n", "http://127.0.0.1:8081/healthz"),
        ('TAPO_BIND="0.0.0.0"\nTAPO_PORT=8080\n', "http://127.0.0.1:8080/healthz"),
        ("TAPO_BIND='::'\n", "http://[::1]:8080/healthz"),
    ],
)
def test_health_uses_real_local_address_and_port(tmp_path, config, address):
    result = common_command(
        tmp_path,
        config,
        f"""curl() {{ [[ ${{!#}} == '{address}' ]] || return 1; printf '{{"status":"ok"}}'; }}
        systemctl() {{ return 0; }}
        sleep() {{ :; }}
        health""",
    )
    assert result.returncode == 0, result.stderr


def test_report_wildcard_uses_network_ip_and_explicit_origin(tmp_path, monkeypatch):
    hostname = tmp_path / "hostname"
    hostname.write_text("#!/bin/sh\necho '192.0.2.18 2001:db8::18'\n")
    hostname.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    result = common_command(tmp_path, "TAPO_BIND=0.0.0.0\nTAPO_PORT=8080\n", "report_urls")
    assert result.returncode == 0
    assert "http://192.0.2.18:8080/" in result.stdout
    assert "http://0.0.0.0" not in result.stdout
    result = common_command(
        tmp_path,
        'TAPO_BIND=0.0.0.0\nTAPO_PUBLIC_ORIGIN="https://bridge.example.test"\n',
        "report_urls",
    )
    assert result.returncode == 0
    assert "https://bridge.example.test/" in result.stdout
    assert "192.0.2.18" not in result.stdout


@pytest.fixture
def update_fixture(tmp_path):
    app = tmp_path / "opt"
    state = tmp_path / "state"
    backup = tmp_path / "backups"
    unit_dir = tmp_path / "systemd"
    unit = unit_dir / "bridge.service"
    deploy = tmp_path / "deploy"
    for directory in (state, backup, deploy, unit_dir):
        directory.mkdir()
    unit.write_text("original unit")
    old = app / "releases/release.old"
    candidate = app / "releases/release.candidate"
    for rel in (old, candidate):
        (rel / "venv/bin").mkdir(parents=True)
        executable = rel / "venv/bin/tapo-bridge"
        executable.touch(mode=0o755)
        (rel / "deploy").mkdir()
        (rel / "deploy/tapo-bridge.service").write_text(rel.name)
        for name in (
            "tapo-ontapo-recover.service",
            "tapo-ontapo-update@.service",
            "tapo-ontapo-update.socket",
        ):
            (rel / "deploy" / name).write_text(f"{rel.name}: {name}")
            if rel == old:
                (unit_dir / name).write_text(f"{rel.name}: {name}")
    (app / "current").symlink_to(old)
    (app / "previous").symlink_to(candidate)
    database = state / "bridge.sqlite3"
    with sqlite3.connect(database) as db:
        db.executescript(
            "CREATE TABLE jobs (state TEXT); CREATE TABLE data (value TEXT); INSERT INTO data VALUES ('live');"
        )
    common = (ROOT / "deploy/common.sh").read_text()
    common += f"""
# Fixture replaces system integration and UID transitions only.
app_root={app}
app_state={state}
unit_file={unit}
unit_dir={unit_dir}
require_root() {{ :; }}
trusted_release() {{ [[ -d $1 ]]; }}
deployment_python() {{ printf '%s\\n' {sys.executable}; }}
prepare_ontapo_account() {{ :; }}
preserve_ontapo() {{ :; }}
as_service() {{ "$@"; }}
mv() {{
    # Inject errors (and false success without mutation) exactly at rollback,
    # not during candidate activation or backup creation.
    if [[ ${{!#}} == "$app_root/current" && $(readlink -f "$app_root/current") == {candidate} ]]; then
        case $MODE in switch_failure) return 1 ;; switch_lie) return 0 ;; esac
    fi
    if [[ ${{!#}} == "$unit_file" && $(readlink -f "$app_root/current") == {old} ]]; then
        case $MODE in unit_move_failure) return 1 ;; unit_move_lie) return 0 ;; esac
    fi
    command mv "$@"
}}
install() {{
    if [[ ${{!#}} == "$unit_dir/" && $(readlink -f "$app_root/current") == {old} ]]; then
        case $MODE in helper_install_failure) return 1 ;; helper_install_lie) return 0 ;; esac
    fi
    local arguments=()
    while (( $# )); do
        case $1 in -o|-g) shift 2 ;; *) arguments+=("$1"); shift ;; esac
    done
    command install "${{arguments[@]}}"
}}
systemd-analyze() {{ :; }}
sleep() {{ :; }}
systemctl() {{
    case $1 in
        is-active) [[ ! -e {state}/stopped ]] ;;
        stop)
            if [[ $MODE == stop_failure && $(readlink -f "$app_root/current") == {candidate} ]]; then return 1; fi
            touch {state}/stopped ;;
        show)
            case $3 in
                ActiveState) echo inactive ;;
                KillMode) echo control-group ;;
                ControlGroup) echo '' ;;
                MainPID) echo 0 ;;
                FragmentPath) echo "$unit_file" ;;
                NeedDaemonReload)
                    if [[ $MODE == reload_lie && $(readlink -f "$app_root/current") == {old} ]]; then echo yes; else echo no; fi ;;
                *) return 1 ;;
            esac ;;
        daemon-reload)
            if [[ $MODE == reload_failure && $(readlink -f "$app_root/current") == {old} ]]; then return 1; fi ;;
        enable) return 0 ;;
        start)
            rm -f {state}/stopped
            readlink -f "$app_root/current" >> {state}/starts.log
            if [[ $(readlink -f "$app_root/current") == {candidate} ]]; then
                {sys.executable} -c 'import sqlite3; import sys; db=sqlite3.connect(sys.argv[1]); db.execute("INSERT INTO data VALUES (?)", ("candidate",)); db.commit(); db.close()' "$app_state/bridge.sqlite3"
            fi ;;
        *) return 1 ;;
    esac
}}
health() {{ [[ $MODE == success || $(readlink -f "$app_root/current") == {old} ]]; }}
"""
    (deploy / "common.sh").write_text(common)
    updater = (ROOT / "deploy/update.sh").read_text()
    updater = updater.replace("/var/backups/tapo-bridge", str(backup)).replace(
        "/var/tmp/tapo-update.XXXXXXXX", str(tmp_path / "tapo-update.XXXXXXXX")
    )
    updater = updater.replace("/var/lib/tapo-ontapo/transaction.json", str(tmp_path / "no-transaction"))
    (deploy / "update.sh").write_text(updater)
    return deploy / "update.sh", app, state, backup, old, candidate, database


def rows(path):
    with sqlite3.connect(path) as db:
        return db.execute("SELECT value FROM data ORDER BY rowid").fetchall()


@pytest.mark.parametrize("mode", ["success", "health_failure", "stop_failure"])
def test_update_rollback_transaction_with_mocked_systemd(update_fixture, mode):
    updater, app, state, backup, old, candidate, database = update_fixture
    result = run_script(updater, "--rollback", env={**os.environ, "MODE": mode})
    assert (backup / "pre-update.sqlite3").exists(), result.stderr
    assert rows(backup / "pre-update.sqlite3") == [("live",)]
    if mode == "success":
        assert result.returncode == 0, result.stderr
        assert (app / "current").resolve() == candidate
        assert (app / "previous").resolve() == old
        assert rows(database) == [("live",), ("candidate",)]
    elif mode == "health_failure":
        assert result.returncode
        assert (app / "current").resolve() == old
        assert (app / "previous").resolve() == candidate
        assert rows(database) == [("live",)]
    else:
        assert result.returncode
        assert (app / "current").resolve() == candidate
        assert rows(database) == [("live",), ("candidate",)]
        assert (state / ".maintenance").exists()
        assert (backup / "pending-update/database.sqlite3").exists()
        rerun = run_script(updater, "--rollback", env={**os.environ, "MODE": "success"})
        assert rerun.returncode and "needs recovery" in rerun.stderr
        return
    assert not (state / ".maintenance").exists()
    assert not (backup / "pending-update").exists()


@pytest.mark.parametrize(
    "mode",
    [
        "switch_failure",
        "switch_lie",
        "unit_move_failure",
        "unit_move_lie",
        "helper_install_failure",
        "helper_install_lie",
        "reload_failure",
        "reload_lie",
    ],
)
def test_failed_conditional_rollback_mutation_never_restores_db_or_discards_recovery(
    update_fixture, mode
):
    updater, app, state, backup, old, candidate, database = update_fixture
    result = run_script(updater, "--rollback", env={**os.environ, "MODE": mode})
    assert result.returncode, result.stdout
    assert "leaving recovery files" in result.stderr
    assert (state / ".maintenance").exists()
    assert rows(database) == [("live",), ("candidate",)]
    assert rows(backup / "pending-update/database.sqlite3") == [("live",)]
    # Stop the candidate and leave it stopped on failed rollback. Even a
    # healthy old release is not restarted until its links/units are proven.
    assert (state / "stopped").exists()
    assert (state / "starts.log").read_text().splitlines() == [str(candidate)]
    assert old.is_dir() and candidate.is_dir()
    if mode.startswith("switch_"):
        assert (app / "current").resolve() == candidate
    else:
        assert (app / "current").resolve() == old
    rerun = run_script(updater, "--rollback", env={**os.environ, "MODE": "success"})
    assert rerun.returncode and "needs recovery" in rerun.stderr


def test_release_has_six_assets_and_tagged_installer(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "deploy").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nversion = "0.5.2"\n')
    installer = b"#!/bin/sh\necho pinned installer\n"
    (repo / "deploy/install.sh").write_bytes(installer)
    for command in (
        ["git", "init", "-q"],
        ["git", "add", "."],
        [
            "git",
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.test",
            "commit",
            "-qm",
            "fixture",
        ],
    ):
        subprocess.run(command, cwd=repo, check=True)
    build = runpy.run_path(str(ROOT / "deploy/build_release.py"))["build"]
    build.__globals__["__file__"] = str(repo / "deploy/build_release.py")
    real_run = subprocess.run

    def mocked_build(command, **kwargs):
        if command[1:3] == ["-m", "build"]:
            stage = Path(command[command.index("--outdir") + 1])
            (stage / "fixture-0.5.2-py3-none-any.whl").write_bytes(b"mock wheel")
            with tarfile.open(stage / "fixture-0.5.2.tar.gz", "w:gz"):
                pass
            return subprocess.CompletedProcess(command, 0)
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", mocked_build)
    out = tmp_path / "dist"
    build(out, "v0.5.2")
    assert len(list(out.iterdir())) == 6
    assert (out / "install.sh").read_bytes() == installer
    subprocess.run(["sha256sum", "--strict", "-c", "SHA256SUMS"], cwd=out, check=True)
    subprocess.run(["sha256sum", "--strict", "-c", "install.sh.sha256"], cwd=out, check=True)
