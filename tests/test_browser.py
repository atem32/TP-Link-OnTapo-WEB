import os
import shutil
import socket
import threading
import time

import pytest
import uvicorn
from ontapo import Camera

from tapo_bridge.app import create_app
from tapo_bridge.config import private_dir
from tapo_bridge.security import SecretFiles, store_admin

ADMIN = "browser smoke fixture password"


class BrowserCloud:
    def __init__(self, vault, db):
        self.db = db

    @staticmethod
    def status():
        return {"state": "connected"}

    async def close(self):
        pass

    async def discover(self):
        self.db.discover([Camera("fixture", "Driveway", "C520WS V2", "fixture.tplinkcloud.com")])
        return 1


@pytest.fixture
def browser_url(tmp_path):
    store_admin(SecretFiles(private_dir(tmp_path / "secrets")), ADMIN)
    app = create_app(tmp_path, start_workers=False, cloud_factory=BrowserCloud)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 8
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.03)
        assert server.started
        try:
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(10)


def test_seven_sections_forms_theme_language_and_mobile(browser_url):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        chromium = os.environ.get("CHROMIUM_PATH") or shutil.which("chromium")
        if not chromium and not os.path.exists(runtime.chromium.executable_path):
            pytest.skip("Install Chromium with playwright install chromium")
        browser = runtime.chromium.launch(executable_path=chromium)
        page = browser.new_page(locale="en-US", viewport={"width": 1366, "height": 900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.goto(browser_url)
        page.get_by_label("Password", exact=True).fill(ADMIN)
        page.get_by_role("button", name="Sign in").click()
        playwright.expect(page.get_by_role("heading", name="Overview")).to_be_visible()
        page.get_by_role("link", name="Cameras", exact=True).click()
        page.get_by_role("button", name="Discover cameras").click()
        playwright.expect(page.get_by_role("heading", name="Driveway")).to_be_visible()
        page.get_by_label("Processing enabled").check()
        page.get_by_label("Display name").fill("Carport")
        page.get_by_role("button", name="Save", exact=True).click()
        playwright.expect(page.get_by_role("heading", name="Carport")).to_be_visible()
        page.get_by_role("link", name="Telegram", exact=True).click()
        page.get_by_label("Bot token").fill("123456789:browser-fixture-bot-token123")
        page.get_by_label("Chat ID").fill("-10012345")
        page.get_by_role("button", name="Save", exact=True).click()
        playwright.expect(page.get_by_role("status")).to_have_text("Saved")
        for label in ["History", "TP-Link account", "Settings", "System log"]:
            page.locator("#nav").get_by_role("link", name=label, exact=True).click()
            playwright.expect(page.get_by_role("heading", name=label, exact=True).first).to_be_visible()
        page.get_by_role("button", name="Dark", exact=True).click()
        playwright.expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        page.get_by_role("button", name="Русский").click()
        playwright.expect(page.get_by_role("heading", name="Журнал", exact=True).first).to_be_visible()
        page.set_viewport_size({"width": 375, "height": 812})
        page.locator("#nav").get_by_role("link", name="Главная", exact=True).click()
        playwright.expect(page.get_by_role("heading", name="Главная", exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        page.get_by_role("button", name="Выйти", exact=True).click()
        playwright.expect(page.get_by_role("heading", name="Администратор")).to_be_visible()
        assert errors == []
        browser.close()
