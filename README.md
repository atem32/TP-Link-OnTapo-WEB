# Tapo Cloud Bridge

Tapo Cloud Bridge is a self-hosted web client and Telegram bridge for TP-Link Tapo cameras. With a supported camera, account and OnTapo version, it can read microSD recordings over TP-Link's cloud infrastructure without Tapo Care, a VPN or a direct connection to the camera. It supports browser live view, selective camera controls, microSD playback and export, camera event labels, and automatic or manual video delivery to Telegram.

[Документация на русском](README.ru.md) · [OnTapo API coverage](docs/ontapo-api.md) · [Releases](https://github.com/atem32/TP-Link-OnTapo-WEB/releases)

## Screenshots

The English web interface, captured from the running application with simulated camera data.

**microSD archive** — select recordings by date and export them as MP4 or ZIP.

![SD archive showing the recording calendar and two selected sample recordings](docs/ui/sd-archive.png)

**Administrator settings** — manage password protection and change the administrator password.

![Administrator settings showing password protection enabled and the password change form](docs/ui/settings.png)

## Requirements

- Debian 12 or 13 with systemd, on amd64 or arm64, including a Debian container on Proxmox LXC. The installer provisions Python 3.13, FFmpeg and the required Python packages.
- Outbound HTTPS access to GitHub, PyPI, TP-Link and the configured Telegram endpoint. Debian 12 uses a separate verified CPython build. Debian 13 uses its packaged Python 3.13.
- Free space for downloaded clips, generated MP4 or ZIP files, and the configured free-space reserve. Keep the spool on local storage.
- A TP-Link account authorized to access each camera. Use the owner account to establish what a camera supports. A shared account can have access to fewer operations.

With a 4 GiB container disk, test one short recording before enabling automatic processing or backfill. The optional local Telegram Bot API and multi-gigabyte exports need separate capacity. Start with standard Telegram limits or leave delivery off. On Debian 13 Proxmox LXC, if the systemd 257 boot warning is accompanied by failed mount units, enable nesting on the unprivileged container and restart it before installing.

## Install

A fresh installation listens on **all IPv4 interfaces** (`0.0.0.0:8080`). Open **`http://<container-IP>:8080/`**, not `0.0.0.0`, in your browser. The generated administrator password is required. Restrict HTTP to a trusted LAN: it does not encrypt passwords, session cookies or video. Do not forward this port from the internet.

For a **private repository**, download the numbered release on a workstation already authenticated to GitHub. Do not put a GitHub access token on the camera host. In a new empty directory:

```sh
gh release download v0.5.5 --repo atem32/TP-Link-OnTapo-WEB --pattern install.sh --pattern install.sh.sha256 --pattern SHA256SUMS --pattern tapo-cloud-bridge-v0.5.5.tar.gz
sha256sum --strict -c install.sh.sha256 && sha256sum --strict --ignore-missing -c SHA256SUMS
```

Transfer those four files over your trusted SSH path. From their directory on the container, as root:

```sh
archive=tapo-cloud-bridge-v0.5.5.tar.gz
sha256sum --strict -c install.sh.sha256 && bash ./install.sh --archive "$archive" "$(awk -v f="./$archive" '$2==f {print $1}' SHA256SUMS)"
```

`--archive` avoids a GitHub download of the Bridge itself; Debian and Python dependencies still need network access. The installer provisions the dependencies, generates the admin password and checks service health. Keep the password private. For public access to the release files, the standalone installer can also select and verify the latest stable archive automatically.

For a publicly downloadable release, run as root:

```sh
apt-get update && apt-get install -y --no-install-recommends ca-certificates curl && (
  set -e
  d=$(mktemp -d)
  trap 'rm -rf -- "$d"' EXIT
  cd "$d"
  base=https://github.com/atem32/TP-Link-OnTapo-WEB/releases/latest/download
  curl -fsSLo install.sh "$base/install.sh"
  curl -fsSLo install.sh.sha256 "$base/install.sh.sha256"
  sha256sum --strict -c install.sh.sha256
  bash ./install.sh
)
```

**Listener options for a fresh installation:** `--bind 127.0.0.1` for loopback only, `--bind ::` for an IPv6 listener, `--port 8081` for a different port. Upgrades leave `/etc/tapo-bridge/bridge.env` unchanged, including old loopback-only installations. To opt in on an existing installation, set `TAPO_BIND=0.0.0.0` there and restart `tapo-bridge.service`. Direct LAN access accepts the destination IP of the connection; for a trusted DNS alias set `TAPO_ALLOWED_HOSTS=tapo.example.net`. Do not use a wildcard hostname.

Use HTTPS on untrusted or shared networks. For a reverse proxy, preserve `Host`, set `TAPO_PUBLIC_ORIGIN=https://tapo.example.net`, restart the service, and restrict the backend port to the proxy. Use loopback when both services share the same host; for a proxy in another LXC, use the backend LAN address and firewall. Alternatively use `--bind 127.0.0.1` and an SSH tunnel:

```sh
ssh -N -L 8080:127.0.0.1:8080 user@debian-host
```

## First use

1. Sign in with the generated password. Open **TP-Link account** and sign in. If prompted for MFA, request and enter the email code. The bridge keeps the cloud session in protected local storage.
2. Open **Cameras**, discover devices and enable automatic processing for the cameras you want to monitor. Approve an older date range explicitly if you want to import recordings created before enablement.
3. In **Telegram**, enter the existing bot token and one or more Chat IDs in the **same field**, separated by semicolons (for example `123456789;987654321;555555555`). Add a Topic ID for a forum topic. Start a private chat with the bot or give it permission to send videos in the group. Save and send a test message. Per-camera routes can override the default route.
4. Use **Live video**, **Camera controls** and **SD archive**. Select one MP4 or export several recordings to ZIP. The archive supports an entire day or a range of up to 62 days.

With several recipients, spaces and duplicate IDs are removed, up to 10 distinct recipients are supported, and the same bot independently sends to each chat. Each private recipient must start the bot first. A Topic ID is only for one matching group destination; clear it when entering several Chat IDs. A nonempty per-camera destination list replaces the global list for that camera; clear the override to inherit it.

For recordings and camera monitoring alerts the route is pinned before the first delivery; each recipient and recording part has its own persistent delivery result. Retries do not resend confirmed parts to other chats. A removed recipient or changed bot credential holds the existing delivery until its original route/token is restored; new recipients get subsequent unpinned work, not additional copies of already-pinned recordings. If upgrading an older partially delivered job and no original bot credential can be verified at migration time, that legacy delivery stays held rather than being sent with a guessed bot. Review the receipt and deliberately discard unresolved work if appropriate. Review uncertain delivery in History before explicitly resending; the Telegram API cannot guarantee exactly-once delivery after an ambiguous network failure. If sharing an existing public Bot API bot with another service, keep public mode and do **not** switch it to the local Bot API or log it out.

The public Telegram Bot API is the default. The official self-hosted Telegram Bot API server is optional and available separately, with larger upload limits and a manual transition using Telegram's `logOut`. [Telegram Bot API setup](docs/telegram-api.md)

To install the PWA, open the bridge through HTTPS or loopback in Chrome or Edge and use the browser's install command. The interface also works in a regular browser tab. The Service Worker caches the public offline screen and its stylesheet.

## Administrator access

Open **Settings → Administrator access** to change the administrator password or disable the requirement to enter a password when opening the web interface. Password protection is on by default for new and existing installations. Turning it off requires the **current password and an explicit confirmation**. Keep the retained password safe: changing it or re-enabling protection always requires that password, even in passwordless mode. You can optionally choose a new password when you re-enable protection. Changing the password or access mode invalidates prior sessions; the current browser receives a new session.

**Passwordless mode is only for a trusted private LAN or VPN.** Every client that can reach the Bridge port or its reverse proxy can view and download recordings, control cameras, change ordinary settings, and initiate standard Bridge updates or rollbacks. This is not an IP access control or an Internet-safe mode. Do not expose it directly or through a publicly reachable reverse proxy. Host and origin checks prevent some cross-site requests, but they do not stop a network client from using the service. In passwordless mode browsers still obtain a same-site session automatically; API clients use `GET /api/auth` and `POST /api/login` with `{}` and `X-Tapo-Request: 1` before using the protected API. Side-effecting JSON GETs also require that header.

If the password or access settings need recovery, run this command **as the host's root user** (the CLI runs under the application service account):

```sh
runuser -u tapo-bridge -- /opt/tapo-bridge/current/venv/bin/tapo-bridge --state /var/lib/tapo-bridge admin
```

Enter the new password twice (14–256 characters). Add `--generate` to print a new random password in your private terminal instead. The command restores password protection, including from passwordless mode, and invalidates earlier sessions without deleting settings, recordings or queue data. Do not put a password on a command line or in public logs. Re-enable the requirement before rolling back: old Bridge 0.5.2 always requires the retained password and does not interpret the new access-mode field; re-upgrading with an unchanged open-mode record re-enters passwordless mode.

## Update, rollback and removal

There are two independent updaters in Settings. **Bridge application updates** install a new stable Bridge release; **OnTapo library** updates only the camera library.

- Bridge 0.5.3 is the first version with application updates in the web interface. Upgrade to it with the installer once. After that, open Settings → Bridge application updates, check for a release, review the version, and confirm the update. The service restarts; if protection is enabled, sign in again. The same panel can roll back to the installed previous release.
- The root-owned broker accepts only the official stable releases of this repository, verifies the published SHA-256 manifest and asset digest when available, and invokes the normal verified archive installer. It cannot accept a web-uploaded archive, an arbitrary checksum, a custom URL or a shell command. No automatic application updates are scheduled. The existing session and an explicit, time-limited version confirmation authorize the operation; no second password entry is required. **When passwordless access is enabled, every reachable client can also initiate these standard application updates and rollbacks.**
- For an offline or private repository, a host administrator may explicitly place the trusted release archive and its verified `SHA256SUMS` in a root-owned, mode-0700 directory `/var/lib/tapo-bridge-updates/staged/<version>/` (both files root-owned mode 0600). Use the exact release filename `tapo-cloud-bridge-v<version>.tar.gz`. The Check button recognizes this root-authorized offline staging; the web interface cannot upload or modify those files. Verify the archive on your authenticated workstation before staging.
- If the previous release is from before 0.5.3, the Bridge update panel disappears after rollback; use the installer to return to a current version. Never overwrite an interrupted deployment or its recovery snapshot. Inspect `/var/lib/tapo-bridge-updates/status.json` and the systemd journal (`journalctl -u 'tapo-bridge-update@*' -b`) if an update fails.

The 0.5.3 recipient migration is additive. Downgrade to 0.5.2 is refused if multiple-recipient routing has been activated or unresolved new delivery state cannot be represented safely by the old worker. This deliberately prevents duplicate or misrouted recordings; no old database snapshot is substituted for live data. Single-recipient installations with no incompatible delivery state retain the ordinary rollback path.

Rerun the same installer to update an existing 0.5.0 or later installation. An already current installation is reused and its health is verified. Upgrades keep the database, secrets and selected compatible OnTapo version. Use **Settings → OnTapo library** to manage that dependency independently. [OnTapo management](docs/ontapo-updates.md)

```sh
bash /root/tapo-bridge-install.sh --rollback
systemctl status tapo-bridge
journalctl -u tapo-bridge -n 50 --no-pager
```

If an update reports an unresolved transaction, **do not remove** `/var/backups/tapo-bridge/pending-update` or `/var/lib/tapo-bridge/.maintenance`, and do not copy an old SQLite snapshot over the live database. As root, record `systemctl status tapo-bridge`, `journalctl -u tapo-bridge -b`, `readlink -f /opt/tapo-bridge/{current,previous}` and the release paths in `pending-update/releases`. Preserve the guest and its protected backup before manual recovery. A stopped service, a running old release and a running candidate require different recovery decisions.

To remove the application while retaining data, stop and disable the Bridge and OnTapo update socket, remove the installed Bridge units and `/opt/tapo-bridge`, then reload systemd. Wait for any update to finish before removal. Keep `/etc/tapo-bridge`, `/var/lib/tapo-bridge` and `/var/lib/tapo-ontapo` if you plan to reinstall.

## Backup and restore

Wait for any application or OnTapo update to finish, then stop `tapo-ontapo-update.socket` and `tapo-bridge.service`. As root, back up `/etc/tapo-bridge`, `/var/lib/tapo-bridge` and `/var/lib/tapo-ontapo` with ownership and permissions preserved. Store the archive with mode `0600` because it contains cloud credentials and may contain recordings. Start both units after the backup.

To restore, install a compatible release first. Stop the same units, restore those directories and verify ownership before starting the services. The Bridge state belongs to `tapo-bridge`. Reinstall the recorded OnTapo version through Settings if needed. Confirm `/healthz` and review outstanding deliveries before resuming.

## Tested scope and limitations

- Bridge 0.5.1 is the first public release. Earlier tags and releases are internal development records.
- Automated tests exercise the supported UI and media pipeline with simulated cloud services, including Chromium and WebKit. Upstream verified microSD retrieval without Tapo Care on TC65. Camera hardware revision, firmware, region and account role can affect results. C520WS V2 and shared-access behavior still require acceptance on the target device.
- OnTapo provides only the latest alarm. Bridge recognizes the confirmed `motion` value and labels other values unknown. Video readiness comes from the microSD recording index. PTZ and related controls depend on reported capabilities and cloud permissions. [Capability matrix](docs/ontapo-api.md) · [Recording detection](docs/recordings.md)
- TP-Link cloud behavior can change. Protect access to the interface and use only accounts and cameras you are authorized to access. See [SECURITY.md](SECURITY.md) for private vulnerability reporting.

## Credits and acknowledgements

Tapo Cloud Bridge is an independent application built on [OnTapo by noriellecruz](https://github.com/noriellecruz/ontapo). It is unaffiliated with TP-Link and the OnTapo author. Thanks to OnTapo and hls.js contributors. See [third-party notices](THIRD_PARTY_NOTICES.md) and [contribution instructions](CONTRIBUTING.md).

## License

The Tapo Cloud Bridge code, including v0.5.0, is available under the [MIT License](LICENSE). Bundled hls.js remains subject to [Apache-2.0](tapo_bridge/static/hls.LICENSE).
