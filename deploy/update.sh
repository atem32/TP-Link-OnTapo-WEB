#!/usr/bin/env bash
set -Eeuo pipefail
# Resolve the real location before changing the current release symlink.
deploy_dir=$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")
# shellcheck source=deploy/common.sh
source "$deploy_dir/common.sh"
require_root

old=$(readlink -f "$app_root/current")
if [[ ! -x $old/venv/bin/tapo-bridge ]]; then
    echo 'Install Tapo Cloud Bridge before updating.' >&2
    exit 1
fi
if [[ -e /var/lib/tapo-ontapo/transaction.json ]]; then
    echo 'Recover the interrupted OnTapo activation before updating the application.' >&2
    exit 1
fi
prepare_ontapo_account
backup_dir=/var/backups/tapo-bridge
install -d -m 0700 "$backup_dir"
scratch=$(mktemp -d)
version_dir=
snapshot="$backup_dir/pre-update.sqlite3"
staged=0
committed=0
rollback=0

cleanup() {
    local status=$?
    trap - EXIT
    if (( staged && !committed )); then
        systemctl stop "$unit" || true
        switch "$old" current
        if [[ -f $scratch/database.sqlite3 ]]; then
            if ! install -o "$service_user" -g "$service_user" -m 0600 \
                "$scratch/database.sqlite3" "$app_state/.restore.sqlite3"; then
                echo "Could not restore SQLite. Recovery files are in $scratch." >&2
                exit 1
            fi
            rm -f "$app_state/bridge.sqlite3-wal" "$app_state/bridge.sqlite3-shm"
            mv -Tf "$app_state/.restore.sqlite3" "$app_state/bridge.sqlite3"
        fi
        if ! apply_unit "$scratch/old.service"; then
            echo "Could not restore the systemd unit. Recovery files are in $scratch." >&2
            exit 1
        fi
        apply_ontapo_units "$old"
        rm -f "$app_state/.maintenance"
        systemctl start "$unit" || echo 'Restart of the previous release failed.' >&2
    fi
    if (( !committed && !rollback )) && [[ -n $version_dir ]]; then
        rm -rf "$version_dir"
    fi
    rm -rf "$scratch"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
if [[ ${1:-} == --rollback && $# == 1 ]]; then
    rollback=1
    version_dir=$(readlink -f "$app_root/previous")
    if [[ $version_dir == "$old" || ! -x $version_dir/venv/bin/tapo-bridge ]]; then
        echo 'No previous release is available.' >&2
        exit 1
    fi
    preserve_ontapo "$version_dir"
elif [[ $# == 2 && $2 =~ ^[0-9a-fA-F]{64}$ ]]; then
    archive="$scratch/release.tar.gz"
    cp -- "$1" "$archive"
    expected=${2,,}
    actual=$(sha256sum <"$archive" | cut -d ' ' -f1)
    if [[ $expected != "$actual" ]]; then
        echo 'Archive checksum mismatch.' >&2
        exit 1
    fi
    mkdir "$scratch/source"
    python3 - "$archive" "$scratch/source" <<'PY'
import sys
import tarfile
from pathlib import PurePosixPath

with tarfile.open(sys.argv[1], "r:gz") as archive:
    members = archive.getmembers()
    if any(not (m.isfile() or m.isdir()) for m in members):
        raise SystemExit("Unexpected archive entry.")
    if any(PurePosixPath(m.name).is_absolute() or ".." in PurePosixPath(m.name).parts for m in members):
        raise SystemExit("Unsafe archive path.")
    archive.extractall(sys.argv[2], filter="data")
PY
    shopt -s nullglob
    roots=("$scratch/source/"*)
    if (( ${#roots[@]} != 1 )) || [[ ! -f ${roots[0]}/pyproject.toml ]]; then
        echo 'Unexpected release archive layout.' >&2
        exit 1
    fi
    candidate "${roots[0]}"
else
    echo "Usage: $0 ARCHIVE SHA256 | --rollback" >&2
    exit 2
fi

cp -- "$unit_file" "$scratch/old.service"
if [[ ! -f $old/deploy/tapo-bridge.service ]]; then
    install -m 0644 "$unit_file" "$old/deploy/tapo-bridge.service"
fi
systemd-analyze verify "$version_dir/deploy/tapo-bridge.service"
# Hold processing and web mutations while testing the new executable.
install -o "$service_user" -g "$service_user" -m 0600 /dev/null "$app_state/.maintenance"
staged=1
systemctl stop "$unit"
if ! "$version_dir/venv/bin/python" -I -c 'from tapo_bridge.telegram import LOCAL_MAX' >/dev/null 2>&1; then
    python3 - "$app_state/bridge.sqlite3" <<'PYTHON'
import json
import sqlite3
import sys
from pathlib import Path

with sqlite3.connect(Path(sys.argv[1]).as_uri() + "?mode=ro", uri=True) as db:
    row = db.execute("SELECT value FROM config WHERE key='telegram_api'").fetchone()
config = json.loads(row[0]) if row else {}
if config.get("mode") == "local" or config.get("paused"):
    raise SystemExit("The previous release uses the public Bot API. Switch to public mode explicitly before downgrading.")
PYTHON
fi
python3 - "$app_state/bridge.sqlite3" "$scratch/database.partial" <<'PY'
import sqlite3
import sys
from pathlib import Path

source = sqlite3.connect(Path(sys.argv[1]).as_uri() + "?mode=ro", uri=True)
target = sqlite3.connect(sys.argv[2])
source.backup(target)
target.close()
source.close()
PY
mv -T "$scratch/database.partial" "$scratch/database.sqlite3"
install -m 0600 "$scratch/database.sqlite3" "$snapshot.next"
mv -Tf "$snapshot.next" "$snapshot"
switch "$version_dir" current
apply_unit "$version_dir/deploy/tapo-bridge.service"
apply_ontapo_units "$version_dir"
systemctl start "$unit"
health
switch "$old" previous
# From this point on the live database is authoritative even if cleanup fails.
committed=1
rm -f "$app_state/.maintenance"
printf '%s\n' 'Tapo Cloud Bridge passed its health check.'
