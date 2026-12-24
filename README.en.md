# Tapo Cloud Bridge

A self-hosted TP-Link Tapo web client for live view, camera controls, microSD recordings and Telegram delivery. OnTapo 0.1.0 accesses recordings through the TP-Link cloud relay. A camera on another network requires no Tapo Care subscription, VPN, direct IP connection, RTSP or ONVIF. The service reads recordings created by the camera.

[Русская документация](README.md) · [OnTapo API coverage](docs/ontapo-api.md) · [Local Telegram Bot API](docs/telegram-api.md) · [Recording detection](docs/recordings.md)

## Install on Debian 13

Obtain the source using an authorized checkout of the repository or extract the release archive, then run the installer.

```bash
sudo bash deploy/install.sh
```

The installer provides Python 3.13 and FFmpeg, creates the dedicated `tapo-bridge` user, starts the systemd service and prints a generated administrator password once. The UI listens on `127.0.0.1:8080` by default. Forward the container's local port and open `http://127.0.0.1:8080/` on your workstation.

```bash
ssh -N -L 8080:127.0.0.1:8080 admin@lxc-host
```

For HTTPS access, keep the application on loopback behind a reverse proxy that preserves the incoming `Host`. Set `TAPO_PUBLIC_ORIGIN=https://tapo.example.net` in `/etc/tapo-bridge/bridge.env`, including the port if it is non-default. This enables Secure cookies. Restart the service after changes. `TAPO_BIND` and `TAPO_PORT` configure the listener. `TAPO_ALLOWED_HOSTS` accepts a comma-separated list of additional hostnames.

## Connect

1. Sign in as administrator and open **TP-Link account**. Enter the owner's credentials. If prompted for MFA, request an email code and verify it. The bridge does not retain the TP-Link password.
2. Set the bot token and Chat ID under **Telegram**. To use a forum topic, enter its Topic ID. A private supergroup topic URL like `https://t.me/c/123456789/42` typically corresponds to Chat ID `-100123456789` and Topic ID `42`. Give the bot permission to post messages and videos in the group. In a private chat, start the bot first. Save the settings and send a test message.
3. In **Cameras**, enable processing for the cameras you want to monitor. Discovery runs automatically and can also be requested manually. A camera with its own Chat ID uses that destination and its optional Topic ID. An empty Chat ID uses the default destination.
4. Automatic delivery begins with segments whose start time is at or after the first enablement. Use **Import older recordings** to explicitly approve up to 31 camera-local days. Pausing a camera stops polling and new sends for that camera. Resume catches up from its original activation. A request already in progress can finish.

The default poll interval is 30 seconds. The scanner uses the camera's calendar for today and yesterday. SQLite keeps a catch-up cursor for outages and restarts. Configure an IANA time zone per camera if the automatic offset disagrees with the camera's recording calendar.

## Live view and camera controls

- **Live video** starts a relay HLS stream on demand. Select HD or VGA and use the player's audio and fullscreen controls. Live playback requires a browser with H.264/AAC support. Up to three cameras can be watched at once. Snapshots use the OnTapo HD capture method. Short 5–30 second clips use the selected profile. Leaving the page releases the stream. An abandoned connection expires automatically.
- **SD archive** shows the camera-local calendar, timeline, continuous recordings and events. Play, download or enqueue a selected clip using the microSD archive. Delivery status and deduplication are shared with the automatic queue.
- **Camera controls** show firmware, hardware revision, components, clock, orientation, SD status and readable settings. Where PTZ is reported, set a step or recall a saved position. Gateway-restricted settings are shown as read-only when their getters succeed. Camera and microSD monitoring alerts can also be enabled here.

### Camera events

Bridge reads `get_last_alarm()` during polls of enabled cameras and when an administrator opens a camera profile or its archive. Timestamped observations are stored in SQLite and deduplicated by camera, timestamp and returned type. The method exposes only the latest alarm, so earlier events between polls can be missed. Older observations follow the history retention setting. The latest known event stays available on the camera page.

Bridge correlates the event timestamp with the recording's inclusive start and exclusive end on the same camera. It assigns a type when exactly one observed event and one indexed recording match. An unclassified event recording shows **Event — type unknown** in the archive and **Event detected** in English Telegram captions. Select the caption language under **Telegram**. Recording readiness still comes from the microSD index. [Verified types and limitations](docs/ontapo-api.md#типы-событий--alarm-types)

### Download microSD recordings

Select up to 200 recordings across dates for one camera, or export all finished recordings for a day or a range of up to 62 days. A day or range export includes both continuous recordings and events. The archive page shows the preparation phase, completed recording count and file sizes. Download one recording as MP4 or several as a ZIP with uncompressed MP4 entries.

Use **Cancel preparation** to stop the server job. After saving starts, the browser shows transfer progress and provides the download cancel control. Use **Remove from server** to discard the prepared file. Unclaimed results expire after 15 minutes. Preparation stops if the browser stops checking the job for three minutes. The system spool limit and free-space reserve apply to exports. If the archive exceeds the available space, adjust the limit or export a shorter range. Telegram jobs can use the relay between exported clips.

### Install as a browser app

On Windows and macOS, access the server over HTTPS or from a loopback address. In Chrome or Edge, use the install command in the address bar or browser menu. **Settings → Browser app** also offers installation when the browser exposes it. The launcher opens Tapo Cloud Bridge in its own window. You can continue to use the regular browser tab. [Chrome help](https://support.google.com/chrome/answer/9658361) · [Edge help](https://support.microsoft.com/en-us/edge/install-manage-or-uninstall-apps-in-microsoft-edge)

The service worker caches the public offline screen and its stylesheet. The dashboard, credentials, protected API responses and video are fetched from the server. An open window offers a reload when a new interface version becomes available. Finish your current operation before reloading. The existing administrator sign-in applies in both modes.

## Queue and storage

- One delivery worker limits cloud playback and upload concurrency. Camera polling runs independently across cameras. FFmpeg remuxes supported video codecs to MP4, transcodes incompatible video to H.264 and converts audio to AAC as needed.
- Files above the configured limit are split at video keyframes. The public Bot API supports up to 50,000,000 bytes. The official self-hosted server supports up to 2,000,000,000 bytes in `--local` mode. If available keyframes cannot produce compliant parts, the job is marked **Too large**. A previously reduced limit can be changed before retrying. Failed jobs can be discarded in **History** to free temporary storage. [Telegram Bot API](https://core.telegram.org/bots/api#sendvideo)
- Retryable failures use exponential backoff. The default retry limit is `0`, which keeps retrying temporary failures with a capped delay.
- If Telegram might have accepted a part but delivery could not be confirmed, the corresponding job becomes **Verify delivery**. Check the chat before marking the part delivered or choosing to resend it. Telegram Bot API provides no idempotency key for `sendVideo`. Confirmed parts survive restarts and are not resent automatically.
- Temporary files are removed once all parts are confirmed. Completed history and the event log are retained for 90 days by default. Deduplication keys persist after history is pruned. Unresolved jobs remain visible.
- State lives in `/var/lib/tapo-bridge`. Secrets are written atomically with mode `0600` under a `0700` directory. Backups of this directory contain TP-Link and Telegram tokens and need the same access restrictions.

## Operate

```bash
systemctl status tapo-bridge
journalctl -u tapo-bridge -f
curl -fsS http://127.0.0.1:8080/healthz
```

`/healthz` returns HTTP 200 when local workers, SQLite and media binaries are available or 503 for local failures. The protected dashboard shows external service issues. The system journal contains event codes and local identifiers.

To change the administrator password, run the following and restart to invalidate existing admin sessions.

```bash
sudo -u tapo-bridge /opt/tapo-bridge/current/venv/bin/tapo-bridge \
  --state /var/lib/tapo-bridge admin
sudo systemctl restart tapo-bridge
```

### Update and rollback

Use **Settings → OnTapo library** to browse PyPI releases and manage the library independently. When upgrading from 0.2.2, use the updater script extracted from the new release. [OnTapo updates and first upgrade](docs/ontapo-updates.md)

Download `tapo-cloud-bridge-vX.Y.Z.tar.gz` and use the matching SHA-256 value in `SHA256SUMS` from the release.

```bash
sudo /opt/tapo-bridge/current/deploy/update.sh tapo-cloud-bridge-vX.Y.Z.tar.gz <SHA256>
sudo /opt/tapo-bridge/current/deploy/update.sh --rollback
```

The updater builds a separate environment, backs up SQLite and checks the new service while polling and sending are paused. Failed activation restores the prior release and the database snapshot. A manual rollback uses the live database when its schema is compatible with the previous release. If it is incompatible, the updater keeps the current release and the data, including deliveries confirmed since the update. The latest preflight snapshot is stored at `/var/backups/tapo-bridge/pre-update.sqlite3`.

## Develop and test

```bash
python3.13 -m venv .venv
. .venv/bin/activate
pip install -r requirements-runtime.txt '.[test,browser]'
python -m playwright install --no-shell chromium
python -m playwright install --with-deps webkit
pytest -q
tapo-bridge admin
tapo-bridge serve
```

Media tests require `ffmpeg`, `ffprobe`, and `prlimit`. GitHub Actions test pushes to `main`, pull requests and version tags. A passing tag named `vX.Y.Z` that matches the package version publishes an archive, Python packages and their checksums.

Browser tests use desktop Chromium, a Chromium Android phone profile, and WebKit iPhone and iPad profiles. Physical-device acceptance covers Chrome for Android, Safari for iOS, OS download dialogs and Chrome or Edge standalone installation on Windows and macOS.

### Checks requiring real equipment

Use the owner's TP-Link account and a C520WS V2 to validate email MFA, refresh, discovery in its actual region, same-day index visibility, segment finalization, local midnight rollover, microSD loop recording, and playback with audio. Use a real bot to verify group and topic delivery. Validate internet outages and LXC restarts with a backlog on the intended installation. OnTapo's upstream proof of microSD retrieval without Tapo Care is for the TC65. C520WS V2 behavior still needs hardware acceptance on the target firmware. [OnTapo verified behavior](https://github.com/noriellecruz/ontapo#what-works)

The 0.1.0 upgrade preserves delivery history and queue data. Before rolling back to 0.1.0, explicitly select the public Bot API and resume delivery if paused. See the [API coverage and hardware acceptance checklist](docs/ontapo-api.md). Live playback uses a locally packaged [hls.js 1.7.5](https://www.npmjs.com/package/hls.js/v/1.7.5).
