# Third-party notices

- [OnTapo](https://github.com/noriellecruz/ontapo), by noriellecruz and contributors, MIT. The installed Python package carries its license. Bridge uses OnTapo as a dependency. See the upstream project's educational-use disclaimer and use only cameras and accounts you are authorized to access.
- [hls.js](https://github.com/video-dev/hls.js) 1.7.5, by Dailymotion and contributors, Apache-2.0. The distributed browser asset retains the [upstream license and copyright](tapo_bridge/static/hls.LICENSE).
- The locked Python runtime includes packages under MIT, BSD-3-Clause, PSF-2.0, MPL-2.0 (certifi), and Apache-2.0 or BSD-2-Clause (packaging). The installer obtains them separately from PyPI, with their license files.
- Debian supplies FFmpeg and its codecs separately under the applicable Debian package licenses. The Debian 12 bootstrap downloads a verified [Astral CPython build](https://github.com/astral-sh/python-build-standalone), whose distribution includes license notices. The optional [Telegram Bot API server](https://github.com/tdlib/telegram-bot-api) is a separate distribution.

The application release packages contain the Bridge source and bundled hls.js. They do not bundle the installed Python, Python dependencies, FFmpeg or Telegram Bot API Server.
