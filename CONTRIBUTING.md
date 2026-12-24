# Contributing

Open an issue for a proposed behavioral change. Include the relevant version, hardware revision, firmware and account role when reporting camera behavior. Use simulated TP-Link and Telegram APIs in automated tests. Mark hardware observations as such and identify the tested model and firmware.

On Debian 13, install Python 3.13, FFmpeg and Git. Run unit and integration tests in a virtual environment. Install Playwright browsers for the browser checks and run those checks serially on machines with limited memory.

```sh
python3.13 -m venv .venv
. .venv/bin/activate
pip install -r requirements-runtime.txt '.[test,browser]'
python -m playwright install --with-deps chromium webkit
ruff check tapo_bridge tests deploy
ruff format --check tapo_bridge tests deploy
pytest -q
shellcheck -x deploy/*.sh
```

Use reserved example domains and synthetic credentials. Keep local secrets, camera exports and databases out of commits, test artifacts and logs. See [SECURITY.md](SECURITY.md) for private reporting.
