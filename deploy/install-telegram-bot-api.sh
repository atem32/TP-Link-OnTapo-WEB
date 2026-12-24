#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

# Official source plus its pinned TDLib submodule.
source_commit=5df614c91dab8662cfbb24a501ec89949fdcfebb
deploy_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
service_user=telegram-bot-api
credentials=/etc/telegram-bot-api/credentials

if [[ $EUID -ne 0 ]]; then
    echo 'Run as root.' >&2
    exit 1
fi
. /etc/os-release
if [[ ${ID:-} != debian || ${VERSION_ID:-} != 13 ]]; then
    echo 'This installer requires Debian 13.' >&2
    exit 1
fi
if [[ -f $credentials ]]; then
    echo 'Telegram Bot API is already configured.' >&2
    exit 1
fi
if ! systemctl show-environment >/dev/null; then
    echo 'A running systemd system instance is required.' >&2
    exit 1
fi

apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    git ca-certificates cmake build-essential gperf libssl-dev zlib1g-dev curl

if ! id "$service_user" >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /var/lib/telegram-bot-api --shell /usr/sbin/nologin "$service_user"
fi
scratch=$(mktemp -d)
trap 'find "$scratch" -depth -delete' EXIT
chown "$service_user:$service_user" "$scratch"
runuser -u "$service_user" -- git clone --no-checkout https://github.com/tdlib/telegram-bot-api.git "$scratch/source"
runuser -u "$service_user" -- git -C "$scratch/source" checkout --detach "$source_commit"
runuser -u "$service_user" -- git -C "$scratch/source" submodule update --init --recursive
runuser -u "$service_user" -- cmake -S "$scratch/source" -B "$scratch/build" -DCMAKE_BUILD_TYPE=Release
runuser -u "$service_user" -- cmake --build "$scratch/build" --target telegram-bot-api --parallel "${TELEGRAM_BUILD_JOBS:-1}"

if [[ ! -x $scratch/build/telegram-bot-api ]]; then
    echo 'The Telegram Bot API build did not produce an executable.' >&2
    exit 1
fi
read -r -p 'Telegram API ID: ' telegram_api_id
read -r -s -p 'Telegram API Hash: ' telegram_api_hash
printf '\n'
if [[ ! $telegram_api_id =~ ^[1-9][0-9]{0,9}$ || ! $telegram_api_hash =~ ^[a-fA-F0-9]{32}$ ]]; then
    echo 'Expected a numeric API ID and a 32-character hexadecimal API Hash.' >&2
    exit 1
fi
install -d -m 0755 /opt/telegram-bot-api
install -d -m 0700 /etc/telegram-bot-api
install -m 0755 "$scratch/build/telegram-bot-api" /opt/telegram-bot-api/telegram-bot-api
printf 'TELEGRAM_API_ID=%s\nTELEGRAM_API_HASH=%s\n' "$telegram_api_id" "$telegram_api_hash" >"$credentials"
unset telegram_api_id telegram_api_hash
install -m 0644 "$deploy_dir/telegram-bot-api.service" /etc/systemd/system/telegram-bot-api.service
systemctl daemon-reload
systemctl enable --now telegram-bot-api.service
for _ in {1..20}; do
    if status=$(curl --noproxy '*' -sS -I --max-time 2 -o /dev/null -w '%{http_code}' http://127.0.0.1:8081/ 2>/dev/null) &&
        [[ $status =~ ^[24][0-9]{2}$ ]] && systemctl is-active --quiet telegram-bot-api.service; then
        echo 'Telegram Bot API is listening at http://127.0.0.1:8081 (local mode).'
        exit 0
    fi
    sleep 1
done
echo 'The Bot API did not answer on loopback. Check the systemd status and API credentials.' >&2
exit 1
