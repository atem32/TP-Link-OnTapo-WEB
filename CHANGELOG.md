# Release notes

## 0.5.5

- Fix Bridge application update discovery and download after a case-only GitHub repository rename. Compare only the owner/repository name case-insensitively; retain exact HTTPS host, release tag, asset path, size, digest and manifest checks. Fetch the validated canonical asset URLs returned by GitHub.

## 0.5.4

- Fix email MFA on OnTapo 0.1.0: use the verified email endpoint with the original login password and require explicit cloud success before reporting that a code was sent. The password stays only in the pending challenge in memory and is released on completion, expiry or cancellation; credentials and raw cloud replies are never logged. Newer OnTapo versions retain the upstream MFA API. See [upstream issue #1](https://github.com/noriellecruz/ontapo/issues/1).

## 0.5.3

- Change the administrator password in **Settings → Administrator access**. The current administrator password is always required, even when passwordless access is enabled. Password changes invalidate existing sessions.
- Fresh and upgraded installations require an administrator password unless the owner explicitly opts out with the current password and a confirmation. This mode is intended only for a trusted private network; anyone who reaches the Bridge or its reverse proxy can view/download recordings, control cameras and change ordinary settings.
- Passwordless browsers obtain an automatic short-lived same-site session; Host/Origin checks and CSRF protections remain active, including JSON GETs that refresh or change state. Native media playback/download retains cookie authentication.
- Keep the retained administrator password. Re-enable protection in the same settings, optionally rotating the password, or reset it locally with the existing admin CLI (which also restores password-required mode).
- Add a separate Bridge application updater in Settings. Explicitly confirm an official stable GitHub release or the installed rollback target. The restricted root broker verifies published archive integrity and reuses the normal installer; no arbitrary uploads, URLs, credentials or automatic Bridge update. A root administrator can pre-stage trusted offline release artifacts.
- Use one Telegram bot with several Chat IDs in the existing field (semicolon-separated, trim/dedupe). Independent durable recipient/part receipts, route snapshots, retry isolation, and held revoked routes preserve delivery and deduplication across restarts. Single-ID settings remain compatible; incompatible downgrade to the old worker is refused without replacing the live database.
- The existing browser session authorizes updates, including in passwordless mode. Preserve application data, credentials and explicit network settings during upgrade and rollback. OnTapo library updates remain separate.

## 0.5.2

- **Installer:** new Debian installations listen on `0.0.0.0:8080` and print usable LAN URLs. Existing bind addresses, ports, credentials and data stay unchanged. Choose `--bind 127.0.0.1` for an SSH tunnel or reverse proxy. Plain HTTP is for a trusted network only.
- Only a configured hostname or the numeric destination of the accepted socket is allowed. Existing admin sessions stop working when the administrator password is reset. Maintenance pauses API reads that could otherwise write state.
- Cloud operations do not apply delayed responses from a previous login. Invalid discovery and index responses no longer replace known state; manual recording delivery retains the selected extent, and confirmed parts are not resent simply because cleanup failed.
- Bound simultaneous live-stream scratch reservations, FFmpeg thread usage and Telegram reply sizes. No schema migration is required.
- The standalone installer and its checksum are included in release assets. Check packages first with `--check --archive ARCHIVE SHA256`. Update staging uses disk rather than small Debian 13 tmpfs mounts; interrupted updates keep a protected recovery record and stop rather than blindly overwriting live SQLite.
- Release gates include the test suite, secret scanning and disposable Debian 13 systemd VMs that exercise a LAN-accessible fresh install, reinstall, boot and an upgrade from the previous release, rollback and re-upgrade with retained test data. These are not hardware or production LXC tests.

## 0.5.1

First release for public distribution.

- License the Bridge code under MIT and include both project and bundled third-party license notices in the distribution.
- Add a standalone Debian 12 and 13 installer that verifies release archives and reuses the existing updater and rollback.
- Use a separate verified Python 3.13 runtime on Debian 12 and make it accessible to the service account.
- Start the OnTapo update socket after recovery during boot. The standalone installer applies the same ordering to 0.5.0 deployments.
- Add secret scanning, reproducible release packaging, project documentation and third-party notices.
- Use 0.5.0 as the deployment baseline and remove internal-version downgrade paths.

Installer acceptance covered clean Debian 12 and 13 amd64 and Debian 13 LXC. The checks included reinstall, upgrade, rollback and service startup after reboot.

## 0.5.0

- Read each active camera's latest alarm through OnTapo and retain observed events in SQLite.
- Show the latest event on the camera page and add event labels to microSD recordings and Telegram video captions when the camera and timestamps give an unambiguous match.
- Recognize the upstream-confirmed `motion` value. Display other observed values as unknown until their meanings are verified.
- Preserve the recording poller, delivery queue and existing receipts through an additive migration.

## 0.4.0

- Install Tapo Cloud Bridge as a standalone browser app with an offline page and an update prompt. The service worker caches only the public offline page and its stylesheet.
- Use the main sections, calendar, inline players and PTZ controls on touch screens in portrait or landscape.
- Export selected microSD recordings, an entire day or a date range as MP4 or ZIP. The archive page shows preparation progress, supports cancellation and shares the camera playback lock with Telegram delivery.
- Run desktop Chromium tests and mobile and tablet browser profiles in Chromium and WebKit.

## 0.3.0

- Manage OnTapo from System Settings, with the PyPI catalog, version notes, manual selection, update policies and installation history.
- Stage verified wheels in a separate environment, check dependencies and API compatibility, and roll back failed systemd activations.
- Preserve the chosen OnTapo version and application data across Bridge releases. Refresh camera capabilities after an environment switch.

## 0.2.2

- Run media and browser release checks on the target Debian 13 platform, using its packaged FFmpeg and Chromium.
- This is the first published 0.2 release. It includes the web client and Bot API features below.

## 0.2.1

- Package live video as fragmented MP4 within HLS. The browser test exercises actual video playback with the full Chromium distribution.

## 0.2.0

- Browser client with per-camera metadata, capability states and PTZ controls based on OnTapo 0.1.0.
- On-demand relay HLS with HD/VGA profiles, browser controls, short MP4 capture and snapshots.
- Camera-local microSD archive with calendar, timeline, independent playback, downloads and manual Telegram delivery.
- Optional Telegram monitoring alerts for camera availability and microSD health.
- Public and self-hosted Telegram Bot API modes with confirmed switching, `getMe` and streaming uploads up to 2000 MB in local mode.
- Additive SQLite extensions preserve existing delivery receipts and permit rollback to 0.1.0 in public Bot API mode.
- C520WS V2 live compatibility and account-specific permissions require hardware acceptance. Reboot remains unverified over the cloud.

## 0.1.0

- Initial microSD-to-Telegram delivery, admin web interface and Debian 13 installer.
