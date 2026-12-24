"""Exercise the released entry points offline without touching the host service."""

import fcntl
import hashlib
import io
import json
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


def archive(tmp_path, *, extra=None, missing=None, version="0.5.2"):
    payload = tmp_path / "release.tar.gz"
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
    if version >= "0.5.3":
        files.extend(
            [
                "deploy/bridge_update.py",
                "deploy/tapo-bridge-update.socket",
                "deploy/tapo-bridge-update@.service",
            ]
        )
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
        (rel / "version").write_text("0.5.2" if rel == old else "0.5.1")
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
            "CREATE TABLE jobs (id INTEGER PRIMARY KEY, state TEXT); CREATE TABLE data (value TEXT); INSERT INTO data VALUES ('live'); "
            "CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        )
    common = (ROOT / "deploy/common.sh").read_text()
    common += f"""
# Fixture replaces system integration and UID transitions only.
app_root={app}
app_state={state}
unit_file={unit}
unit_dir={unit_dir}
bridge_update_state={tmp_path}/bridge-update-state
bridge_update_socket={tmp_path}/bridge-update.sock
require_root() {{ :; }}
trusted_release() {{ [[ -d $1 ]]; }}
release_version() {{ cat "$1/version"; }}
prepare_bridge_updates() {{ mkdir -p "$bridge_update_state/staged"; }}
bridge_socket_present() {{ [[ -f $bridge_update_socket ]] && systemctl is-active --quiet tapo-bridge-update.socket; }}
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
        is-active)
            if [[ ${{!#}} == tapo-bridge-update.socket ]]; then [[ -f $bridge_update_socket ]]; else [[ ! -e {state}/stopped ]]; fi ;;
        stop)
            if [[ $MODE == stop_failure && $(readlink -f "$app_root/current") == {candidate} ]]; then return 1; fi
            if [[ $MODE == multi_route_race && $(readlink -f "$app_root/current") == {old} ]]; then
                {sys.executable} -c 'import sqlite3; import sys; db=sqlite3.connect(sys.argv[1]); db.execute("INSERT INTO config VALUES (?,?)", ("telegram_multi_route_used", "true")); db.commit(); db.close()' "$app_state/bridge.sqlite3"
            fi
            if [[ $MODE == recipient_race && $(readlink -f "$app_root/current") == {old} ]]; then
                {sys.executable} -c 'import sqlite3; import sys; db=sqlite3.connect(sys.argv[1]); db.execute("INSERT INTO jobs VALUES (1,?)", ("pending",)); db.execute("INSERT INTO job_recipients VALUES (1,1)"); db.commit(); db.close()' "$app_state/bridge.sqlite3"
            fi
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
        enable)
            if [[ ${{!#}} == tapo-bridge-update.socket && ! -f $bridge_update_socket ]]; then
                touch "$bridge_update_socket"
            fi ;;
        disable)
            printf '%s\n' "$*" >> {state}/disable.log
            [[ ${{!#}} == tapo-bridge-update.socket ]] || return 1
            [[ $MODE != bridge_disable_failure ]] || return 1
            rm -f -- "$bridge_update_socket" ;;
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
        assert rows(database) == [("live",)], result.stderr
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


def test_modern_archive_requires_broker_files(tmp_path):
    path, digest = archive(tmp_path, version="0.5.3", missing="deploy/tapo-bridge-update.socket")
    result = run_script(INSTALL, "--check", "--archive", path, digest)
    assert result.returncode and "missing the Bridge update helper" in result.stderr
    path, digest = archive(tmp_path, version="0.5.3")
    result = run_script(INSTALL, "--check", "--archive", path, digest)
    assert result.returncode == 0, result.stderr


def test_guarded_update_requires_same_lock_inode_and_open_description(tmp_path):
    lock = tmp_path / "lock"
    wrong = tmp_path / "wrong"
    wrong.touch()
    with lock.open("ab+") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for path, should_pass in ((lock, True), (wrong, False)):
            result = run_script(
                "-c",
                'source "$1"; deploy_lock=$2; exec 9>&"$3"; verify_inherited_lock',
                "bash",
                ROOT / "deploy/common.sh",
                path,
                held.fileno(),
                pass_fds=(held.fileno(),),
            )
            assert (result.returncode == 0) is should_pass
        with lock.open("ab+") as separately_opened:
            with pytest.raises(BlockingIOError):
                fcntl.flock(separately_opened, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_guarded_rollback_version_mismatch_leaves_original_state(update_fixture):
    updater, app, state, backup, old, candidate, database = update_fixture
    for current, target in (("0.5.3", "0.5.1"), ("0.5.2", "0.5.0")):
        result = run_script(
            updater,
            "--rollback",
            env={
                **os.environ,
                "MODE": "success",
                "TAPO_DEPLOY_INHERITED_LOCK": "1",
                "TAPO_EXPECT_CURRENT": current,
                "TAPO_EXPECT_TARGET": target,
            },
        )
        assert (
            result.returncode
            and "version changed" in result.stderr
            or result.returncode
            and "target changed" in result.stderr
        )
        assert (app / "current").resolve() == old
        assert (app / "previous").resolve() == candidate
        assert rows(database) == [("live",)], result.stderr
        assert not (state / ".maintenance").exists()
        assert not (backup / "pending-update").exists()
        assert not (state / "starts.log").exists()


@pytest.mark.parametrize(
    ("mode", "telegram_marker"),
    [
        ("success", None),
        ("success", "false"),
        ("bridge_disable_failure", None),
        ("success", "true"),
        ("success", "invalid"),
        ("multi_route_race", None),
    ],
)
def test_rollback_to_052_disables_only_listener_and_preserves_job(update_fixture, mode, telegram_marker):
    updater, app, state, backup, old, candidate, database = update_fixture
    unit_dir = state.parent / "systemd"
    socket_path = state.parent / "bridge-update.sock"
    (old / "version").write_text("0.5.3")
    (candidate / "version").write_text("0.5.2")
    for name in ("bridge_update.py", "tapo-bridge-update.socket", "tapo-bridge-update@.service"):
        text = f"root helper {name}"
        (old / "deploy" / name).write_text(text)
        if name != "bridge_update.py":
            (unit_dir / name).write_text(text)
    # Fixture models a systemd-owned listener without opening a real socket.
    socket_path.touch()
    status_dir = state.parent / "bridge-update-state"
    status_dir.mkdir()
    (status_dir / "status.json").write_text("job in progress")
    if telegram_marker is not None:
        with sqlite3.connect(database) as db:
            db.execute("INSERT INTO config VALUES ('telegram_multi_route_used', ?)", (telegram_marker,))
    result = run_script(
        updater,
        "--rollback",
        env={
            **os.environ,
            "MODE": mode,
            "TAPO_DEPLOY_INHERITED_LOCK": "1",
            "TAPO_EXPECT_CURRENT": "0.5.3",
            "TAPO_EXPECT_TARGET": "0.5.2",
        },
    )
    assert (status_dir / "status.json").read_text() == "job in progress"
    if telegram_marker not in (None, "false") or mode == "multi_route_race":
        assert result.returncode and "Rollback refused" in result.stderr
        assert (app / "current").resolve() == old
        assert (app / "previous").resolve() == candidate
        assert socket_path.exists()
        assert not (state / "disable.log").exists()
        assert rows(database) == [("live",)]
        with sqlite3.connect(database) as db:
            assert db.execute(
                "SELECT value FROM config WHERE key='telegram_multi_route_used'"
            ).fetchone() == ("true" if mode == "multi_route_race" else telegram_marker,)
        if mode == "multi_route_race":
            assert (state / "starts.log").read_text().splitlines() == [str(old)]
            assert (backup / "pre-update.sqlite3").exists()
        else:
            assert not (state / "starts.log").exists()
            assert not (backup / "pre-update.sqlite3").exists()
        assert not (state / ".maintenance").exists()
        assert not (backup / "pending-update").exists()
        return
    assert (state / "disable.log").read_text().splitlines() == [
        "disable --now tapo-bridge-update.socket"
    ]
    if mode == "success":
        assert result.returncode == 0, result.stderr
        assert (app / "current").resolve() == candidate
        assert (app / "previous").resolve() == old
        assert not socket_path.exists()
        assert not (unit_dir / "tapo-bridge-update.socket").exists()
        assert not (unit_dir / "tapo-bridge-update@.service").exists()
    else:
        assert result.returncode
        assert (app / "current").resolve() == old
        assert socket_path.exists()
        assert rows(database) == [("live",)], result.stderr
        assert (old / "deploy/bridge_update.py").is_file()
    assert (old / "deploy/bridge_update.py").is_file()
    assert not (state / ".maintenance").exists()
    assert not (backup / "pending-update").exists()


def setup_modern_rollback(update_fixture):
    updater, app, state, backup, old, candidate, database = update_fixture
    unit_dir = state.parent / "systemd"
    socket_path = state.parent / "bridge-update.sock"
    (old / "version").write_text("0.5.3")
    (candidate / "version").write_text("0.5.2")
    for name in ("bridge_update.py", "tapo-bridge-update.socket", "tapo-bridge-update@.service"):
        text = f"root helper {name}"
        (old / "deploy" / name).write_text(text)
        if name != "bridge_update.py":
            (unit_dir / name).write_text(text)
    socket_path.touch()
    return updater, app, state, backup, old, candidate, database, socket_path


def guarded_legacy_rollback(updater, mode="success"):
    return run_script(
        updater,
        "--rollback",
        env={
            **os.environ,
            "MODE": mode,
            "TAPO_DEPLOY_INHERITED_LOCK": "1",
            "TAPO_EXPECT_CURRENT": "0.5.3",
            "TAPO_EXPECT_TARGET": "0.5.2",
        },
    )


@pytest.mark.parametrize(
    ("job_state", "alert_state", "permitted"),
    [
        (None, None, True),
        ("sent", "sent", True),
        ("discarded", "discarded", True),
        ("pending", None, False),
        ("retry", "sent", False),
        ("uncertain", None, False),
        ("sent", "retry", False),
        (None, "failed", False),
        (None, "uncertain", False),
    ],
)
def test_legacy_rollback_requires_resolved_recipient_parents(
    update_fixture, job_state, alert_state, permitted
):
    updater, app, state, backup, old, candidate, database, socket_path = setup_modern_rollback(
        update_fixture
    )
    with sqlite3.connect(database) as db:
        db.executescript(
            "CREATE TABLE job_recipients (id INTEGER PRIMARY KEY,job_id INTEGER); "
            "CREATE TABLE camera_alerts (id INTEGER PRIMARY KEY,state TEXT); "
            "CREATE TABLE alert_recipients (id INTEGER PRIMARY KEY,alert_id INTEGER,state TEXT);"
        )
        if job_state:
            # A recipient snapshot can exist before any media parts are prepared.
            db.execute("INSERT INTO jobs VALUES (1,?)", (job_state,))
            db.execute("INSERT INTO job_recipients VALUES (1,1)")
        if alert_state:
            db.execute("INSERT INTO camera_alerts VALUES (1,?)", (alert_state,))
            db.execute("INSERT INTO alert_recipients VALUES (1,1,?)", (alert_state,))
    result = guarded_legacy_rollback(updater)
    if permitted:
        assert result.returncode == 0, result.stderr
        assert (app / "current").resolve() == candidate
        assert not socket_path.exists()
    else:
        assert result.returncode and "Rollback refused" in result.stderr
        assert (app / "current").resolve() == old
        assert socket_path.exists()
        assert not (state / "starts.log").exists()
        assert not (backup / "pre-update.sqlite3").exists()
    assert not (state / ".maintenance").exists()
    assert not (backup / "pending-update").exists()


def test_legacy_rollback_rechecks_single_recipient_created_during_stop(update_fixture):
    updater, app, state, backup, old, candidate, database, socket_path = setup_modern_rollback(
        update_fixture
    )
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE job_recipients (id INTEGER PRIMARY KEY,job_id INTEGER)")
    result = guarded_legacy_rollback(updater, "recipient_race")
    assert result.returncode and "unresolved Telegram recording deliveries" in result.stderr
    assert (app / "current").resolve() == old
    assert socket_path.exists()
    assert (state / "starts.log").read_text().splitlines() == [str(old)]
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT state FROM jobs WHERE id=1").fetchone() == ("pending",)
        assert db.execute("SELECT job_id FROM job_recipients").fetchall() == [(1,)]
    assert not (state / ".maintenance").exists()
    assert not (backup / "pending-update").exists()


@pytest.mark.parametrize(
    ("kind", "permitted"),
    [
        ("matching", True),
        ("none", True),
        ("mismatch", False),
        ("missing", False),
        ("bad_json", False),
        ("null_with_token", False),
    ],
)
def test_legacy_rollback_protects_bridge_telegram_token_binding(update_fixture, kind, permitted):
    updater, app, state, backup, old, candidate, database, socket_path = setup_modern_rollback(
        update_fixture
    )
    token = "fixture-only-test-string"
    digest = hashlib.sha256(token.encode()).hexdigest()
    expected = (
        None if kind in ("none", "null_with_token") else ("0" * 64 if kind == "mismatch" else digest)
    )
    with sqlite3.connect(database) as db:
        db.execute("INSERT INTO config VALUES ('telegram_route_token',?)", (json.dumps(expected),))
    if kind not in ("none", "missing"):
        (state / "secrets").mkdir()
        (state / "secrets/telegram.json").write_text(
            "invalid json" if kind == "bad_json" else json.dumps(token)
        )
    result = guarded_legacy_rollback(updater)
    assert token not in result.stdout and token not in result.stderr
    if permitted:
        assert result.returncode == 0, result.stderr
        assert (app / "current").resolve() == candidate
    else:
        assert result.returncode and "Rollback refused" in result.stderr
        assert (app / "current").resolve() == old
        assert socket_path.exists()
        assert not (state / "starts.log").exists()
        assert not (backup / "pre-update.sqlite3").exists()
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT value FROM config WHERE key='telegram_route_token'").fetchone() == (
            json.dumps(expected),
        )
    assert not (state / ".maintenance").exists()
    assert not (backup / "pending-update").exists()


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
