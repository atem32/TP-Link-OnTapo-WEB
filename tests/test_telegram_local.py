import time
from pathlib import Path

import httpx
import pytest
from test_pipeline import queue

from tapo_bridge.app import create_app
from tapo_bridge.config import private_dir
from tapo_bridge.errors import BridgeError
from tapo_bridge.security import SecretFiles, store_admin
from tapo_bridge.service import Service
from tapo_bridge.telegram import CHUNK, LOCAL_MAX, PUBLIC, Telegram, local_address

TOKEN = "123456789:fixture-token-local-server"
HEADERS = {"X-Tapo-Request": "1"}
PASSWORD = "local test administrator password"
LOCAL = "http://127.0.0.1:8081"


@pytest.mark.parametrize(
    "address",
    [
        "http://192.168.10.1:8081",
        "http://example.test",
        "https://api.telegram.org",
        "https://owner:secret@bot.example.test",
        "https://bot.example.test/a",
        "http://127.0.0.1:0",
        "http://127.0.0.1:",
        "http://[::1]:bad",
        "http://127.0.0.1\n",
    ],
)
def test_local_scheme_validation(address):
    with pytest.raises(BridgeError):
        local_address(address)


@pytest.mark.parametrize(
    "address,expected",
    [
        ("http://[::1]:8081/", "http://[::1]:8081"),
        ("https://bot.example.test/", "https://bot.example.test"),
        (LOCAL, LOCAL),
    ],
)
def test_allowed_local_endpoint(address, expected):
    assert local_address(address) == expected


class StreamingServer(httpx.AsyncBaseTransport):
    def __init__(self):
        self.size = 0
        self.largest = 0

    async def handle_async_request(self, request):
        assert request.url.host == "127.0.0.1"
        assert request.url.path == f"/bot{TOKEN}/sendVideo"
        assert request.headers["Content-Type"].startswith("multipart/form-data")
        async for part in request.stream:
            self.size += len(part)
            self.largest = max(self.largest, len(part))
        assert self.size == int(request.headers["Content-Length"])
        assert self.size > LOCAL_MAX
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 141}})


async def test_two_gigabyte_upload_is_streamed(tmp_path: Path):
    target = tmp_path / "large.mp4"
    with target.open("wb") as file:
        file.truncate(LOCAL_MAX)
    server = StreamingServer()
    telegram = Telegram(server)
    try:
        assert await telegram.upload(TOKEN, "-100123", 22, target, "Test", base=LOCAL) == 141
        assert server.largest == CHUNK
    finally:
        await telegram.close()


async def test_redirect_never_receives_token():
    paths = []

    async def mock(request):
        paths.append(request.url.host)
        return httpx.Response(307, headers={"Location": "https://unrelated.invalid/capture"})

    telegram = Telegram(httpx.MockTransport(mock))
    try:
        with pytest.raises(BridgeError, match="telegram_redirect"):
            await telegram.identify(TOKEN, LOCAL)
        assert paths == ["127.0.0.1"]
    finally:
        await telegram.close()


async def test_switch_logout_uses_previous_api_and_pauses(tmp_path):
    calls = []

    async def mock(request):
        calls.append((request.url.host, request.url.path, request.method))
        match request.url.path.rsplit("/", 1)[-1]:
            case "logOut":
                return httpx.Response(200, json={"ok": True, "result": True})
            case "getMe":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": {"id": 912, "first_name": "Door", "username": "door_bot"},
                    },
                )
            case _:
                return httpx.Response(404)

    vault = SecretFiles(private_dir(tmp_path / "secrets"))
    store_admin(vault, PASSWORD)
    vault.write("telegram", TOKEN)
    app = create_app(
        tmp_path, telegram_factory=lambda: Telegram(httpx.MockTransport(mock)), start_workers=False
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            (
                await client.post("/api/login", json={"password": PASSWORD}, headers=HEADERS)
            ).raise_for_status()
            local = {"mode": "local", "address": LOCAL, "max_bytes": LOCAL_MAX}
            assert (
                await client.put("/api/telegram/api", json=local, headers=HEADERS)
            ).status_code == 400
            assert calls == []
            result = await client.post("/api/telegram/server", json=local, headers=HEADERS)
            assert result.json() == {"status": 404}
            assert calls[-1] == ("127.0.0.1", "/", "HEAD")
            result = await client.post(
                "/api/telegram/logout-api", json={"confirmed": True}, headers=HEADERS
            )
            assert result.json()["ok"]
            assert calls[-1] == ("api.telegram.org", f"/bot{TOKEN}/logOut", "POST")
            assert (await client.get("/api/telegram/api")).json()["paused"]
            assert not await app.state.service.work_once()
            (
                await client.put("/api/telegram/api", json={**local, "confirmed": True}, headers=HEADERS)
            ).raise_for_status()
            assert (await client.post("/api/telegram/me", headers=HEADERS)).json()[
                "username"
            ] == "door_bot"
            assert calls[-1] == ("127.0.0.1", f"/bot{TOKEN}/getMe", "POST")
            assert TOKEN not in (await client.get("/api/telegram/api")).text


async def test_switch_does_not_repeat_confirmed_part(storage, tmp_path):
    db, vault = storage
    job = queue(db)
    db.prepared(job["id"], [4, 5])
    db.intent(job["id"], 1, "-100456789", 56)
    db.confirm_part(job["id"], 1, 24)
    vault.write("telegram", TOKEN)
    db.put("telegram_api", {"mode": "local", "address": LOCAL, "max_bytes": LOCAL_MAX})

    class MockMedia:
        def ready(self, job_id):
            return tmp_path

        def clean(self, job_id):
            pass

    class MockBot:
        async def upload(self, token, chat, topic, path, caption, *, base=PUBLIC):
            assert base == LOCAL and path.name == "part-002.mp4"
            assert chat == "-100456789" and topic == 56
            return 25

    (tmp_path / "part-002.mp4").write_bytes(b"part2")
    service = Service(db, vault, None, MockBot(), MockMedia(), lambda: time.time() + 1)
    service.cloud = type("CloudFixture", (), {"usable": True})()
    assert await service.work_once()
    assert [row["message_id"] for row in db.parts(job["id"])] == [24, 25]
