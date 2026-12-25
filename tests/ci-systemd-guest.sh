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
    local expected=$1 mode=${2:-protected}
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
    [[ $(curl -sS --noproxy '*' -o /dev/null -w '%{http_code}' -H "X-Tapo-Request: 1" "http://127.0.0.1:$port/api/overview") == 401 ]]
    # Query the running process, not merely the venv currently on disk. Login
    # credentials and cookies live solely inside this one-use VM. The summary
    # reads local metadata/SQLite; it does not refresh the remote package index.
    /usr/bin/python3 -I - "$port" "$expected" "$mode" <<'PY_LIVE'
from http.cookiejar import CookieJar
import json
from pathlib import Path
import sys
from urllib.error import HTTPError
from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler, Request

base = f"http://127.0.0.1:{sys.argv[1]}"
expected, mode = sys.argv[2:]
client = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
headers = {"Content-Type": "application/json", "Origin": base, "X-Tapo-Request": "1"}

def request(path, method="GET", body=None, status=200):
    req = Request(base + path, method=method, headers=headers,
                  data=json.dumps(body).encode() if body is not None else None)
    try:
        with client.open(req, timeout=12) as response:
            assert response.status == status
            return json.load(response)
    except HTTPError as exc:
        assert exc.code == status

password = Path("/root/tapo-smoke-admin").read_text().strip()
if expected != "0.5.2":
    state = request("/api/auth")
    assert state["require_password"] is (mode == "protected") and state["authenticated"] is False
request("/api/login", "POST", {} if mode == "open" else {"password": password})
assert request("/api/ontapo")["bridge"] == expected
if expected != "0.5.2":
    state = request("/api/auth")
    assert state["require_password"] is (mode == "protected") and state["authenticated"] is True
PY_LIVE
}

admin_access() {
    # All credentials are random disposable strings, kept only in the guest.
    # A fresh cookie jar proves that the mode persists independently of sessions.
    /usr/bin/python3 -I - "$port" "$1" <<'PY_ADMIN'
from http.cookiejar import CookieJar
import copy
import json
from pathlib import Path
import secrets
import sys
from urllib.error import HTTPError
from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler, Request

base = f"http://127.0.0.1:{sys.argv[1]}"
operation = sys.argv[2]
credential = Path("/root/tapo-smoke-admin")
password = credential.read_text().strip()
headers = {"Content-Type": "application/json", "Origin": base, "X-Tapo-Request": "1"}

def session(jar=None):
    return build_opener(ProxyHandler({}), HTTPCookieProcessor(jar if jar is not None else CookieJar()))

def request(client, path, method="GET", body=None, status=200):
    req = Request(base + path, method=method, headers=headers,
                  data=json.dumps(body).encode() if body is not None else None)
    try:
        with client.open(req, timeout=12) as response:
            assert response.status == status, (path, response.status)
            return json.load(response)
    except HTTPError as exc:
        assert exc.code == status, (path, exc.code)

jar = CookieJar()
client = session(jar)
protected = request(client, "/api/auth")["require_password"]
request(client, "/api/login", "POST", {"password": password} if protected else {})
old_jar = CookieJar()
for cookie in jar:
    old_jar.set_cookie(copy.copy(cookie))
old_client = session(old_jar)

if operation == "rotate":
    assert protected
    replacement = secrets.token_urlsafe(24)
    request(client, "/api/admin/password", "PUT",
            {"current_password": password, "new_password": replacement})
    credential.write_text(replacement + "\n")
    password = replacement
    required = True
else:
    required = operation == "enable"
    assert protected is not required
    request(client, "/api/admin/access", "PUT",
            {"require_password": required, "current_password": password, "confirmed": True})
request(old_client, "/api/overview", status=401)
state = request(client, "/api/auth")
assert state["require_password"] is required
# The previous cookie was revoked, but a newly issued cookie (or fresh login)
# must give ordinary access with the correct credential or anonymous bootstrap.
new_client = session()
state = request(new_client, "/api/auth")
assert state["require_password"] is required and state["authenticated"] is False
request(new_client, "/api/login", "POST", {"password": password} if required else {})
assert request(new_client, "/api/overview")["worker"] in ("online", "offline")
PY_ADMIN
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

web_update_fixture() {
    # Never publish this fixture. Stage a synthetic next version derived solely
    # from the candidate's exact shipped source. Only its version is changed.
    [[ $scenario == fresh && $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
    local next="${version%.*}.$((10#${version##*.} + 1))"
    local stage="/var/lib/tapo-bridge-updates/staged/$next"
    install -d -o root -g root -m 0700 /var/lib/tapo-bridge-updates/staged "$stage"
    /usr/bin/python3 -I - "$archive" "$stage" "$version" "$next" <<'PY_STAGE'
from pathlib import Path
import sys
import tarfile
import tempfile

archive, stage, version, next_version = sys.argv[1:]
with tempfile.TemporaryDirectory() as work:
    with tarfile.open(archive, "r:gz") as source:
        source.extractall(work, filter="data")
    root = Path(work) / f"tapo-cloud-bridge-v{version}"
    project = root / "pyproject.toml"
    content = project.read_text()
    old = f'version = "{version}"'
    assert content.count(old) == 1
    project.write_text(content.replace(old, f'version = "{next_version}"', 1))
    name = f"tapo-cloud-bridge-v{next_version}"
    with tarfile.open(Path(stage) / f"{name}.tar.gz", "w:gz") as target:
        target.add(root, arcname=name)
PY_STAGE
    (cd "$stage" && sha256sum "./tapo-cloud-bridge-v$next.tar.gz" > SHA256SUMS)
    chmod 0600 "$stage/tapo-cloud-bridge-v$next.tar.gz" "$stage/SHA256SUMS"
    fixture write ci_before_web_update
    # Deliberately test the new normal cookie-bootstrap flow. No administrator
    # credential is passed to the update RPC or even loaded by this client.
    admin_access disable
    health "$version" open
    sha256sum "$config" "$admin" > /root/tapo-web-open-sums
    echo "Testing passwordless local-stage update and rollback through HTTP with synthetic version $next"
    /usr/bin/python3 -I - "$port" "$version" "$next" <<'PY_BROWSER_UPDATE'
from http.cookiejar import CookieJar
import json
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler, Request

base = f"http://127.0.0.1:{sys.argv[1]}"
version, subsequent = sys.argv[2:]
headers = {"Content-Type": "application/json", "Origin": base, "X-Tapo-Request": "1"}

def session():
    return build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))

def request(client, path, method="GET", body=None, status=200):
    req = Request(base + path, method=method, headers=headers,
                  data=json.dumps(body).encode() if body is not None else None)
    with client.open(req, timeout=12) as response:
        assert response.status == status, (path, response.status)
        return json.load(response)

def login(client):
    request(client, "/api/login", "POST", {})

def wait_for(target):
    deadline = time.monotonic() + 720
    client = session()
    while time.monotonic() < deadline:
        try:
            auth = request(client, "/api/auth")
            assert auth["require_password"] is False
            if not auth["authenticated"]:
                login(client)
            result = request(client, "/api/bridge/update")
            if result["state"] in ("failed", "interrupted"):
                raise RuntimeError("Bridge web operation failed or interrupted")
            if result["state"] == "success" and result["current"] == target:
                assert request(client, "/api/ontapo")["bridge"] == target
                return client, result
        except (URLError, OSError):
            # Service restart/maintenance may temporarily reject the session.
            client = session()
        time.sleep(3)
    raise RuntimeError("Bridge web operation timed out")

client = session()
login(client)
before = request(client, "/api/bridge/update")
assert before["current"] == version
checked = request(client, "/api/bridge/update/check", "POST", {})
assert checked["current"] == version
assert checked["available"] == subsequent and checked["source"] == "staged"
assert checked["nonce"]
accepted = request(client, "/api/bridge/update/action", "POST",
                   {"action": "update", "version": subsequent, "confirmed": True, "nonce": checked["nonce"]},
                   status=202)
assert accepted["state"] == "running"
client, after = wait_for(subsequent)
assert after["previous"] == version
assert after["nonce"]
accepted = request(client, "/api/bridge/update/action", "POST",
                   {"action": "rollback", "version": version, "confirmed": True, "nonce": after["nonce"]},
                   status=202)
assert accepted["state"] == "running"
client, after = wait_for(version)
assert after["previous"] == subsequent
PY_BROWSER_UPDATE
    health "$version" open
    sha256sum --status -c /root/tapo-web-open-sums
    fixture read ci_before_web_update
    admin_access enable
    health "$version"
    sha256sum "$config" "$admin" > /root/tapo-config-sums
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
        oldhash=$(awk '$2=="tapo-cloud-bridge-v0.5.2.tar.gz" {print $1}' BASELINE-SHA256SUMS)
        run_installer install-052.sh --bind "$bind" --port "$port" --archive tapo-cloud-bridge-v0.5.2.tar.gz "$oldhash"
        health 0.5.2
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
        # The unchanged credential from 0.5.2 remains valid after upgrade.
        # Rotate it through the API, then opt into passwordless mode and reboot.
        sha256sum --status -c /root/tapo-config-sums
        admin_access rotate
        admin_access disable
        health "$version" open
        sha256sum "$config" "$admin" > /root/tapo-config-sums
    fi
elif [[ $phase == web-update ]]; then
    web_update_fixture
else
    if [[ $scenario == upgrade ]]; then
        health "$version" open
        fixture read ci_after_upgrade
        # The old release has no Bridge update socket. Confirm that a real
        # accepted HTTP rollback can disable its own listener without
        # terminating the already-running privileged connection handler.
        /usr/bin/python3 -I - "$port" "$version" <<'PY_LEGACY_ROLLBACK'
from http.cookiejar import CookieJar
import json
from pathlib import Path
import sys
import time
from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler, Request

base = f"http://127.0.0.1:{sys.argv[1]}"
headers = {"Content-Type": "application/json", "Origin": base, "X-Tapo-Request": "1"}
client = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
def request(path, method="GET", body=None, status=200):
    req = Request(base + path, method=method, headers=headers,
                  data=json.dumps(body).encode() if body is not None else None)
    with client.open(req, timeout=15) as response:
        assert response.status == status
        return json.load(response)
assert request("/api/auth")["require_password"] is False
request("/api/login", "POST", {})
state = request("/api/bridge/update")
assert state["current"] == sys.argv[2] and state["previous"] == "0.5.2"
accepted = request("/api/bridge/update/action", "POST",
                   {"action":"rollback","version":"0.5.2","confirmed":True,"nonce":state["nonce"]},
                   status=202)
assert accepted["state"] == "running"
# Status survives even though the old application cannot serve the new API.
path = Path("/var/lib/tapo-bridge-updates/status.json")
deadline = time.monotonic() + 720
while time.monotonic() < deadline:
    result = json.loads(path.read_text())
    if result["state"] in ("failed", "interrupted"):
        raise RuntimeError("Legacy web rollback failed or interrupted")
    if result["state"] == "success":
        assert result["current"] == "0.5.2" and result["previous"] == sys.argv[2]
        break
    time.sleep(2)
else:
    raise RuntimeError("Legacy web rollback timed out")
PY_LEGACY_ROLLBACK
        [[ ! -e /run/tapo-bridge-update.sock ]]
        health 0.5.2
        [[ $(readlink -f "$current") == "$(cat /root/tapo-baseline-release)" ]]
        fixture read ci_before_upgrade
        fixture read ci_after_upgrade
        sha256sum --status -c /root/tapo-config-sums
        run_installer install.sh --archive "$archive" "$hash"
        # 0.5.2 ignores the extra access-mode fields; its login is protected.
        # Returning to the candidate restores the intentionally retained configuration.
        health "$version" open
        fixture read ci_before_upgrade
        fixture read ci_after_upgrade
        sha256sum --status -c /root/tapo-config-sums
        admin_access enable
        health "$version"
        admin_access disable
        health "$version" open
        # CLI recovery generates a different password AND restores protection.
        runuser -u tapo-bridge -- "$current/venv/bin/tapo-bridge" --state /var/lib/tapo-bridge admin --generate > /root/tapo-smoke-admin.next
        grep -Eq '^[A-Za-z0-9_-]{32}$' /root/tapo-smoke-admin.next
        mv -f /root/tapo-smoke-admin.next /root/tapo-smoke-admin
        health "$version"
        sha256sum "$config" "$admin" > /root/tapo-config-sums
        run_installer install.sh --archive "$archive" "$hash"
        health "$version"
        [[ ! -e /var/backups/tapo-bridge/pending-update && ! -e /var/lib/tapo-bridge/.maintenance ]]
        # No bot token and no provider calls: configure the three-recipient
        # route via the real HTTP entrypoint. A deliberate old-version
        # rollback must now refuse without stopping the current service.
        /usr/bin/python3 -I - "$port" <<'PY_ROUTES'
from http.cookiejar import CookieJar
import json
from pathlib import Path
import sys
from urllib.request import build_opener, HTTPCookieProcessor, ProxyHandler, Request

base = f"http://127.0.0.1:{sys.argv[1]}"
headers = {"Content-Type": "application/json", "Origin": base, "X-Tapo-Request": "1"}
client = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
password = Path("/root/tapo-smoke-admin").read_text().strip()
def request(path, method="GET", body=None):
    req = Request(base + path, method=method, headers=headers,
                  data=json.dumps(body).encode() if body is not None else None)
    with client.open(req, timeout=15) as response:
        assert response.status == 200
        return json.load(response)
request("/api/login", "POST", {"password": password})
saved = request("/api/telegram", "PUT", {"chat_id": "101;202; 303 ;101"})
assert saved["chat_id"] == "101;202;303" and not saved["has_token"]
PY_ROUTES
        before_pid=$(systemctl show -p MainPID --value tapo-bridge.service)
        before_link=$(readlink -f "$current")
        if bash install.sh --rollback >/root/tapo-blocked-rollback.log 2>&1; then
            echo 'Unsafe downgrade unexpectedly succeeded.' >&2
            exit 1
        fi
        grep -Fq 'multi-recipient' /root/tapo-blocked-rollback.log
        [[ $(systemctl show -p MainPID --value tapo-bridge.service) == "$before_pid" ]]
        [[ $(readlink -f "$current") == "$before_link" ]]
        health "$version"
        fixture read ci_before_upgrade
        fixture read ci_after_upgrade
        [[ ! -e /var/backups/tapo-bridge/pending-update && ! -e /var/lib/tapo-bridge/.maintenance ]]
    else
        health "$version"
    fi
fi
sha256sum --status -c /root/tapo-config-sums
df -h /
