#!/usr/bin/env bash
set -Eeuo pipefail
deploy_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=deploy/common.sh
source "$deploy_dir/common.sh"

require_root
. /etc/os-release
if [[ ${ID:-} != debian || ${VERSION_ID:-} != 13 ]]; then
    echo 'This installer requires Debian 13.' >&2
    exit 1
fi
if [[ -L $app_root/current ]]; then
    echo "Already installed. Use $app_root/current/deploy/update.sh." >&2
    exit 1
fi
if ! systemctl show-environment >/dev/null; then
    echo 'A running systemd system instance is required.' >&2
    exit 1
fi

apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    python3 python3-venv ffmpeg util-linux ca-certificates curl tzdata
if ! id "$service_user" >/dev/null 2>&1; then
    useradd --system --user-group --home-dir "$app_state" --shell /usr/sbin/nologin "$service_user"
fi
install -d -m 0755 "$app_root" "$app_root/releases"
install -d -o "$service_user" -g "$service_user" -m 0700 "$app_state"
install -d -m 0750 /etc/tapo-bridge
prepare_ontapo_account
if [[ ! -e $environment_file ]]; then
    printf '%s\n' 'TAPO_BIND=127.0.0.1' 'TAPO_PORT=8080' >"$environment_file"
fi

version_dir=
installed=0
cleanup() {
    local status=$?
    if (( status != 0 && installed == 0 )); then
        systemctl disable --now "$unit" tapo-ontapo-update.socket >/dev/null 2>&1 || true
        if [[ $(readlink "$app_root/current" || true) == "$version_dir" ]]; then
            rm -f "$app_root/current"
        fi
        if [[ -n $version_dir ]]; then
            rm -rf "$version_dir"
        fi
    fi
}
trap cleanup EXIT
candidate "$(dirname -- "$deploy_dir")"
if [[ ! -f $app_state/secrets/admin.json ]]; then
    echo 'Save this generated administrator password.'
    runuser -u "$service_user" -- "$version_dir/venv/bin/tapo-bridge" --state "$app_state" admin --generate
fi
switch "$version_dir" current
apply_unit "$version_dir/deploy/tapo-bridge.service"
apply_ontapo_units "$version_dir"
systemctl enable --now "$unit"
health
installed=1
printf '\nTapo Cloud Bridge is ready. Default local URL is http://127.0.0.1:8080/\n'
