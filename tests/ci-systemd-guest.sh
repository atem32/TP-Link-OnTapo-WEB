#!/usr/bin/env bash
# Called only inside the private, disposable CI VM. Imported fixture: no accounts.
set -Eeuo pipefail
umask 077
scenario=$1 phase=$2 archive=$3 version=$4
cd /home/tapotest/release
# shellcheck source=/dev/null
. /etc/os-release
[[ $ID == debian && ${VERSION_ID%%.*} == 13 && $(cat /proc/1/comm) == systemd ]]
[[ $(getconf _NPROCESSORS_ONLN) == 1 && $(blockdev --getsize64 /dev/vda) == 4294967296 ]]
# Verify guest-visible limits, not just the virtual device size. The official
# cloud image starts at 3 GiB; its filesystem must actually grow on first boot.
root_size=$(df -B1 --output=size / | tail -1)
mem_kib=$(awk '$1 == "MemTotal:" {print $2}' /proc/meminfo)
swap_kib=$(awk '$1 == "SwapTotal:" {print $2}' /proc/meminfo)
(( root_size > 3*1024*1024*1024 && root_size <= 4*1024*1024*1024 ))
(( mem_kib > 360*1024 && mem_kib <= 512*1024 && swap_kib <= 512*1024 ))
printf 'Guest capacity: root=%s bytes, usable RAM=%s KiB, swap=%s KiB\n' "$root_size" "$mem_kib" "$swap_kib"
sha256sum --strict -c install.sh.sha256
hash=$(awk -v name="./$archive" '$2 == name {print $1}' SHA256SUMS)
[[ $hash =~ ^[[:xdigit:]]{64}$ ]]
current=/opt/tapo-bridge/current
admin=/var/lib/tapo-bridge/secrets/admin.json
config=/etc/tapo-bridge/bridge.env
if [[ $scenario == fresh ]]; then port=8080; bind=0.0.0.0; else port=18081; bind=127.0.0.1; fi

run_installer() {
    # Never print the initial random password. On failure report only diagnostic lines.
    if ! bash "$@" >/root/tapo-install-test.log 2>&1; then
        grep -E '^Tapo Cloud Bridge:|^Bridge update:|^ERROR: Could not find a version that satisfies|^E: |^No matching distribution|^Could not ' /root/tapo-install-test.log | tail -15 >&2 || true
        return 1
    fi
    if [[ ! -e /root/tapo-smoke-admin ]] && grep -Fxq 'Save this generated administrator password.' /root/tapo-install-test.log; then
        awk '/^Save this generated administrator password\.$/ {getline; print; exit}' /root/tapo-install-test.log > /root/tapo-smoke-admin
        grep -Eq '^[A-Za-z0-9_-]{32}$' /root/tapo-smoke-admin
    fi
}

health() {
    local expected=$1
    curl -fsS --noproxy '*' --retry 20 --retry-delay 1 --retry-connrefused "http://127.0.0.1:$port/healthz" >/dev/null
    systemctl is-active --quiet tapo-bridge.service
    systemctl is-active --quiet tapo-ontapo-update.socket
    systemctl is-enabled --quiet tapo-bridge.service
    [[ $(systemctl show -p User --value tapo-bridge.service) == tapo-bridge ]]
    grep -Fxq "TAPO_BIND=$bind" "$config" || grep -Fxq "TAPO_BIND=\"$bind\"" "$config"
    grep -Fxq "TAPO_PORT=$port" "$config" || grep -Fxq "TAPO_PORT=\"$port\"" "$config"
    [[ -s $admin ]]
    [[ $("$current/venv/bin/python" -Ic 'from importlib.metadata import version;print(version("tapo-cloud-bridge"))') == "$expected" ]]
    [[ $(ss -H -ltn "sport = :$port" | awk '{print $4}') == "$bind:$port" ]]
    [[ $(curl -sS --noproxy '*' -o /dev/null -w '%{http_code}' "http://127.0.0.1:$port/api/overview") == 401 ]]
    # Query the running process, not merely the venv currently on disk. Login
    # credentials and cookies live solely inside this one-use VM. The summary
    # reads local metadata/SQLite; it does not refresh the remote package index.
    /usr/bin/python3 -I - "$port" "$expected" <<'PY_LIVE'
from http.cookiejar import CookieJar
import json
from pathlib import Path
import sys
from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler, Request

base = f"http://127.0.0.1:{sys.argv[1]}"
client = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
password = Path("/root/tapo-smoke-admin").read_text().strip()
request = Request(base + "/api/login", data=json.dumps({"password": password}).encode(),
                  headers={"Content-Type": "application/json", "Origin": base, "X-Tapo-Request": "1"})
with client.open(request, timeout=12) as login:
    assert login.status == 200
with client.open(base + "/api/ontapo", timeout=12) as response:
    assert response.status == 200 and json.load(response)["bridge"] == sys.argv[2]
PY_LIVE
}

fixture() {
    # Use the same UID and a real existing table rather than replacing the DB.
    runuser -u tapo-bridge -- /usr/bin/python3 -I - "$1" "$2" <<'PY'
import sqlite3, sys
with sqlite3.connect("/var/lib/tapo-bridge/bridge.sqlite3", timeout=15) as db:
    if sys.argv[1] == "write":
        db.execute("INSERT INTO config(key,value) VALUES (?,?)", (sys.argv[2], '"CI fixture"'))
    else:
        assert db.execute("SELECT value FROM config WHERE key=?", (sys.argv[2],)).fetchone() == ('"CI fixture"',)
        assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
PY
}

if [[ $phase == install ]]; then
    run_installer install.sh --check --archive "$archive" "$hash"
    [[ ! -e $current ]]
    if [[ $scenario == fresh ]]; then
        run_installer install.sh --archive "$archive" "$hash"
        health "$version"
        readlink -f "$current" > /root/tapo-before-reinstall
        sha256sum "$config" "$admin" > /root/tapo-config-sums
        run_installer install.sh --archive "$archive" "$hash"
        health "$version"
        [[ $(readlink -f "$current") == "$(cat /root/tapo-before-reinstall)" ]]
    else
        sha256sum --strict -c BASELINE-SHA256SUMS
        oldhash=$(awk '$2=="tapo-cloud-bridge-v0.5.1.tar.gz" {print $1}' BASELINE-SHA256SUMS)
        run_installer install-051.sh --port "$port" --archive tapo-cloud-bridge-v0.5.1.tar.gz "$oldhash"
        health 0.5.1
        sed -i -E 's/^(TAPO_(BIND|PORT))=(.*)$/\1="\3"/' "$config"
        printf '%s\n' '# Preserve this explicit installation setting.' 'TAPO_ALLOWED_HOSTS=fixture.example.test' >> "$config"
        readlink -f "$current" > /root/tapo-baseline-release
        sha256sum "$config" "$admin" > /root/tapo-config-sums
        fixture write ci_before_upgrade
        run_installer install.sh --archive "$archive" "$hash"
        health "$version"
        [[ $(readlink -f /opt/tapo-bridge/previous) == "$(cat /root/tapo-baseline-release)" ]]
        fixture read ci_before_upgrade
        # A later rollback must not discard writes accepted after the upgrader's snapshot.
        fixture write ci_after_upgrade
    fi
else
    health "$version"
    if [[ $scenario == upgrade ]]; then
        fixture read ci_after_upgrade
        run_installer install.sh --rollback
        health 0.5.1
        [[ $(readlink -f "$current") == "$(cat /root/tapo-baseline-release)" ]]
        fixture read ci_before_upgrade
        fixture read ci_after_upgrade
        sha256sum --status -c /root/tapo-config-sums
        run_installer install.sh --archive "$archive" "$hash"
        health "$version"
        fixture read ci_before_upgrade
        fixture read ci_after_upgrade
        [[ ! -e /var/backups/tapo-bridge/pending-update && ! -e /var/lib/tapo-bridge/.maintenance ]]
    fi
fi
sha256sum --status -c /root/tapo-config-sums
df -h /
