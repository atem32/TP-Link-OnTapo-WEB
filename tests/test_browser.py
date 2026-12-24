import asyncio
import json
import os
import shutil
import socket
import stat
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlsplit
from zipfile import ZIP_STORED, ZipFile

import pytest
import uvicorn
from ontapo import Camera
from test_camera_client import cloud_factory

import tapo_bridge.app as bridge_app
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

    async def download(job, output, limit):
        assert footage.stat().st_size <= limit
        with footage.open("rb") as source, output.open("wb") as target:
            while chunk := source.read(256 * 1024):
                target.write(chunk)
                target.flush()
                await asyncio.sleep(0.10)

    cloud.discover = discover
    cloud.preview = preview
    cloud.download = download
    return cloud


def create_browser_app(tmp_path, footage):
    vault = SecretFiles(private_dir(tmp_path / "secrets"))
    store_admin(vault, ADMIN)
    vault.write("tapo", {"token": "fixture"})
    return create_app(
        tmp_path, start_workers=False, cloud_factory=lambda vault, db: browser_cloud(vault, db, footage)
    )


@contextmanager
def serve_browser_app(app, port=0):
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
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


@pytest.fixture
def browser_url(tmp_path, footage):
    with serve_browser_app(create_browser_app(tmp_path, footage)) as url:
        yield url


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
        playwright.expect(page.get_by_text("Motion detected", exact=True)).to_be_visible()
        playwright.expect(page.get_by_text("Relay support for reboot is unverified.")).to_be_visible()
        page.locator("#nav").get_by_role("link", name="SD archive", exact=True).click()
        playwright.expect(page.get_by_role("heading", name="Recording calendar")).to_be_visible()
        playwright.expect(page.get_by_role("button", name="Play / download").first).to_be_visible()
        playwright.expect(page.get_by_text("Motion detected", exact=True)).to_be_visible()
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
        page.get_by_role("button", name="Меню", exact=True).click()
        page.locator("#nav").get_by_role("link", name="Главная", exact=True).click()
        playwright.expect(page.get_by_role("heading", name="Главная", exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
        page.get_by_role("button", name="Выйти", exact=True).click()
        playwright.expect(page.get_by_role("heading", name="Администратор")).to_be_visible()
        assert errors == []
        browser.close()


def chromium_path(runtime):
    chromium = (
        os.environ.get("CHROMIUM_PATH")
        or shutil.which("chromium")
        or shutil.which("google-chrome")
        or runtime.chromium.executable_path
    )
    if not os.path.exists(chromium):
        pytest.skip("Install full Chromium with playwright install --no-shell chromium")
    return chromium


def open_browser(runtime, engine):
    if engine == "webkit":
        if not os.path.exists(runtime.webkit.executable_path):
            pytest.skip("Install WebKit with playwright install --with-deps webkit")
        return runtime.webkit.launch()
    return runtime.chromium.launch(executable_path=chromium_path(runtime))


def login(page, browser_url):
    page.goto(browser_url)
    page.get_by_label("Password", exact=True).fill(ADMIN)
    page.get_by_role("button", name="Sign in").click()
    page.get_by_role("heading", name="Overview").wait_for()


def go(page, name, touch=False):
    menu = page.get_by_role("button", name="Menu", exact=True)
    if menu.is_visible():
        menu.tap() if touch else menu.click()
    link = page.locator("#nav").get_by_role("link", name=name, exact=True)
    link.tap() if touch else link.click()


def no_horizontal_scroll(page):
    assert page.evaluate("""() => {
      const root = document.documentElement;
      return root.scrollWidth <= root.clientWidth;
    }""")


def test_pwa_public_offline_cache_and_desktop_downloads(browser_url, tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        context = runtime.chromium.launch_persistent_context(
            tmp_path / "pwa-profile", executable_path=chromium_path(runtime), locale="en-US"
        )
        page = context.new_page()
        login(page, browser_url)
        page.evaluate("navigator.serviceWorker.ready")
        page.wait_for_function("() => navigator.serviceWorker.controller !== null")
        # Chromium exposes the desktop installability checks behind CDP.
        desktop = context.new_cdp_session(page)
        assert desktop.send("Page.getInstallabilityErrors")["installabilityErrors"] == []
        manifest = context.request.get(browser_url + "/manifest.webmanifest")
        assert manifest.headers["content-type"] == "application/manifest+json"
        assert manifest.json()["display"] == "standalone"
        assert {icon["sizes"] for icon in manifest.json()["icons"]} == {"192x192", "512x512"}
        go(page, "Cameras")
        page.get_by_role("button", name="Discover cameras").click()
        page.get_by_role("heading", name="Driveway").wait_for()
        go(page, "SD archive")
        page.get_by_role("button", name="Select shown recordings").click()
        page.get_by_role("button", name="Download selection").click()
        playwright.expect(page.locator("#export-state")).to_contain_text(
            "Ready to download", timeout=25000
        )
        playwright.expect(page.locator("#export-size")).to_contain_text("MiB")
        with page.expect_download() as downloaded:
            page.get_by_role("link", name="Download ZIP").click()
        path = downloaded.value.path()
        assert downloaded.value.suggested_filename.endswith(".zip")
        with ZipFile(path) as archive:
            assert archive.testzip() is None
            assert len(archive.infolist()) == 2
            assert all(
                item.filename.endswith(".mp4") and item.compress_type == ZIP_STORED
                for item in archive.infolist()
            )
        page.get_by_role("button", name="Download MP4", exact=True).first.click()
        with page.expect_download() as downloaded:
            page.get_by_role("link", name="Download MP4", exact=True).click(timeout=15000)
        with downloaded.value.path().open("rb") as mp4:
            assert mp4.read(8)[4:] == b"ftyp"
        asset_url = page.locator("#export-file").get_attribute("href")
        assert asset_url
        page.get_by_role("button", name="Remove from server").click()
        assert context.request.get(browser_url + asset_url).status == 404
        protected = page.evaluate("fetch('/api/overview').then(response => response.status)")
        assert protected == 200
        cached_paths = page.evaluate("""async () =>
          (await Promise.all((await caches.keys()).map(async (key) =>
            (await (await caches.open(key)).keys()).map((request) => new URL(request.url).pathname)
          ))).flat().sort()
        """)
        assert cached_paths == ["/static/offline.css", "/static/offline.html"]
        context.set_offline(True)
        assert page.evaluate("fetch('/api/overview').then(() => false, () => true)")
        assert page.evaluate("(url) => fetch(url).then(() => false, () => true)", asset_url)
        page.reload()
        playwright.expect(page.get_by_text("The server is unreachable.", exact=False)).to_be_visible()
        playwright.expect(page.get_by_text("Driveway", exact=True)).to_have_count(0)
        context.set_offline(False)
        page.get_by_role("link", name="Try again / Повторить").click()
        playwright.expect(page.get_by_role("heading", name="Overview")).to_be_visible()
        context.close()


def test_pwa_updates_after_server_restart(tmp_path, footage, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    static = tmp_path / "static"
    shutil.copytree(bridge_app.STATIC, static)
    monkeypatch.setattr(bridge_app, "STATIC", static)
    with playwright.sync_playwright() as runtime, open_browser(runtime, "chromium") as browser:
        page = browser.new_page(locale="en-US")
        with serve_browser_app(create_browser_app(tmp_path, footage)) as url:
            login(page, url)
            page.wait_for_function("() => navigator.serviceWorker.controller !== null")
            page.evaluate("caches.open('another-app')")
        index = static / "index.html"
        index.write_text(index.read_text().replace("<title>", "<title>Updated "))
        offline = static / "offline.html"
        offline.write_text(offline.read_text().replace("The server is unreachable.", "Server offline."))
        with serve_browser_app(create_browser_app(tmp_path, footage), urlsplit(url).port):
            page.evaluate("async () => (await navigator.serviceWorker.ready).update()")
            reload = page.get_by_role("button", name="Reload", exact=True)
            playwright.expect(reload).to_be_visible()
            assert page.title() == "Tapo Cloud Bridge"
            assert sorted(page.evaluate("caches.keys()")) == ["another-app", "tapo-bridge-public"]
            offline_copy = page.evaluate("""async () =>
              (await caches.match('/static/offline.html', {cacheName: 'tapo-bridge-public'})).text()
            """)
            assert "Server offline." in offline_copy
            reload.click()
            playwright.expect(page).to_have_title("Updated Tapo Cloud Bridge")
            playwright.expect(page.get_by_role("heading", name="Administrator")).to_be_visible()


@pytest.mark.parametrize(
    ("engine", "profile", "landscape"),
    [
        ("chromium", "Pixel 7", {"width": 851, "height": 393}),
        ("webkit", "iPhone 13", {"width": 844, "height": 390}),
        ("webkit", "iPad Mini", {"width": 1024, "height": 768}),
    ],
)
def test_touch_archive_ptz_video_and_navigation(browser_url, engine, profile, landscape):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime, open_browser(runtime, engine) as browser:
        context = browser.new_context(**runtime.devices[profile], locale="en-US")
        page = context.new_page()
        login(page, browser_url)
        go(page, "Cameras", touch=True)
        page.get_by_role("button", name="Discover cameras").tap()
        page.get_by_role("heading", name="Driveway").wait_for()
        go(page, "SD archive", touch=True)
        page.locator('#nav[data-expanded="false"]').wait_for(state="attached")
        playwright.expect(page.get_by_text("Motion detected", exact=True)).to_be_visible()
        today = page.locator('.calendar button[aria-pressed="true"]')
        assert today.bounding_box()["height"] >= 44

        def verify_archive_clip(position):
            page.get_by_role("button", name="Play / download").nth(position).tap()
            player = page.locator(".archive-player")
            playwright.expect(player).to_have_attribute("playsinline", "", timeout=12000)
            page.wait_for_function(
                "() => document.querySelector('.archive-player')?.readyState >= 2", timeout=12000
            )

        verify_archive_clip(0)
        no_horizontal_scroll(page)
        page.locator("[data-clip-select]").first.tap()
        playwright.expect(page.locator("#archive-selected")).to_have_text("Selected 1")
        page.get_by_role("button", name="Download whole day").tap()
        cancel = page.get_by_role("button", name="Cancel preparation")
        cancel.tap()
        playwright.expect(page.locator("#export-state")).to_have_text("Preparation cancelled")
        page.get_by_text("Download date range", exact=True).tap()
        page.get_by_role("button", name="Prepare download").tap()
        playwright.expect(page.get_by_role("link", name="Download ZIP")).to_be_visible(timeout=20000)
        page.set_viewport_size(landscape)
        no_horizontal_scroll(page)
        go(page, "Camera controls", touch=True)
        move = page.get_by_role("button", name="Up", exact=True)
        assert move.bounding_box()["height"] >= 44
        with page.expect_response(lambda response: response.url.endswith("/ptz")) as command:
            move.tap()
        assert command.value.request.post_data_json == {"x": 0, "y": 45}
        assert command.value.ok
        no_horizontal_scroll(page)
        go(page, "Live video", touch=True)
        player = page.locator(".screen video")
        playwright.expect(player).to_have_attribute("playsinline", "")
        playable = player.evaluate("""(video) => video.canPlayType("application/vnd.apple.mpegurl") ||
          window.MediaSource?.isTypeSupported('video/mp4; codecs="avc1.42E01E"')""")
        assert playable
        page.get_by_role("button", name="Play live").tap()
        page.wait_for_function(
            "() => document.querySelector('.screen video')?.currentTime > 0.1", timeout=28000
        )
        page.get_by_role("button", name="Stop", exact=True).tap()
        no_horizontal_scroll(page)
        go(page, "System log", touch=True)
        playwright.expect(page.get_by_role("heading", name="System log")).to_be_visible()
        no_horizontal_scroll(page)
