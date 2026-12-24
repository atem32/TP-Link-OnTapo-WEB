import json
import os
import shutil
import socket
import stat
import threading
import time

import pytest
import uvicorn
from ontapo import Camera
from test_camera_client import cloud_factory

from tapo_bridge.app import create_app
from tapo_bridge.config import private_dir
from tapo_bridge.process import run_process
from tapo_bridge.security import SecretFiles, store_admin

ADMIN = "browser smoke fixture password"


def browser_cloud(vault, db, footage):
    cloud = cloud_factory({"calls": []})(vault, db)

    async def discover():
        db.discover([Camera("fixture", "Driveway", "C520WS V2", "fixture.tplinkcloud.com")])
        return 1

    async def preview(camera, output, *, seconds, resolution, limit, snapshot=False):
        if output.exists() and stat.S_ISFIFO(output.stat().st_mode):
            await run_process(
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-stream_loop",
                "-1",
                "-re",
                "-i",
                str(footage),
                "-c",
                "copy",
                "-t",
                "24",
                "-f",
                "mpegts",
                "-y",
                str(output),
                deadline=30,
            )
        else:
            shutil.copyfile(footage, output)

    cloud.discover = discover
    cloud.preview = preview
    return cloud


@pytest.fixture
def browser_url(tmp_path, footage):
    vault = SecretFiles(private_dir(tmp_path / "secrets"))
    store_admin(vault, ADMIN)
    vault.write("tapo", {"token": "fixture"})
    app = create_app(
        tmp_path, start_workers=False, cloud_factory=lambda vault, db: browser_cloud(vault, db, footage)
    )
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


def test_sections_forms_theme_language_and_mobile(browser_url):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        chromium = (
            os.environ.get("CHROMIUM_PATH")
            or shutil.which("chromium")
            or shutil.which("google-chrome")
            or runtime.chromium.executable_path
        )
        if not os.path.exists(chromium):
            pytest.skip("Install full Chromium with playwright install --no-shell chromium")
        browser = runtime.chromium.launch(executable_path=chromium)
        page = browser.new_page(locale="en-US", viewport={"width": 1366, "height": 900})
        errors = []
        stream_requests = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        console_errors = []
        page.on(
            "console", lambda event: console_errors.append(event.text) if event.type == "error" else None
        )
        page.on(
            "response",
            lambda response: (
                stream_requests.append((response.url, response.status))
                if "/live/view/" in response.url or "hls.light." in response.url
                else None
            ),
        )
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
        page.locator('form[data-form="telegram"]').get_by_role("button", name="Save", exact=True).click()
        playwright.expect(page.get_by_placeholder("Token saved · enter to replace")).to_be_visible()
        page.get_by_label("API mode").select_option("local")
        page.get_by_label("Local server URL").fill("http://127.0.0.1:8081")
        page.get_by_label("I confirm the API switch or resumption of delivery.").check()
        with page.expect_response(
            lambda response: (
                response.url.endswith("/api/telegram/api") and response.request.method == "PUT"
            )
        ) as saved_endpoint:
            page.locator('form[data-form="ui-telegram-api"]').get_by_role(
                "button", name="Save", exact=True
            ).click()
        assert saved_endpoint.value.json().get("mode") == "local", saved_endpoint.value.json()
        playwright.expect(page.get_by_label("API mode")).to_have_value("local")
        page.locator("#nav").get_by_role("link", name="Camera controls", exact=True).click()
        playwright.expect(page.get_by_role("heading", name="Device information")).to_be_visible(
            timeout=10000
        )
        playwright.expect(page.get_by_role("button", name="Up", exact=True)).to_be_enabled()
        playwright.expect(page.get_by_text("Relay support for reboot is unverified.")).to_be_visible()
        page.locator("#nav").get_by_role("link", name="SD archive", exact=True).click()
        playwright.expect(page.get_by_role("heading", name="Recording calendar")).to_be_visible()
        playwright.expect(page.get_by_role("button", name="Play / download").first).to_be_visible()
        page.locator("#nav").get_by_role("link", name="Live video", exact=True).click()
        page.get_by_role("button", name="Play live").click()
        video = page.locator(".screen video")
        until = time.monotonic() + 25
        while video.evaluate("(element) => element.currentTime") <= 0.1 and time.monotonic() < until:
            page.wait_for_timeout(200)
        assert video.evaluate("(element) => element.currentTime") > 0.1, json.dumps(
            {
                "status": page.locator("[data-live-status]").inner_text(),
                "player": video.evaluate("""(video) => ({
              error: video.error?.message, ready: video.readyState, state: video.networkState,
              src: video.currentSrc, nativeHls: video.canPlayType("application/vnd.apple.mpegurl"),
              hls: Boolean(window.Hls), support: window.Hls?.isSupported(),
              avc: MediaSource.isTypeSupported('video/mp4; codecs="avc1.42E01E"'),
              playbackError: video.dataset.playbackError, reason: video.dataset.playbackReason,
              browser: navigator.userAgent
            })"""),
                "requests": stream_requests[-25:],
                "errors": errors + console_errors,
            },
            indent=2,
        )
        page.get_by_role("button", name="Stop", exact=True).click()
        playwright.expect(page.get_by_text("Preview is stopped.")).to_be_visible()
        for label in ["History", "TP-Link account", "Settings", "System log"]:
            page.locator("#nav").get_by_role("link", name=label, exact=True).click()
            playwright.expect(page.get_by_role("heading", name=label, exact=True).first).to_be_visible()
        page.route(
            "**/api/ontapo/releases?*",
            lambda route: route.fulfill(
                json={
                    "releases": [
                        {"version": "0.1.0", "prerelease": False, "eligible": True, "reason": None}
                    ],
                    "available": None,
                    "checked": 1798100400,
                }
            ),
        )
        page.route(
            "**/api/ontapo/notes?*",
            lambda route: route.fulfill(
                json={
                    "version": "0.1.0",
                    "eligible": True,
                    "conflicts": [],
                    "notes": "Release notes fixture",
                    "description": None,
                    "compare": None,
                    "pypi": "https://pypi.org/project/ontapo/0.1.0/",
                }
            ),
        )
        page.locator("#nav").get_by_role("link", name="Settings", exact=True).click()
        playwright.expect(page.get_by_role("heading", name="OnTapo library")).to_be_visible()
        page.get_by_role("button", name="Check PyPI").click()
        playwright.expect(page.get_by_label("Select a version")).to_have_value("0.1.0")
        page.get_by_role("button", name="View changes").click()
        playwright.expect(page.get_by_text("Release notes fixture")).to_be_visible()
        page.get_by_role("button", name="Dark", exact=True).click()
        playwright.expect(page.locator("html")).to_have_attribute("data-theme", "dark")
        page.get_by_role("button", name="Русский").click()
        playwright.expect(
            page.get_by_role("heading", name="Библиотека OnTapo", exact=True)
        ).to_be_visible()
        page.set_viewport_size({"width": 375, "height": 812})
        page.locator("#nav").get_by_role("link", name="Главная", exact=True).click()
        playwright.expect(page.get_by_role("heading", name="Главная", exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        page.get_by_role("button", name="Выйти", exact=True).click()
        playwright.expect(page.get_by_role("heading", name="Администратор")).to_be_visible()
        assert errors == []
        browser.close()
