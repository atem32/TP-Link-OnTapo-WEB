# Release notes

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
