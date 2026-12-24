#!/usr/bin/env bash
# CI-only disposable Debian guest. Never run the installer on the runner itself.
set -Eeuo pipefail
umask 077
dist=$(realpath -- "${1:?pass the build_release.py output directory}")
scenario=${2:?fresh or upgrade}
[[ $scenario == fresh || $scenario == upgrade ]]
baseline=${3:-}
guest_test=$(realpath -- "$(dirname -- "$0")/ci-systemd-guest.sh")
work=$(mktemp -d)
pid=
cleanup() {
    if [[ -n $pid ]]; then kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; fi
    rm -rf -- "$work"
}
trap cleanup EXIT
cd "$work"
archive=$(cd "$dist" && printf '%s\n' tapo-cloud-bridge-v*.tar.gz)
[[ $archive =~ ^tapo-cloud-bridge-v[0-9]+\.[0-9]+\.[0-9]+\.tar\.gz$ ]]
version=${archive#tapo-cloud-bridge-v}
version=${version%.tar.gz}
image=debian-13-genericcloud-amd64.qcow2
base=https://cloud.debian.org/images/cloud/trixie/latest
fetch() { curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' --retry 3 "$@"; }
fetch "$base/SHA512SUMS" -o distro-sums
awk -v name="$image" '$2 == name {print}' distro-sums > selected-sum
[[ $(wc -l < selected-sum) == 1 ]]
fetch "$base/$image" -o "$image"
sha512sum --strict -c selected-sum
qemu-img create -q -f qcow2 -F qcow2 -b "$work/$image" "$work/disk.qcow2" 4G
ssh-keygen -q -t ed25519 -N '' -f identity
cat > user-data <<CLOUD
#cloud-config
users:
  - name: tapotest
    groups: [sudo]
    shell: /bin/bash
    lock_passwd: true
    sudo: ["ALL=(ALL) NOPASSWD:ALL"]
    ssh_authorized_keys:
      - $(cat identity.pub)
ssh_pwauth: false
disable_root: true
CLOUD
printf '%s\n' 'instance-id: tapo-smoke' 'local-hostname: tapo-smoke' > meta-data
cloud-localds seed.img user-data meta-data
accel=(-accel tcg -cpu max)
if [[ -r /dev/kvm && -w /dev/kvm ]]; then accel=(-accel kvm -cpu host); fi
qemu-system-x86_64 -machine q35 "${accel[@]}" -m 512 -smp 1 \
    -drive "file=$work/disk.qcow2,if=virtio,format=qcow2" \
    -drive "file=$work/seed.img,if=virtio,format=raw,readonly=on" \
    -nic user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:12222-:22,hostfwd=tcp:127.0.0.1:18080-:8080 \
    -display none -monitor none -serial "file:$work/console.log" &
pid=$!
opts=(-i "$work/identity" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=3
      -o "UserKnownHostsFile=$work/known_hosts" -o StrictHostKeyChecking=accept-new)
remote() { ssh "${opts[@]}" -p 12222 tapotest@127.0.0.1 "$@"; }
online() {
    local previous=${1:-} boot
    for _ in {1..120}; do
        kill -0 "$pid" || return 1
        if boot=$(remote cat /proc/sys/kernel/random/boot_id 2>/dev/null) && [[ -n $boot && $boot != "$previous" ]]; then return 0; fi
        sleep 3
    done
    echo 'The Debian guest did not boot or accept its ephemeral SSH key.' >&2
    return 1
}
online
remote "sudo cloud-init status --wait && mkdir -m 700 release"
scp "${opts[@]}" -P 12222 "$dist/install.sh" "$dist/install.sh.sha256" "$dist/$archive" "$dist/SHA256SUMS" \
    tapotest@127.0.0.1:release/
scp "${opts[@]}" -P 12222 "$guest_test" tapotest@127.0.0.1:release/
if [[ $scenario == upgrade ]]; then
    scp "${opts[@]}" -P 12222 "$baseline/install-052.sh" "$baseline/tapo-cloud-bridge-v0.5.2.tar.gz" "$baseline/BASELINE-SHA256SUMS" tapotest@127.0.0.1:release/
fi
in_guest() { remote sudo bash /home/tapotest/release/ci-systemd-guest.sh "$scenario" "$1" "$archive" "$version"; }
in_guest install
guest_ip=$(remote "ip -o -4 addr show scope global | awk 'NR == 1 {sub(\"/.*\", \"\", \$4); print \$4}'")
[[ $guest_ip == 10.0.2.* ]]
verify_lan() {
    local url=http://127.0.0.1:18080
    curl -fsS --noproxy '*' --retry 12 --retry-connrefused -H "Host: $guest_ip:8080" "$url/healthz" >/dev/null
    [[ $(curl -sS --noproxy '*' -o /dev/null -w '%{http_code}' -H "Host: $guest_ip:8080" -H "X-Tapo-Request: 1" "$url/api/overview") == 401 ]]
    # CI-only synthetic credential flows directly over SSH into the client
    # process, never into its arguments, output, runner files or Actions logs.
    # HTTP crosses the forwarded guest interface, not the guest loopback.
    remote 'sudo cat /root/tapo-smoke-admin' | python3 -c '
import http.client
from http.cookies import SimpleCookie
import json
import sys

host, version = sys.argv[1:]
authority = host + ":8080"
headers = {
    "Host": authority,
    "Origin": "http://" + authority,
    "X-Tapo-Request": "1",
    "Content-Type": "application/json",
}
password = sys.stdin.read().strip()
connection = http.client.HTTPConnection("127.0.0.1", 18080, timeout=20)
try:
    connection.request("POST", "/api/login", json.dumps({"password": password}), headers)
    response = connection.getresponse()
    assert response.status == 200
    cookies = SimpleCookie(response.getheader("Set-Cookie"))
    assert cookies
    response.read()
    headers["Cookie"] = "; ".join(name + "=" + morsel.value for name, morsel in cookies.items())
    connection.request("GET", "/api/ontapo", headers=headers)
    response = connection.getresponse()
    assert response.status == 200 and json.load(response)["bridge"] == version
    connection.request("POST", "/api/logout", headers=headers)
    response = connection.getresponse()
    assert response.status == 200
    response.read()
finally:
    connection.close()
' "$guest_ip" "$version"
    remote 'systemctl is-active --quiet tapo-bridge.service && systemctl is-active --quiet tapo-ontapo-update.socket'
}
if [[ $scenario == fresh ]]; then verify_lan; fi
boot=$(remote cat /proc/sys/kernel/random/boot_id)
remote 'sudo systemctl reboot --no-block' || true
online "$boot"
in_guest rebooted
if [[ $scenario == fresh ]]; then
    verify_lan
    in_guest web-update
    verify_lan
fi
echo "PASS: Debian 13 systemd $scenario acceptance (1 CPU, 512 MiB, 4 GiB)."
