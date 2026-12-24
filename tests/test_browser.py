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


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_administrator_password_and_passwordless_access(browser_url, engine):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        browser = open_browser(runtime, engine)
        page = browser.new_page(locale="en-US")
        fresh = browser.new_page(locale="en-US")
        expect = playwright.expect
        new_password = "browser fixture replacement password"
        final_password = "browser fixture reenabled password"

        def login(tab, password):
            tab.get_by_label("Password", exact=True).fill(password)
            tab.get_by_role("button", name="Sign in").click()
            expect(tab.locator("#shell")).to_be_visible()

        def settings(tab):
            tab.get_by_role("link", name="Settings", exact=True).click()
            expect(tab.get_by_role("heading", name="Administrator access")).to_be_visible()

        def password_form(tab, current, new):
            form = tab.locator('form[data-form="admin-password"]')
            form.locator('[name="current_password"]').fill(current)
            form.locator('[name="new_password"]').fill(new)
            form.locator('[name="confirmation"]').fill(new)
            return form

        def access_form(tab):
            return tab.locator('form[data-form="admin-access"]')

        def confirm_access(tab, accept):
            tab.once("dialog", lambda dialog: dialog.accept() if accept else dialog.dismiss())
            access_form(tab).get_by_role("button", name="Apply access setting").click()

        try:
            page.goto(browser_url)
            login(page, ADMIN)
            settings(page)
            form = password_form(page, "wrong fixture administrator password", new_password)
            with page.expect_response(
                lambda response: response.url.endswith("/api/admin/password")
            ) as bad:
                form.get_by_role("button", name="Change administrator password").click()
            assert bad.value.status == 403
            expect(page.locator("#shell")).to_be_visible()
            # Allow the account-wide failure cooldown to expire.
            page.wait_for_timeout(1200)
            form = password_form(page, ADMIN, new_password)
            with page.expect_response(
                lambda response: response.url.endswith("/api/admin/password")
            ) as good:
                form.get_by_role("button", name="Change administrator password").click()
            assert good.value.ok
            expect(page.get_by_text("Password protection is enabled.")).to_be_visible()

            fresh.goto(browser_url)
            login(fresh, new_password)
            settings(fresh)
            form = access_form(page)
            form.get_by_label("Require password at sign-in").uncheck()
            form.locator('[name="current_password"]').fill(new_password)
            confirm_access(page, False)
            expect(form.get_by_label("Require password at sign-in")).to_be_checked()

            form.get_by_label("Require password at sign-in").uncheck()
            form.locator('[name="current_password"]').fill(new_password)
            with page.expect_response(
                lambda response: response.url.endswith("/api/admin/access")
            ) as off:
                confirm_access(page, True)
            assert off.value.ok
            expect(page.get_by_text("Password protection is disabled.")).to_be_visible()
            expect(page.get_by_role("button", name="Log out")).to_have_count(0)
            # A stale cookie from the old authenticated mode should recover
            # automatically after a protected API request, without login.
            fresh.get_by_role("link", name="Overview", exact=True).click()
            expect(fresh.get_by_role("heading", name="Overview")).to_be_visible()
            expect(fresh.get_by_role("button", name="Log out")).to_have_count(0)
            settings(fresh)
            fresh.reload()
            expect(fresh.get_by_text("Password protection is disabled.")).to_be_visible()
            # A fresh browser with no session should enter automatically as well.
            unauthenticated = browser.new_page(locale="en-US")
            unauthenticated.goto(browser_url)
            expect(unauthenticated.get_by_role("heading", name="Overview")).to_be_visible()
            unauthenticated.close()

            form = access_form(page)
            form.get_by_label("Require password at sign-in").check()
            form.locator('[name="current_password"]').fill(new_password)
            with page.expect_response(lambda response: response.url.endswith("/api/admin/access")) as on:
                confirm_access(page, True)
            assert on.value.ok
            expect(page.get_by_text("Password protection is enabled.")).to_be_visible()
            fresh.reload()
            expect(fresh.get_by_role("button", name="Sign in")).to_be_visible()
            login(fresh, new_password)
            form = access_form(page)
            form.get_by_label("Require password at sign-in").uncheck()
            form.locator('[name="current_password"]').fill(new_password)
            with page.expect_response(
                lambda response: response.url.endswith("/api/admin/access")
            ) as off:
                confirm_access(page, True)
            assert off.value.ok
            expect(page.get_by_text("Password protection is disabled.")).to_be_visible()

            form = access_form(page)
            form.get_by_label("Require password at sign-in").check()
            form.locator('[name="current_password"]').fill(new_password)
            form.locator('[name="new_password"]').fill(final_password)
            form.locator('[name="confirmation"]').fill(final_password)
            with page.expect_response(lambda response: response.url.endswith("/api/admin/access")) as on:
                confirm_access(page, True)
            assert on.value.ok
            expect(page.get_by_text("Password protection is enabled.")).to_be_visible()
            fresh.reload()
            login(fresh, final_password)
            expect(fresh.get_by_role("button", name="Log out")).to_be_visible()
        finally:
            browser.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_bridge_update_panel_requires_version_confirmation(browser_url, engine):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        browser = open_browser(runtime, engine)
        page = browser.new_page(locale="en-US", service_workers="block")
        expect = playwright.expect
        calls = []
        status = {
            "state": "idle",
            "current": "0.5.3",
            "previous": "0.5.2",
            "available": None,
            "nonce": "1" * 32,
            "error": None,
            "source": None,
        }

        def bridge_route(route):
            request = route.request
            if request.url.endswith("/check"):
                assert request.method == "POST"
                status.update(
                    available="0.5.4", source="github", nonce="2" * 32, notes="<b>Not HTML</b>"
                )
            elif request.url.endswith("/action"):
                assert request.method == "POST"
                calls.append(request.post_data_json)
                status.update(state="running")
                route.fulfill(status=202, json=status)
                # Subsequent status reads simulate a completed process restart.
                status.update(
                    state="success",
                    current="0.5.4",
                    previous="0.5.3",
                    available=None,
                    nonce="3" * 32,
                )
                return
            route.fulfill(json=status)

        try:
            page.route("**/api/bridge/update**", bridge_route)
            page.goto(browser_url)
            page.get_by_label("Password", exact=True).fill(ADMIN)
            page.get_by_role("button", name="Sign in").click()
            page.get_by_role("link", name="Settings", exact=True).click()
            panel = page.locator("#bridge-update")
            expect(panel.get_by_role("heading", name="Bridge application updates")).to_be_visible()
            expect(panel.get_by_role("button", name="Install application update")).to_be_disabled()
            panel.get_by_role("button", name="Check for application updates").click()
            expect(panel.get_by_text("0.5.4", exact=True)).to_be_visible()
            expect(panel.locator("pre")).to_have_text("<b>Not HTML</b>")
            expect(panel.locator("pre b")).to_have_count(0)
            # Dismissing the native confirmation cannot call the mutating endpoint.
            page.once("dialog", lambda dialog: dialog.dismiss())
            panel.get_by_role("button", name="Install application update").click()
            assert not calls
            page.once("dialog", lambda dialog: dialog.accept())
            panel.get_by_role("button", name="Install application update").click()
            expect(panel.get_by_text("Operation completed successfully.")).to_be_visible(timeout=10000)
            assert calls == [
                {"action": "update", "version": "0.5.4", "confirmed": True, "nonce": "2" * 32}
            ]
            page.once("dialog", lambda dialog: dialog.dismiss())
            panel.get_by_role("button", name="Roll back application").click()
            assert len(calls) == 1
            page.once("dialog", lambda dialog: dialog.accept())
            with page.expect_response(
                lambda response: response.url.endswith("/api/bridge/update/action")
            ):
                panel.get_by_role("button", name="Roll back application").click()
            assert calls[-1] == {
                "action": "rollback",
                "version": "0.5.3",
                "confirmed": True,
                "nonce": "3" * 32,
            }
        finally:
            browser.close()


@pytest.mark.parametrize("engine", ["chromium", "webkit"])
def test_telegram_single_field_multiple_recipients(browser_url, engine):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        browser = open_browser(runtime, engine)
        page = browser.new_page(locale="en-US", service_workers="block")
        expect = playwright.expect
        try:
            page.goto(browser_url)
            page.get_by_label("Password", exact=True).fill(ADMIN)
            page.get_by_role("button", name="Sign in").click()
            page.get_by_role("link", name="Telegram", exact=True).click()
            form = page.locator('form[data-form="telegram"]')
            expect(form.get_by_label("Chat ID", exact=True)).to_be_visible()
            form.get_by_label("Bot token").fill("123456789:browser-fixture-bot-token123")
            form.get_by_label("Chat ID", exact=True).fill("123456789; 987654321;555555555 ; 123456789")
            with page.expect_response(
                lambda response: (
                    response.url.endswith("/api/telegram") and response.request.method == "PUT"
                )
            ) as saved:
                form.get_by_role("button", name="Save", exact=True).click()
            assert saved.value.ok
            assert saved.value.json()["chat_id"] == "123456789;987654321;555555555"
            expect(form.get_by_label("Chat ID", exact=True)).to_have_value(
                "123456789;987654321;555555555"
            )
            form.get_by_label("Topic ID", exact=True).fill("10")
            with page.expect_response(
                lambda response: (
                    response.url.endswith("/api/telegram") and response.request.method == "PUT"
                )
            ) as rejected:
                form.get_by_role("button", name="Save", exact=True).click()
            assert rejected.value.status == 422
            page.reload()
            expect(form.get_by_label("Chat ID", exact=True)).to_have_value(
                "123456789;987654321;555555555"
            )
            expect(form.get_by_label("Topic ID", exact=True)).to_have_value("")

            page.get_by_role("link", name="Cameras", exact=True).click()
            page.get_by_role("button", name="Discover cameras").click()
            camera = page.locator('form[data-form="camera"]').first
            expect(camera.get_by_label("Chat ID", exact=True)).to_be_visible()
            camera.get_by_label("Chat ID", exact=True).fill("555555555;123456789")
            with page.expect_response(
                lambda response: "/api/cameras/" in response.url and response.request.method == "PUT"
            ) as override:
                camera.get_by_role("button", name="Save", exact=True).click()
            assert override.value.ok
            expect(camera.get_by_label("Chat ID", exact=True)).to_have_value("555555555;123456789")
            camera.get_by_label("Chat ID", exact=True).fill("")
            with page.expect_response(
                lambda response: "/api/cameras/" in response.url and response.request.method == "PUT"
            ) as cleared:
                camera.get_by_role("button", name="Save", exact=True).click()
            assert cleared.value.ok
            expect(camera.get_by_label("Chat ID", exact=True)).to_have_value("")
            # Exercise each recipient's independently displayed progress and
            # address a single ambiguous delivery instead of resending all.
            job = {
                "id": 41,
                "camera": "Driveway",
                "state": "uncertain",
                "start": 1798060000,
                "sent_at": None,
                "bytes": 200000,
                "delivery_chat": "123456789;987654321;555555555",
                "recipient_count": 3,
                "delivered_recipients": 1,
                "parts": 1,
                "delivered_parts": 0,
                "recipients": [
                    {
                        "id": 11,
                        "chat_id": "123456789",
                        "state": "sent",
                        "parts": 1,
                        "delivered_parts": 1,
                    },
                    {
                        "id": 12,
                        "chat_id": "987654321",
                        "state": "uncertain",
                        "parts": 1,
                        "delivered_parts": 0,
                    },
                    {
                        "id": 13,
                        "chat_id": "555555555",
                        "state": "held",
                        "parts": 1,
                        "delivered_parts": 0,
                        "error": "telegram_route_changed",
                    },
                ],
            }
            resolutions = []
            page.route("**/api/history", lambda route: route.fulfill(json=[job]))

            def resolve(route):
                resolutions.append(route.request.post_data_json)
                route.fulfill(json={"ok": True})

            page.route("**/api/history/41/resolve", resolve)
            page.get_by_role("link", name="History", exact=True).click()
            progress = page.get_by_text("Recipients delivered: 1/3")
            expect(progress).to_be_visible()
            progress.click()
            expect(
                page.locator("details.camera-reading").get_by_text("Held for review", exact=True)
            ).to_be_visible()
            page.once("dialog", lambda dialog: dialog.accept())
            with page.expect_response(lambda response: response.url.endswith("/api/history/41/resolve")):
                page.get_by_role("button", name="Mark delivered", exact=True).click()
            assert resolutions == [{"action": "received", "recipient_id": 12}]

        finally:
            browser.close()
