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
unit_dir=/etc/systemd/system
unit_file=$unit_dir/$unit
deploy_lock=/run/tapo-bridge-deploy/lock
bridge_update_state=/var/lib/tapo-bridge-updates
bridge_update_socket=/run/tapo-bridge-update.sock
export PIP_DISABLE_PIP_VERSION_CHECK=1
export PIP_NO_CACHE_DIR=1
umask 077

valid_version() {
    [[ $1 =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]
}

validate_version_guards() {
    if [[ -v TAPO_EXPECT_CURRENT || -v TAPO_EXPECT_TARGET || ${TAPO_DEPLOY_INHERITED_LOCK:-0} == 1 ]]; then
        valid_version "${TAPO_EXPECT_CURRENT:-}" && valid_version "${TAPO_EXPECT_TARGET:-}" || return 1
    fi
}

check_expected_current() {
    validate_version_guards && [[ ! -v TAPO_EXPECT_CURRENT || $1 == "$TAPO_EXPECT_CURRENT" ]]
}

check_expected_target() {
    validate_version_guards && [[ ! -v TAPO_EXPECT_TARGET || $1 == "$TAPO_EXPECT_TARGET" ]]
}

verify_inherited_lock() {
    # The same open file description is carried through the root helper,
    # installer and updater. Never unlock while that transaction is active.
    [[ -f $deploy_lock && ! -L $deploy_lock && /proc/$$/fd/9 -ef $deploy_lock ]] || return 1
    flock -n 9
}

require_root() {
    if [[ $EUID -ne 0 ]]; then
        echo 'Run as root.' >&2
        exit 1
    fi
    validate_version_guards || { echo 'Invalid deployment version constraints.' >&2; return 1; }
    [[ ${TAPO_DEPLOY_INHERITED_LOCK:-0} == 0 || ${TAPO_DEPLOY_INHERITED_LOCK:-0} == 1 ]] || return 1
    local lock_dir=${deploy_lock%/*}
    [[ ! -L $lock_dir && ! -L $deploy_lock ]] || return 1
    install -d -m 0700 -o root -g root "$lock_dir" || return 1
    if [[ ${TAPO_DEPLOY_INHERITED_LOCK:-0} == 1 ]]; then
        if [[ $(stat -c '%u' "$deploy_lock") != 0 ]] || ! verify_inherited_lock; then
            echo 'Inherited deployment lock is invalid.' >&2
            return 1
        fi
    else
        exec 9>>"$deploy_lock" || return 1
        flock -n 9 || { echo 'Another Tapo Bridge installation or update is running.' >&2; return 1; }
    fi
}

deployment_python() {
    if [[ -x $app_root/python-3.13/bin/python3 ]]; then
        printf '%s\n' "$app_root/python-3.13/bin/python3"
    else
        printf '%s\n' /usr/bin/python3
    fi
}

candidate() {
    local source=$1 python
    python=$(deployment_python) || return 1
    # The release is owned by root. The service has read/execute access only.
    version_dir=$(mktemp -d "$app_root/releases/release.XXXXXXXX") || return 1
    chmod 0755 "$version_dir" || return 1
    install -d -m 0755 "$version_dir/environments" || return 1
    "$python" -m venv "$version_dir/environments/base" || return 1
    ln -s environments/base "$version_dir/venv" || return 1
    "$version_dir/venv/bin/python" -m pip install --no-input -r "$source/requirements-runtime.txt" 9>&- || return 1
    "$version_dir/venv/bin/python" -m pip install --no-input --no-deps "$source" 9>&- || return 1
    "$version_dir/venv/bin/python" -m pip check 9>&- || return 1
    local bundled
    bundled=$("$version_dir/venv/bin/python" -I -c 'from importlib.metadata import version; print(version("ontapo"))') || return 1
    chmod -R u+rwX,go+rX,go-w "$version_dir/environments/base" || return 1
    as_service env -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY -u http_proxy -u https_proxy -u all_proxy \
        -u SSL_CERT_FILE -u SSL_CERT_DIR "$version_dir/venv/bin/python" -I -m tapo_bridge.ontapo_compat "$bundled" || return 1
    install -d -m 0755 "$version_dir/deploy" || return 1
    install -m 0755 "$source/deploy/update.sh" "$source/deploy/install.sh" "$version_dir/deploy/" || return 1
    install -m 0644 "$source/deploy/common.sh" "$version_dir/deploy/common.sh" || return 1
    install -m 0644 "$source/deploy/tapo-bridge.service" "$version_dir/deploy/tapo-bridge.service" || return 1
    install -m 0644 "$source/deploy/ontapo_update.py" "$source/tapo_bridge/ontapo_index.py" "$version_dir/deploy/" || return 1
    install -m 0644 "$source"/deploy/tapo-ontapo-*.service "$source/deploy/tapo-ontapo-update.socket" "$version_dir/deploy/" || return 1
    install -m 0644 "$source/deploy/bridge_update.py" "$source/deploy/tapo-bridge-update.socket" \
        "$source/deploy/tapo-bridge-update@.service" "$version_dir/deploy/" || return 1
    preserve_ontapo "$version_dir"
}

prepare_ontapo_account() {
    install -d -m 0755 -o root -g root /var/lib/tapo-ontapo || return 1
    if ! id tapo-ontapo-stage >/dev/null 2>&1; then
        useradd --system --user-group --home-dir /nonexistent --shell /usr/sbin/nologin tapo-ontapo-stage || return 1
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
    ) || return 1
    if ! /usr/bin/python3 -I "$target/deploy/ontapo_update.py" preserve "$target" "$selected"; then
        echo "Could not preserve OnTapo $selected in the target release. The active release is unchanged." >&2
        return 1
    fi
}

# These helpers are deliberately explicit about failures: Bash disables
# errexit throughout a function invoked in an if/!/|| test (including rollback).
ontapo_units_match() {
    local target=$1 name
    for name in tapo-ontapo-recover.service tapo-ontapo-update@.service tapo-ontapo-update.socket; do
        [[ -f $unit_dir/$name && ! -L $unit_dir/$name ]] &&
            cmp -s "$target/deploy/$name" "$unit_dir/$name" || return 1
    done
}

apply_ontapo_units() {
    local target=$1
    install -m 0644 "$target"/deploy/tapo-ontapo-*.service "$target/deploy/tapo-ontapo-update.socket" "$unit_dir/" || return 1
    ontapo_units_match "$target" || return 1
    systemctl daemon-reload || return 1
    systemctl enable --now tapo-ontapo-update.socket || return 1
    ontapo_units_match "$target"
}

bridge_release_kind() {
    local target=$1 filename count=0 version
    for filename in bridge_update.py tapo-bridge-update.socket tapo-bridge-update@.service; do
        if [[ -f $target/deploy/$filename && ! -L $target/deploy/$filename ]]; then
            count=$((count + 1))
        elif [[ -e $target/deploy/$filename || -L $target/deploy/$filename ]]; then
            return 1
        fi
    done
    version=$(release_version "$target") || return 1
    valid_version "$version" || return 1
    if (( count == 3 )) && dpkg --compare-versions "$version" ge 0.5.3; then
        printf '%s\n' broker
    elif (( count == 0 )) && dpkg --compare-versions "$version" lt 0.5.3; then
        printf '%s\n' legacy
    else
        # Never treat a partial modern release as a deliberate legacy rollback.
        return 1
    fi
}

prepare_bridge_updates() {
    [[ ! -L $bridge_update_state && ! -L $bridge_update_state/staged ]] || return 1
    install -d -m 0755 -o root -g root "$bridge_update_state" || return 1
    install -d -m 0700 -o root -g root "$bridge_update_state/staged" || return 1
    [[ $(stat -c '%u:%g:%a' "$bridge_update_state") == 0:0:755 &&
        $(stat -c '%u:%g:%a' "$bridge_update_state/staged") == 0:0:700 ]]
}

bridge_socket_absent() {
    [[ ! -e $bridge_update_socket && ! -L $bridge_update_socket &&
        ! -e $unit_dir/tapo-bridge-update.socket && ! -L $unit_dir/tapo-bridge-update.socket &&
        ! -e $unit_dir/tapo-bridge-update@.service && ! -L $unit_dir/tapo-bridge-update@.service &&
        ! -e $unit_dir/sockets.target.wants/tapo-bridge-update.socket &&
        ! -L $unit_dir/sockets.target.wants/tapo-bridge-update.socket ]]
}

bridge_socket_present() {
    [[ -S $bridge_update_socket ]] && systemctl is-active --quiet tapo-bridge-update.socket
}

bridge_units_match() {
    local target=$1 kind name
    kind=$(bridge_release_kind "$target") || return 1
    if [[ $kind == legacy ]]; then
        bridge_socket_absent || return 1
        return 0
    fi
    for name in tapo-bridge-update.socket tapo-bridge-update@.service; do
        [[ -f $unit_dir/$name && ! -L $unit_dir/$name ]] &&
            cmp -s "$target/deploy/$name" "$unit_dir/$name" || return 1
    done
    bridge_socket_present
}

remove_bridge_units() {
    # Stop only the listener, never the active @instance. The root helper
    # handling a rollback to 0.5.2 must live long enough to finish the job.
    if ! bridge_socket_absent; then
        systemctl disable --now tapo-bridge-update.socket || return 1
        [[ ! -e $bridge_update_socket && ! -L $bridge_update_socket ]] || return 1
        rm -f -- "$unit_dir/tapo-bridge-update.socket" "$unit_dir/tapo-bridge-update@.service" || return 1
        systemctl daemon-reload || return 1
    fi
    bridge_socket_absent
}

apply_bridge_units() {
    local target=$1 kind
    kind=$(bridge_release_kind "$target") || return 1
    if [[ $kind == legacy ]]; then
        remove_bridge_units || return 1
        return 0
    fi
    prepare_bridge_updates || return 1
    install -m 0644 "$target/deploy/tapo-bridge-update.socket" "$target/deploy/tapo-bridge-update@.service" "$unit_dir/" || return 1
    systemctl daemon-reload || return 1
    systemctl enable --now tapo-bridge-update.socket || return 1
    bridge_units_match "$target"
}

prepare_bridge_switch() {
    local kind
    kind=$(bridge_release_kind "$1") || return 1
    # A legacy release contains no compatible broker; remove its listener
    # before changing /opt/.../current to the old executable tree.
    if [[ $kind == legacy ]]; then remove_bridge_units || return 1; fi
    return 0
}

as_service() {
    # Never hand the unprivileged process the root deploy lock descriptor.
    runuser -u "$service_user" -- "$@" 9>&-
}

trusted_release() {
    local release=$1 directory uid mode
    [[ $release == "$app_root/releases/"* && ${release##*/} =~ ^release\.[A-Za-z0-9]+$ &&
        ${release%/*} == "$app_root/releases" ]] || return 1
    for directory in "$app_root" "$app_root/releases" "$release" "$release/environments"; do
        [[ -d $directory && ! -L $directory ]] || return 1
        read -r uid mode < <(stat -c '%u %a' "$directory") || return 1
        [[ $mode =~ ^[0-7]+$ ]] || return 1
        if [[ $uid != 0 ]] || (( (8#$mode & 8#022) != 0 )); then return 1; fi
    done
}

release_version() {
    "$1/venv/bin/python" -I -c 'from importlib.metadata import version; print(version("tapo-cloud-bridge"))'
}

link_matches() {
    local target=$1 link=$2 actual
    [[ -n $target && -L $app_root/$link ]] || return 1
    actual=$(readlink -f -- "$app_root/$link") || return 1
    [[ $actual == "$target" && -d $actual ]]
}

link_absent() {
    [[ ! -e $app_root/$1 && ! -L $app_root/$1 ]]
}

switch() {
    local target=$1 link=$2
    [[ $link == current || $link == previous ]] || return 1
    [[ -d $target ]] || return 1
    ln -sfnT "$target" "$app_root/.$link.next" || return 1
    mv -Tf "$app_root/.$link.next" "$app_root/$link" || return 1
    sync "$app_root" || return 1
    link_matches "$target" "$link"
}

unit_matches() {
    [[ -f $unit_file && ! -L $unit_file ]] && cmp -s "$1" "$unit_file"
}

loaded_unit_matches() {
    local fragment needs_reload
    fragment=$(systemctl show -p FragmentPath --value "$unit") || return 1
    needs_reload=$(systemctl show -p NeedDaemonReload --value "$unit") || return 1
    [[ $fragment == "$unit_file" && $needs_reload == no ]]
}

apply_unit() {
    install -m 0644 "$1" "$unit_file.next" || return 1
    mv -Tf "$unit_file.next" "$unit_file" || return 1
    unit_matches "$1" || return 1
    systemctl daemon-reload || return 1
    unit_matches "$1" && loaded_unit_matches
}

release_matches() {
    link_matches "$1" current && unit_matches "$2" && loaded_unit_matches && ontapo_units_match "$1" && bridge_units_match "$1"
}

stop_service() {
    local status pid group killmode
    killmode=$(systemctl show -p KillMode --value "$unit") || return 1
    [[ $killmode == control-group ]] || return 1
    group=$(systemctl show -p ControlGroup --value "$unit") || return 1
    systemctl stop "$unit" || return 1
    status=$(systemctl show -p ActiveState --value "$unit") || return 1
    pid=$(systemctl show -p MainPID --value "$unit") || return 1
    [[ $pid == 0 && ( $status == inactive || $status == failed ) ]] || return 1
    # On a cgroup-v2 host, a surviving worker in the unit's control group
    # must prevent database restore too, even if systemd's MainPID is zero.
    if [[ -n $group && -e /sys/fs/cgroup/cgroup.controllers ]]; then
        [[ $group == /* && $group != / && $group != *..* ]] || return 1
        if [[ -d /sys/fs/cgroup$group ]]; then
            grep -qx 'populated 0' "/sys/fs/cgroup$group/cgroup.events" || return 1
        fi
    fi
}


config_value() {
    # Interpret the uncomplicated systemd EnvironmentFile assignments we use;
    # never source those files as shell programs.
    local key=$1
    /usr/bin/python3 -I - "$environment_file" "$key" <<'PY_CONFIG'
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
value = ""
if path.is_file():
    for line in path.read_text().splitlines():
        match = re.fullmatch(r"\s*" + re.escape(sys.argv[2]) + r"\s*=\s*(.*?)\s*", line)
        if match:
            value = match[1]
            if len(value) >= 2 and value[0] in "'\"" and value[0] == value[-1]:
                value = value[1:-1]
print(value)
PY_CONFIG
}

report_urls() {
    local public_url port bind
    public_url=$(config_value TAPO_PUBLIC_ORIGIN) || return 1
    port=$(config_value TAPO_PORT) || return 1
    bind=$(config_value TAPO_BIND) || return 1
    if [[ -n $public_url ]]; then printf 'Web interface: %s/\n' "${public_url%/}"; return; fi
    /usr/bin/python3 -I - "${bind:-127.0.0.1}" "${port:-8080}" <<'PY_URLS'
import ipaddress
import subprocess
import sys

bind, port = sys.argv[1:]
if bind in {"0.0.0.0", "::"}:
    version = 4 if bind == "0.0.0.0" else 6
    result = subprocess.run(["hostname", "-I"], capture_output=True, text=True, check=False)
    addresses = []
    for item in result.stdout.split():
        try:
            address = ipaddress.ip_address(item)
        except ValueError:
            continue
        if address.version == version and not address.is_loopback and not address.is_link_local:
            addresses.append(str(address))
    if addresses:
        print("Use one of these addresses from your trusted network:")
    else:
        addresses = ["127.0.0.1" if version == 4 else "::1"]
        print("No non-loopback address was detected; local access only until networking is configured.")
else:
    addresses = [bind]
for address in dict.fromkeys(addresses):
    host = "[" + address + "]" if ":" in address else address
    print(f"Web interface: http://{host}:{port}/")
if bind not in {"127.0.0.1", "::1", "localhost"}:
    print("HTTP is for trusted networks only. Use HTTPS or an SSH tunnel for remote access.")
PY_URLS
}

health() {
    local bind port endpoint body
    bind=$(config_value TAPO_BIND) || return 1
    port=$(config_value TAPO_PORT) || return 1
    bind=${bind:-127.0.0.1}
    case "$bind" in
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
