#!/usr/bin/env bash
# Sourced by the installer and updater.
set -Eeuo pipefail

app_root=/opt/tapo-bridge
# shellcheck disable=SC2034
app_state=/var/lib/tapo-bridge
unit=tapo-bridge.service
# shellcheck disable=SC2034
service_user=tapo-bridge
environment_file=/etc/tapo-bridge/bridge.env
unit_file=/etc/systemd/system/$unit
export PIP_DISABLE_PIP_VERSION_CHECK=1
umask 077

require_root() {
    if [[ $EUID -ne 0 ]]; then
        echo 'Run as root.' >&2
        exit 1
    fi
    install -d -m 0700 -o root -g root /run/tapo-bridge-deploy
    exec 9>>/run/tapo-bridge-deploy/lock
    flock -n 9
}

candidate() {
    local source=$1
    # The release is owned by root. The service has read/execute access only.
    version_dir=$(mktemp -d "$app_root/releases/release.XXXXXXXX")
    chmod 0755 "$version_dir"
    install -d -m 0755 "$version_dir/environments"
    python3 -m venv "$version_dir/environments/base"
    ln -s environments/base "$version_dir/venv"
    "$version_dir/venv/bin/python" -m pip install --no-input -r "$source/requirements-runtime.txt"
    "$version_dir/venv/bin/python" -m pip install --no-input --no-deps "$source"
    "$version_dir/venv/bin/python" -m pip check
    chmod -R a+rX "$version_dir/venv"
    install -d -m 0755 "$version_dir/deploy"
    install -m 0755 "$source/deploy/update.sh" "$version_dir/deploy/update.sh"
    install -m 0644 "$source/deploy/common.sh" "$version_dir/deploy/common.sh"
    install -m 0644 "$source/deploy/tapo-bridge.service" "$version_dir/deploy/tapo-bridge.service"
    if [[ -f $source/deploy/ontapo_update.py ]]; then
        install -m 0644 "$source/deploy/ontapo_update.py" "$source/tapo_bridge/ontapo_index.py" "$version_dir/deploy/"
        install -m 0644 "$source"/deploy/tapo-ontapo-*.service "$source/deploy/tapo-ontapo-update.socket" "$version_dir/deploy/"
    fi
    preserve_ontapo "$version_dir"
}

prepare_ontapo_account() {
    install -d -m 0755 -o root -g root /var/lib/tapo-ontapo
    if ! id tapo-ontapo-stage >/dev/null 2>&1; then
        useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin tapo-ontapo-stage
    fi
}

preserve_ontapo() {
    local target=$1 selected
    [[ -f /var/lib/tapo-ontapo/selection.json ]] || return 0
    selected=$(/usr/bin/python3 -I - <<'PY'
import json
import re
from pathlib import Path

value = json.loads(Path("/var/lib/tapo-ontapo/selection.json").read_text())["version"]
if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9.!]{1,64}", value):
    raise SystemExit("Invalid OnTapo selection record.")
print(value)
PY
    )
    if [[ -f $target/deploy/ontapo_update.py ]]; then
        if ! /usr/bin/python3 -I "$target/deploy/ontapo_update.py" preserve "$target" "$selected"; then
            echo "Could not preserve OnTapo $selected in the target release. The active release is unchanged." >&2
            exit 1
        fi
    elif [[ ! -d $target/venv/lib/python3.13/site-packages/ontapo-$selected.dist-info ]]; then
        echo "This Bridge release cannot preserve OnTapo $selected. Select its supported version explicitly first." >&2
        exit 1
    fi
}

apply_ontapo_units() {
    local target=$1
    if [[ -f $target/deploy/ontapo_update.py ]]; then
        install -m 0644 "$target"/deploy/tapo-ontapo-*.service "$target/deploy/tapo-ontapo-update.socket" /etc/systemd/system/
        systemctl daemon-reload
        systemctl enable --now tapo-ontapo-update.socket
    else
        systemctl disable --now tapo-ontapo-update.socket >/dev/null 2>&1 || true
    fi
}

switch() {
    local target=$1 link=$2
    ln -sfn "$target" "$app_root/.$link.next"
    mv -Tf "$app_root/.$link.next" "$app_root/$link"
}

apply_unit() {
    install -m 0644 "$1" "$unit_file.next"
    mv -Tf "$unit_file.next" "$unit_file"
    systemctl daemon-reload
}

health() {
    local bind port endpoint body
    bind=$(sed -nE 's/^TAPO_BIND=([[:alnum:].:_-]+)$/\1/p' "$environment_file" | tail -n 1)
    port=$(sed -nE 's/^TAPO_PORT=([0-9]+)$/\1/p' "$environment_file" | tail -n 1)
    case "${bind:-127.0.0.1}" in
        0.0.0.0) bind=127.0.0.1 ;;
        ::) bind='[::1]' ;;
        *:*) bind="[$bind]" ;;
        "") bind=127.0.0.1 ;;
    esac
    endpoint="http://$bind:${port:-8080}/healthz"
    for _ in {1..20}; do
        if body=$(curl --noproxy '*' -fsS --max-time 2 "$endpoint" 2>/dev/null) &&
            [[ $body == '{"status":"ok"}' ]] && systemctl is-active --quiet "$unit"; then
            sleep 1
            if systemctl is-active --quiet "$unit"; then
                return 0
            fi
        fi
        sleep 1
    done
    journalctl -u "$unit" -n 15 --no-pager >&2 || true
    return 1
}
