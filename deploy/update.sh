#!/usr/bin/env bash
set -Eeuo pipefail
# Resolve the real location before changing the current release symlink.
deploy_dir=$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")
# shellcheck source=deploy/common.sh
source "$deploy_dir/common.sh"
require_root
python=$(deployment_python)

fail() { printf 'Bridge update: %s\n' "$*" >&2; exit 1; }
old=$(readlink -f "$app_root/current")
prior_previous=
if ! trusted_release "$old" || ! link_matches "$old" current || [[ ! -x $old/venv/bin/tapo-bridge ]]; then
    fail 'Install Tapo Cloud Bridge before updating.'
fi
current_version=$(release_version "$old") || fail 'Could not read the current Bridge version.'
check_expected_current "$current_version" || fail 'The current Bridge version changed.'
if [[ -L $app_root/previous ]]; then
    prior_previous=$(readlink -f "$app_root/previous") || fail 'The previous release link is broken.'
    if ! trusted_release "$prior_previous" || ! link_matches "$prior_previous" previous; then
        fail 'The previous release link is invalid.'
    fi
elif [[ -e $app_root/previous ]]; then
    fail 'Unexpected previous release path.'
fi
[[ ! -e /var/lib/tapo-ontapo/transaction.json ]] || fail 'Recover the interrupted OnTapo activation before updating the application.'
backup_dir=/var/backups/tapo-bridge
[[ ! -L $backup_dir ]] || fail 'Unexpected linked backup directory.'
recovery="$backup_dir/pending-update"
if [[ -e $recovery || -L $recovery ]] || as_service test -e "$app_state/.maintenance" || as_service test -L "$app_state/.maintenance"; then
    fail "An interrupted update needs recovery. Inspect $recovery and do not remove its backup or the maintenance marker."
fi
# Debian 13 /tmp may be a small tmpfs. Keep staging on disk.
scratch=$(mktemp -d /var/tmp/tapo-update.XXXXXXXX)
export TMPDIR="$scratch"
version_dir=
snapshot="$backup_dir/pre-update.sqlite3"
marker_owned=0
recovery_owned=0
stopped=0
changed=0
previous_changed=0
committed=0
rollback=0


# Every operation on files in the web service's writable state is performed
# with its own UID. In particular SQLite must never consume service-controlled
# database or sidecar files as root, even if the service has been stopped.
make_snapshot() {
    local service_scratch="$scratch/db-stage"
    chmod 0711 "$scratch" || return 1
    install -d -m 0700 -o "$service_user" -g "$service_user" "$service_scratch" || return 1
    as_service "$python" -I - "$app_state/bridge.sqlite3" "$service_scratch/database.sqlite3" <<'PY' || return 1
import sqlite3
import sys
from pathlib import Path

source = sqlite3.connect(Path(sys.argv[1]).as_uri() + "?mode=ro", uri=True, timeout=3)
try:
    target = sqlite3.connect(sys.argv[2])
    try:
        source.backup(target)
        if target.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise SystemExit("Database backup integrity check failed.")
    finally:
        target.close()
finally:
    source.close()
PY
    # Root opens only the private destination. The input is opened by the
    # service UID, not by cp/install as root.
    as_service cat -- "$service_scratch/database.sqlite3" > "$recovery/database.partial" || return 1
    mv -T "$recovery/database.partial" "$recovery/database.sqlite3" || return 1
    sync "$recovery/database.sqlite3" "$recovery" || return 1
    # Keep one last pre-update backup after successful completion. Hard-link
    # the verified backup rather than temporarily consuming another DB's space.
    ln -fT -- "$recovery/database.sqlite3" "$snapshot.next" || return 1
    mv -Tf "$snapshot.next" "$snapshot" || return 1
    sync "$backup_dir"
}

check_legacy_telegram_compatibility() {
    # The 0.5.2 runtime cannot understand a multi-recipient route or its
    # per-recipient delivery receipts. Check read-only before stopping and
    # again with writers stopped. Never read credentials under root or print
    # them when reporting an incompatible token binding.
    if (( rollback )) && dpkg --compare-versions "$current_version" ge 0.5.3 &&
        dpkg --compare-versions "$target_version" lt 0.5.3; then
        as_service "$python" -I - "$app_state" <<'PY' || return 1
import hashlib
import json
import os
import sqlite3
import stat
import sys
from pathlib import Path

state = Path(sys.argv[1])


def current_token_digest():
    path = state / "secrets/telegram.json"
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(descriptor, "rb") as secret:
        info = os.fstat(secret.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
            raise ValueError("unexpected token file")
        content = secret.read(4097)
        if len(content) > 4096:
            raise ValueError("unexpected token file size")
        value = json.loads(content)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("unexpected token type")
    return hashlib.sha256(value.encode()).hexdigest()


try:
    with sqlite3.connect((state / "bridge.sqlite3").as_uri() + "?mode=ro", uri=True, timeout=3) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        row = db.execute("SELECT value FROM config WHERE key='telegram_multi_route_used'").fetchone()
        if row is not None and json.loads(row[0]) is not False:
            raise SystemExit("The older Bridge release cannot safely read multi-recipient Telegram state.")

        tables = {name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        # Even a single-recipient snapshot may contain a held/token-pinned or
        # partially delivered recording. Include pre-media recipient rows
        # without parts. Historical delivered/discarded rows are safe.
        if "job_recipients" in tables and db.execute(
            "SELECT 1 FROM job_recipients r LEFT JOIN jobs j ON j.id=r.job_id "
            "WHERE j.id IS NULL OR j.state NOT IN ('sent','discarded') LIMIT 1"
        ).fetchone():
            raise SystemExit("The older Bridge release cannot safely read unresolved Telegram recording deliveries.")
        if "alert_recipients" in tables and db.execute(
            "SELECT 1 FROM alert_recipients r LEFT JOIN camera_alerts a ON a.id=r.alert_id "
            "WHERE a.id IS NULL OR a.state NOT IN ('sent','discarded') LIMIT 1"
        ).fetchone():
            raise SystemExit("The older Bridge release cannot safely read unresolved Telegram alert deliveries.")

        row = db.execute("SELECT value FROM config WHERE key='telegram_route_token'").fetchone()
        if row is not None and json.loads(row[0]) != current_token_digest():
            raise SystemExit("The Telegram route token binding is unresolved; older Bridge could use the wrong bot.")
except (sqlite3.Error, OSError, ValueError, TypeError):
    raise SystemExit("Could not verify Telegram state compatibility with the older Bridge release.") from None
PY
    fi
    return 0
}

restore_database() {
    # The verified root-private copy goes into stdin, and only the service's
    # identity can create, unlink or replace its database and sidecars.
    as_service "$python" -I -c '
import os
import shutil
import sys
import tempfile
from pathlib import Path

state = Path(sys.argv[1])
with tempfile.NamedTemporaryFile(dir=state, prefix=".restore-", delete=False) as file:
    temporary = Path(file.name)
    try:
        shutil.copyfileobj(sys.stdin.buffer, file)
        file.flush()
        os.fsync(file.fileno())
        file.close()
        for suffix in ("-wal", "-shm"):
            (state / ("bridge.sqlite3" + suffix)).unlink(missing_ok=True)
        os.replace(temporary, state / "bridge.sqlite3")
        fd = os.open(state, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)
' "$app_state" < "$recovery/database.sqlite3"
}

# Do not interrupt an ordinary in-flight delivery just to update. The
# maintenance marker prevents the workers from starting another delivery.
drain() {
    local until=$((SECONDS + 35)) idle=0
    while (( SECONDS < until )); do
        if as_service timeout 4 "$python" -I - "$app_state/bridge.sqlite3" <<'PY'
import sqlite3
import sys
from pathlib import Path

with sqlite3.connect(Path(sys.argv[1]).as_uri() + "?mode=ro", uri=True, timeout=2) as db:
    busy = db.execute("SELECT 1 FROM jobs WHERE state IN ('preparing','sending') LIMIT 1").fetchone()
    exists = db.execute("SELECT 1 FROM sqlite_schema WHERE name='camera_alerts'").fetchone()
    if exists and not busy:
        busy = db.execute("SELECT 1 FROM camera_alerts WHERE state='sending' LIMIT 1").fetchone()
sys.exit(bool(busy))
PY
        then
            if (( idle )); then return 0; fi
            idle=1
        else
            idle=0
        fi
        sleep 1
    done
    return 1
}

previous_matches() {
    if [[ -n $1 ]]; then link_matches "$1" previous; else link_absent previous; fi
}

restore_previous() {
    if [[ -n $prior_previous ]]; then
        switch "$prior_previous" previous || return 1
    else
        rm -f -- "$app_root/previous" || return 1
        sync "$app_root" || return 1
    fi
    previous_matches "$prior_previous"
}

marker_absent() {
    # Expand $1 only inside the service-UID child shell, not as root.
    # shellcheck disable=SC2016
    as_service bash -c '[[ ! -e $1 && ! -L $1 ]]' -- "$app_state/.maintenance"
}

hold_recovery() {
    trap - EXIT INT TERM HUP
    printf '%s; leaving recovery files and any maintenance marker intact: %s\n' "$1" "$recovery" >&2
    exit 1
}

cleanup() {
    local status=$?
    trap - EXIT INT TERM HUP
    if (( !committed && changed )); then
        # Never put the old DB under a candidate that might still be writing.
        stop_service || hold_recovery 'Could not stop the candidate'
        # Restore and verify every link/unit *before* replacing the live DB.
        # Helpers explicitly propagate failures even in this conditional chain.
        if ! prepare_bridge_switch "$old" || ! switch "$old" current || ! link_matches "$old" current ||
            ! apply_unit "$recovery/old.service" || ! apply_ontapo_units "$old" ||
            ! apply_bridge_units "$old" || ! release_matches "$old" "$recovery/old.service"; then
            hold_recovery 'Could not restore the previous release'
        fi
        if (( previous_changed )); then
            restore_previous || hold_recovery 'Could not restore the previous release link'
        fi
        previous_matches "$prior_previous" || hold_recovery 'Previous release link could not be verified'
        restore_database || hold_recovery 'Could not restore SQLite'
        stopped=1
    fi
    if (( !committed && stopped )); then
        if ! link_matches "$old" current || ! unit_matches "$recovery/old.service" || ! loaded_unit_matches ||
            ! systemctl start "$unit" || ! health; then
            hold_recovery 'Could not restart the previous release'
        fi
    fi
    if (( marker_owned == 2 )); then
        hold_recovery 'Maintenance marker creation was interrupted'
    fi
    # Do not expose a service or discard the recovery record/candidate on
    # the strength of a successful health response from an unknown release.
    if (( committed )); then
        if ! release_matches "$version_dir" "$version_dir/deploy/tapo-bridge.service" ||
            ! previous_matches "$old"; then
            hold_recovery 'Could not verify the committed release and rollback target'
        fi
    else
        if ! link_matches "$old" current || ! previous_matches "$prior_previous"; then
            hold_recovery 'Could not verify the original release links'
        fi
        if (( recovery_owned )) && { ! unit_matches "$recovery/old.service" || ! loaded_unit_matches; }; then
            hold_recovery 'Could not verify the original service unit'
        fi
        if (( changed )) && { ! ontapo_units_match "$old" || ! bridge_units_match "$old"; }; then
            hold_recovery 'Could not verify the original update units'
        fi
    fi
    if (( marker_owned )); then
        if ! as_service rm -f -- "$app_state/.maintenance" || ! marker_absent; then
            hold_recovery 'Could not clear the maintenance marker'
        fi
    fi
    if (( !committed && !rollback )) && [[ -n $version_dir ]]; then
        # At this point both release links have been positively verified.
        # An unexpected reference could still make this directory unsafe to remove.
        if [[ $version_dir == "$old" || $version_dir == "$prior_previous" ]]; then
            hold_recovery 'Candidate is still referenced by a release link'
        fi
        rm -rf -- "$version_dir" || printf 'Could not clean unused candidate %s\n' "$version_dir" >&2
    fi
    if (( recovery_owned )); then rm -rf -- "$recovery"; fi
    rm -rf -- "$scratch"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
if [[ ${1:-} == --rollback && $# == 1 ]]; then
    rollback=1
    version_dir=$(readlink -f "$app_root/previous")
    if [[ $version_dir == "$old" ]] || ! trusted_release "$version_dir" || [[ ! -x $version_dir/venv/bin/tapo-bridge ]]; then
        fail 'No previous release is available.'
    fi
    target_version=$(release_version "$version_dir") || fail 'Could not read the rollback target.'
    check_expected_target "$target_version" || fail 'The rollback target changed.'
    check_legacy_telegram_compatibility || fail 'Rollback refused: older Bridge cannot safely read the Telegram state. The live database and release are unchanged.'
    prepare_ontapo_account
    preserve_ontapo "$version_dir"
elif [[ $# == 2 && $2 =~ ^[0-9a-fA-F]{64}$ && -f $1 ]]; then
    archive="$scratch/release.tar.gz"
    [[ $(stat -c %s -- "$1") -le 50000000 ]] || fail 'Release archive is too large.'
    cp -- "$1" "$archive"
    expected=${2,,}
    actual=$(sha256sum <"$archive" | cut -d ' ' -f1)
    [[ $expected == "$actual" ]] || fail 'Archive checksum mismatch.'
    mkdir "$scratch/source"
    "$python" -I - "$archive" "$scratch/source" <<'PY'
import re
import sys
import tarfile
import tomllib
from pathlib import Path, PurePosixPath

with tarfile.open(sys.argv[1], "r:gz") as archive:
    members = []
    total = 0
    for member in archive:
        total += member.size
        members.append(member)
        if total > 100_000_000 or len(members) > 5000:
            raise SystemExit("Release archive is too large.")
    paths = [PurePosixPath(member.name) for member in members]
    if not paths or any(
        not path.parts or path.is_absolute() or ".." in path.parts or not (member.isfile() or member.isdir())
        for path, member in zip(paths, members)
    ) or len(paths) != len(set(paths)) or len({path.parts[0] for path in paths}) != 1:
        raise SystemExit("Unexpected or unsafe release archive entries.")
    archive.extractall(sys.argv[2], filter="data")
root = Path(sys.argv[2]) / paths[0].parts[0]
version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) or root.name != f"tapo-cloud-bridge-v{version}":
    raise SystemExit("Unexpected release archive version.")
if not all((root / "deploy" / name).is_file() for name in (
    "bridge_update.py", "tapo-bridge-update.socket", "tapo-bridge-update@.service",
)):
    raise SystemExit("Release archive is missing the Bridge update helper or units.")
PY
    shopt -s nullglob
    roots=("$scratch/source/"*)
    if (( ${#roots[@]} != 1 )) || [[ ! -f ${roots[0]}/pyproject.toml ]]; then
        fail 'Unexpected release archive layout.'
    fi
    target_version=${roots[0]##*bridge-v}
    check_expected_target "$target_version" || fail 'The archive does not match the requested version.'
    if [[ $target_version == "$current_version" ]]; then
        health || fail 'The already installed version failed its health check.'
        exit 0
    fi
    dpkg --compare-versions "$target_version" gt "$current_version" || fail 'The archive is not newer; use --rollback for rollback.'
    prepare_ontapo_account
    candidate "${roots[0]}"
else
    echo "Usage: $0 ARCHIVE SHA256 | --rollback" >&2
    exit 2
fi

systemd-analyze verify "$version_dir/deploy/tapo-bridge.service"
kind=$(bridge_release_kind "$version_dir") || fail 'Incomplete Bridge update helper.'
if [[ $kind == broker ]]; then
    systemd-analyze verify "$version_dir/deploy/tapo-bridge-update.socket" "$version_dir/deploy/tapo-bridge-update@.service"
fi
install -d -m 0700 -o root -g root "$backup_dir"
# Retain a root-private recovery record through signals, host reboot or abrupt
# termination. A later update must not overwrite an unresolved transaction.
mkdir -m 0700 "$recovery"
recovery_owned=1
cp -- "$unit_file" "$recovery/old.service"
printf 'previous=%s\ncandidate=%s\n' "$old" "$version_dir" > "$recovery/releases"
sync "$recovery/old.service" "$recovery/releases" "$recovery" "$backup_dir"
# Use exclusive create under the service UID. Never root-follow a marker or
# truncate a path that the unprivileged application could have made a symlink.
marker_owned=2
# The service-UID child shell must resolve its own positional parameter.
# shellcheck disable=SC2016
as_service bash -c 'set -o noclobber; : > "$1"' -- "$app_state/.maintenance"
marker_owned=1
if systemctl is-active --quiet "$unit"; then
    drain || fail 'The delivery queue is busy; no release was switched. Retry after delivery finishes.'
fi
# Mark before attempting stop so failure recovery checks/restarts the old
# service even when shutdown partially succeeded. No DB restore yet.
stopped=1
stop_service || fail 'Could not stop the previous service safely.'
make_snapshot
check_legacy_telegram_compatibility || fail 'Rollback refused: older Bridge cannot safely read the Telegram state. The live database and release are unchanged.'
changed=1
prepare_bridge_switch "$version_dir" || fail 'Could not adjust the Bridge update listener safely.'
switch "$version_dir" current || fail 'Could not switch current release.'
apply_unit "$version_dir/deploy/tapo-bridge.service" || fail 'Could not install the candidate unit.'
apply_ontapo_units "$version_dir" || fail 'Could not install the candidate OnTapo units.'
apply_bridge_units "$version_dir" || fail 'Could not install the candidate Bridge update units.'
release_matches "$version_dir" "$version_dir/deploy/tapo-bridge.service" || fail 'Could not verify the candidate release.'
systemctl start "$unit"
health || fail 'The updated release failed its health check.'
previous_changed=1
switch "$old" previous || fail 'Could not switch previous release.'
if ! release_matches "$version_dir" "$version_dir/deploy/tapo-bridge.service" || ! previous_matches "$old"; then
    fail 'Could not verify the activated release and rollback target.'
fi
# From this point on the live database is authoritative even if cleanup fails.
committed=1
as_service rm -f -- "$app_state/.maintenance"
if ! marker_absent; then
    hold_recovery 'Could not clear the maintenance marker'
fi
marker_owned=0
printf '%s\n' 'Tapo Cloud Bridge passed its health check.'

# All user state is outside releases/. Retain the active and previous release
# but discard older installer-owned environments to bound disk growth.
for obsolete in "$app_root/releases/"release.*; do
    if [[ $obsolete != "$old" && $obsolete != "$version_dir" ]] && trusted_release "$obsolete"; then
        if ! release_matches "$version_dir" "$version_dir/deploy/tapo-bridge.service" || ! previous_matches "$old"; then
            hold_recovery 'Release links or service files changed unexpectedly'
        fi
        rm -rf -- "$obsolete" || printf 'Could not clean unused release %s\n' "$obsolete" >&2
    fi
done
