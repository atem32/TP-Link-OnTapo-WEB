#!/usr/bin/env bash
# Standalone installer. It can be downloaded and run without a source checkout.
set -Eeuo pipefail
umask 077

repository=https://github.com/atem32/TP-Link-Ontapo-WEB
api=https://api.github.com/repos/atem32/TP-Link-Ontapo-WEB
root=/opt/tapo-bridge
managed_python=$root/python-3.13
config=/etc/tapo-bridge/bridge.env
offline=0
rollback=0
check_only=0
install_port=8080
install_bind=0.0.0.0
network_options=0

fail() { printf 'Tapo Cloud Bridge: %s\n' "$*" >&2; exit 1; }

while (( $# )); do
    case "$1" in
        --archive)
            (( $# >= 3 && !offline && !rollback )) || fail 'Use --archive ARCHIVE SHA256.'
            [[ $3 =~ ^[0-9a-fA-F]{64}$ && -f $2 ]] || fail 'A readable archive and its 64-digit SHA-256 are required.'
            local_archive=$(realpath -- "$2")
            expected=${3,,}
            offline=1
            shift 3
            ;;
        --port)
            if [[ ! ${2:-} =~ ^[1-9][0-9]{0,4}$ ]] || (( $2 > 65535 )); then
                fail 'Port must be between 1 and 65535.'
            fi
            install_port=$2
            network_options=1
            shift 2
            ;;
        --bind)
            [[ ${2:-} =~ ^[0-9a-fA-F.:]+$ ]] || fail 'Bind address must be an IPv4 or IPv6 address.'
            install_bind=$2
            network_options=1
            shift 2
            ;;
        --check)
            check_only=1
            shift
            ;;
        --rollback)
            (( !offline && !rollback )) || fail 'Use --rollback by itself.'
            rollback=1
            shift
            ;;
        --help)
            printf '%s\n' 'Usage: install.sh [--bind IP] [--port PORT] [--archive ARCHIVE SHA256] | install.sh --check --archive ARCHIVE SHA256 | install.sh --rollback'
            exit 0
            ;;
        *) fail "Unknown installation option: $1" ;;
    esac
done

(( !rollback || (!network_options && !check_only) )) || fail 'Use --rollback by itself.'
(( !check_only || (offline && !network_options) )) || fail 'Use --check with --archive ARCHIVE SHA256.'

if (( check_only )); then
    scratch=$(mktemp -d "${TMPDIR:-/tmp}/tapo-check.XXXXXXXX")
else
    (( EUID == 0 )) || fail 'Run this script as root.'
    # shellcheck source=/dev/null
    . /etc/os-release
    [[ ${ID:-} == debian && ( ${VERSION_ID:-} == 12 || ${VERSION_ID:-} == 13 ) ]] ||
        fail 'Debian 12 (bookworm) or Debian 13 (trixie) is required.'
    architecture=$(dpkg --print-architecture)
    case "$architecture" in amd64|arm64) ;; *) fail "Unsupported architecture: $architecture. Use amd64 or arm64." ;; esac
    systemctl show-environment >/dev/null 2>&1 || fail 'A running systemd system instance is required. Boot the Debian host or LXC first.'
    # Debian 13 may mount /tmp as tmpfs with half the container memory.
    scratch=$(mktemp -d /var/tmp/tapo-install.XXXXXXXX)
fi
version_dir=
runtime_stage=
fresh_install=0
activated=0
finished=0
cleanup() {
    local rc=$? prior
    trap - EXIT INT TERM HUP
    if (( rc && fresh_install && !finished )); then
        if (( activated )); then
            # Do not remove executable files until the service is truly stopped.
            if ! stop_service || ! systemctl disable --now tapo-bridge.service tapo-ontapo-update.socket; then
                printf 'Could not stop the incomplete installation; leaving its files for recovery.\n' >&2
                exit 1
            fi
            if link_matches "$version_dir" current; then
                if ! rm -f -- "$root/current" || ! sync "$root" || ! link_absent current; then
                    printf 'Could not remove the incomplete current link; leaving its files for recovery.\n' >&2
                    exit 1
                fi
            fi
        fi
        if [[ -n $version_dir ]]; then
            if ! link_absent current; then
                printf 'Unexpected current release link; leaving files for recovery.\n' >&2
                exit 1
            fi
            if ! link_absent previous; then
                if ! prior=$(readlink -f "$root/previous") || [[ $prior == "$version_dir" ]] ||
                    ! link_matches "$prior" previous; then
                    printf 'Unexpected previous release link; leaving files for recovery.\n' >&2
                    exit 1
                fi
            fi
            rm -rf -- "$version_dir" || printf 'Could not clean unused release %s\n' "$version_dir" >&2
        fi
    fi
    if [[ -n $runtime_stage ]]; then rm -rf -- "$runtime_stage"; fi
    rm -rf -- "$scratch"
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
trap 'if (( BASH_SUBSHELL == 0 )); then printf "Tapo Cloud Bridge: installation stopped at line %s. Check the preceding error.\n" "$LINENO" >&2; fi' ERR

if (( !rollback && !check_only )); then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        python3 python3-venv ffmpeg util-linux ca-certificates curl tzdata libgcc-s1 libstdc++6
    install_bind=$(/usr/bin/python3 -I - "$install_bind" <<'PY_BIND'
import ipaddress
import sys

try:
    print(ipaddress.ip_address(sys.argv[1]))
except ValueError:
    raise SystemExit("Bind address must be an IPv4 or IPv6 address.") from None
PY_BIND
    )
fi

download() {
    curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
        --connect-timeout 15 --max-time 180 --retry 2 --max-filesize "$3" --output "$2" "$1"
}

prepare_python() {
    if /usr/bin/python3 -I -c 'import sys; sys.exit(sys.version_info[:2] != (3, 13))'; then
        return 0
    fi
    # Debian 12 supplies system Python 3.11 for OS tools. Use a verified,
    # separate CPython 3.13 for the application and its virtual environments.
    if [[ ! -x $managed_python/bin/python3 ]]; then
        local platform digest file
        case "$architecture" in
            amd64) platform=x86_64; digest=ff74eb4cbfedf13968cb04545b4626bbcd1c05bf976f7dbaa625cb5143ef44b7 ;;
            arm64) platform=aarch64; digest=6ba18019c976442543df14609e3c8d32943a85dff417900cea3fc9290a61748d ;;
        esac
        file=cpython-3.13.18+20261215-$platform-unknown-linux-gnu-install_only_stripped.tar.gz
        download "https://github.com/astral-sh/python-build-standalone/releases/download/20261215/$file" "$scratch/python.tar.gz" 100000000 || return 1
        [[ $(sha256sum <"$scratch/python.tar.gz" | cut -d ' ' -f1) == "$digest" ]] ||
            fail 'CPython archive checksum mismatch.'
        runtime_stage=$(mktemp -d "$root/.python.XXXXXXXX") || return 1
        tar -xzf "$scratch/python.tar.gz" -C "$runtime_stage" --strip-components=1 --no-same-owner || return 1
        chmod -R u+rwX,go+rX,go-w "$runtime_stage" || return 1
        "$runtime_stage/bin/python3" -I -c 'import sqlite3, ssl, sys, venv; sys.exit(sys.version_info[:2] != (3, 13))' || return 1
        mv -T -- "$runtime_stage" "$managed_python" || return 1
        runtime_stage=
    else
        # A previous interrupted installation may have left root-only mode bits.
        chmod -R u+rwX,go+rX,go-w "$managed_python" || return 1
    fi
    export PATH="$managed_python/bin:$PATH"
}

prepare_recovery_order() {
    # Keep the published 0.5.0 recovery unit usable when its socket is
    # started by sockets.target during boot.
    local override=/etc/systemd/system/tapo-ontapo-recover.service.d
    install -d -m 0755 "$override" || return 1
    cat >"$scratch/recovery-order.conf" <<'UNIT' || return 1
[Unit]
DefaultDependencies=no
After=local-fs.target
Before=shutdown.target
Conflicts=shutdown.target
UNIT
    install -m 0644 "$scratch/recovery-order.conf" "$override/bridge-boot-order.conf" || return 1
    systemctl daemon-reload
}

if (( rollback )); then
    [[ -x $root/current/deploy/update.sh ]] || fail 'No installed application can be rolled back.'
    if [[ -x $managed_python/bin/python3 ]]; then export PATH="$managed_python/bin:$PATH"; fi
    "$root/current/deploy/update.sh" --rollback
    exit 0
fi

if (( offline )); then
    [[ $(stat -c %s -- "$local_archive") -le 50000000 ]] || fail 'Release archive is too large.'
    cp -- "$local_archive" "$scratch/bridge.tar.gz"
else
    download "$api/releases/latest" "$scratch/latest.json" 2000000 ||
        fail 'Could not read the latest stable release. For private repositories, obtain the release archive and SHA-256 on an authenticated workstation and use --archive.'
    tag=$(/usr/bin/python3 -I - "$scratch/latest.json" <<'PY'
import json
import re
import sys

with open(sys.argv[1]) as file:
    release = json.load(file)
tag = release.get("tag_name", "")
if release.get("draft") or release.get("prerelease") or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
    raise SystemExit("GitHub did not return a stable release.")
print(tag)
PY
    )
    archive=tapo-cloud-bridge-$tag.tar.gz
    download "$repository/releases/download/$tag/SHA256SUMS" "$scratch/SHA256SUMS" 65536
    expected=$(/usr/bin/python3 -I - "$scratch/SHA256SUMS" "$archive" <<'PY'
import re
import sys

pattern = r"([0-9a-fA-F]{64}) [ *](?:\./)?" + re.escape(sys.argv[2])
with open(sys.argv[1]) as file:
    matches = [match[1].lower() for line in file if (match := re.fullmatch(pattern, line.rstrip("\n")))]
if len(matches) != 1:
    raise SystemExit("Missing or duplicate checksum for the installation archive.")
print(matches[0])
PY
    )
    download "$repository/releases/download/$tag/$archive" "$scratch/bridge.tar.gz" 50000000
fi

[[ $(sha256sum <"$scratch/bridge.tar.gz" | cut -d ' ' -f1) == "$expected" ]] ||
    fail 'Bridge archive checksum mismatch. Nothing was activated.'

source_dir=$(/usr/bin/python3 -I - "$scratch/bridge.tar.gz" "$scratch" "${tag:-}" <<'PY'
import re
import shutil
import sys
import tarfile
import tomllib
from pathlib import Path, PurePosixPath

target = Path(sys.argv[2])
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
    ) or len(paths) != len(set(paths)):
        raise SystemExit("Unexpected or unsafe release archive entries.")
    roots = {path.parts[0] for path in paths}
    if len(roots) != 1 or sum(member.size for member in members) > 100_000_000:
        raise SystemExit("Unexpected release archive layout or size.")
    source = target / roots.pop()
    # Debian 12's system Python may not have tar extraction filters.
    # Create validated regular files ourselves, ignoring owner and special modes.
    for path, member in zip(paths, members):
        destination = target / path
        if member.isdir():
            destination.mkdir(parents=True, exist_ok=True)
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as content, destination.open("xb") as output:
                shutil.copyfileobj(content, output)
required = (
    "pyproject.toml", "requirements-runtime.txt", "deploy/common.sh", "deploy/update.sh",
    "deploy/install.sh", "deploy/tapo-bridge.service", "deploy/ontapo_update.py",
    "deploy/tapo-ontapo-recover.service", "deploy/tapo-ontapo-update@.service",
    "deploy/tapo-ontapo-update.socket", "tapo_bridge/__main__.py", "tapo_bridge/ontapo_index.py",
)
if not all((source / filename).is_file() for filename in required):
    raise SystemExit("Release archive is missing required files.")
version = tomllib.loads((source / "pyproject.toml").read_text())["project"]["version"]
if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) or tuple(map(int, version.split("."))) < (0, 5, 2):
    raise SystemExit("This installer requires a release archive from 0.5.2 onward. Use the older release's own installer for an older archive.")
if source.name != f"tapo-cloud-bridge-v{version}" or (sys.argv[3] and sys.argv[3] != f"v{version}"):
    raise SystemExit("The archive version does not match the release.")
print(source)
PY
)
target_version=${source_dir##*bridge-v}
if (( check_only )); then
    printf 'Tapo Cloud Bridge %s archive checksum and layout verified. Nothing installed.\n' "$target_version"
    exit 0
fi
# The shared deployment code comes from the verified application archive.
# shellcheck source=deploy/common.sh
source "$source_dir/deploy/common.sh"
require_root
[[ ! -e /var/backups/tapo-bridge/pending-update && ! -L /var/backups/tapo-bridge/pending-update ]] ||
    fail 'An interrupted update needs recovery; do not remove its backup or maintenance marker.'
export TMPDIR="$scratch"
install -d -m 0755 "$root" "$root/releases"
prepare_python
prepare_recovery_order

if [[ -L $root/current ]]; then
    if ! trusted_release "$(readlink -f "$root/current")" ||
        [[ ! -x $root/current/deploy/update.sh || ! -x $root/current/venv/bin/python ]]; then
        fail 'The current installation is incomplete. Check the current release link and restore it before updating.'
    fi
    if as_service test -e "$app_state/.maintenance" || as_service test -L "$app_state/.maintenance"; then
        fail 'An interrupted update needs recovery; do not remove its backup or maintenance marker.'
    fi
    current_version=$(release_version "$root/current")
    dpkg --compare-versions "$current_version" ge 0.5.0 ||
        fail 'This installer supports existing installations from 0.5.0 onward.'
    if [[ $current_version == "$target_version" ]]; then
        systemctl enable --now "$unit" tapo-ontapo-update.socket
    elif dpkg --compare-versions "$target_version" gt "$current_version"; then
        flock -u 9
        exec 9>&-
        # Use the verified candidate updater, so upgrades from older versions
        # also benefit from the new deployment safeguards.
        bash "$source_dir/deploy/update.sh" "$scratch/bridge.tar.gz" "$expected"
    else
        fail "Installed version $current_version is newer than $target_version. Use --rollback for a deliberate rollback."
    fi
else
    [[ ! -e $root/current ]] || fail 'Unexpected existing installation path.'
    fresh_install=1
    if ! id "$service_user" >/dev/null 2>&1; then
        useradd --system --user-group --home-dir "$app_state" --shell /usr/sbin/nologin "$service_user"
    fi
    [[ ! -L $app_state ]] || fail 'Unexpected linked application state directory.'
    install -d -o "$service_user" -g "$service_user" -m 0700 "$app_state"
    install -d -m 0750 /etc/tapo-bridge
    prepare_ontapo_account
    if [[ ! -e $config && ! -L $config ]]; then
        (set -o noclobber; printf 'TAPO_BIND=%s\nTAPO_PORT=%s\n' "$install_bind" "$install_port" >"$config")
    fi
    candidate "$source_dir"
    if ! as_service test -f "$app_state/secrets/admin.json"; then
        printf '%s\n' 'Save this generated administrator password.'
        as_service "$version_dir/venv/bin/tapo-bridge" --state "$app_state" admin --generate
    fi
    activated=1
    switch "$version_dir" current || fail 'Could not switch current release.'
    apply_unit "$version_dir/deploy/tapo-bridge.service" || fail 'Could not install the application unit.'
    apply_ontapo_units "$version_dir" || fail 'Could not install OnTapo units.'
    release_matches "$version_dir" "$version_dir/deploy/tapo-bridge.service" || fail 'Could not verify the installed release.'
    systemctl enable --now "$unit"
fi

health || fail 'The service did not pass its health check. See journalctl -u tapo-bridge.'
if (( fresh_install )) && ! release_matches "$version_dir" "$version_dir/deploy/tapo-bridge.service"; then
    fail 'Could not verify the running release.'
fi
finished=1
printf '\nTapo Cloud Bridge %s is ready.\n' "$target_version"
report_urls
