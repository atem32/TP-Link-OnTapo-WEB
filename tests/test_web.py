import httpx
import pytest

from tapo_bridge.app import create_app
from tapo_bridge.config import private_dir
from tapo_bridge.security import SecretFiles, store_admin
from tapo_bridge.telegram import Telegram

ADMIN = "fixture admin password 2026"
TOKEN = "123456789:fixture-token-for-integration"
HEADERS = {"X-Tapo-Request": "1"}


@pytest.fixture
async def client(tmp_path):
    vault = SecretFiles(private_dir(tmp_path / "secrets"))
    store_admin(vault, ADMIN)

    async def respond(request):
        assert request.url.path == f"/bot{TOKEN}/sendMessage"
        data = (await request.aread()).decode()
        assert "chat_id=-1001234" in data
        assert "message_thread_id=89" in data
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 321}})

    app = create_app(
        tmp_path,
        telegram_factory=lambda: Telegram(httpx.MockTransport(respond)),
        start_workers=False,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            yield client


async def login(client):
    return await client.post("/api/login", json={"password": ADMIN}, headers=HEADERS)


async def test_admin_auth_csrf_validation_health_and_cookie_logout(client):
    assert (await client.get("/")).status_code == 200
    assert (await client.get("/healthz")).json().keys() == {"status"}
    assert (await client.get("/api/overview")).status_code == 401
    assert (await client.post("/api/login", json={"password": ADMIN})).status_code == 403
    response = await login(client)
    assert response.status_code == 200
    assert "HttpOnly" in response.headers["Set-Cookie"]
    assert "SameSite=strict" in response.headers["Set-Cookie"]
    assert (await client.get("/api/cloud")).status_code == 200
    assert (
        await client.post("/api/logout", headers={**HEADERS, "Origin": "https://evil.invalid"})
    ).status_code == 403
    response = await client.post(
        "/api/cloud/login", headers=HEADERS, json={"email": "wrong", "password": "unlogged-secret"}
    )
    assert response.status_code == 422
    assert "unlogged-secret" not in response.text
    assert (await client.post("/api/login", content=b"a" * 17000, headers=HEADERS)).status_code == 413
    assert (await client.post("/api/logout", headers=HEADERS)).status_code == 200
    assert (await client.get("/api/overview")).status_code == 401


async def test_telegram_save_mask_test_and_clear(client, caplog):
    await login(client)
    payload = {"token": TOKEN, "chat_id": "-1001234", "topic_id": 89}
    assert (await client.put("/api/telegram", json=payload, headers=HEADERS)).json() == {
        "chat_id": "-1001234",
        "topic_id": 89,
        "has_token": True,
        "caption_language": "ru",
    }
    assert (await client.post("/api/telegram/test?language=ru", headers=HEADERS)).json() == {"ok": True}
    assert (await client.post("/api/telegram/test", headers=HEADERS)).status_code == 429
    assert TOKEN not in (await client.get("/api/telegram")).text
    assert TOKEN not in (await client.get("/api/logs")).text
    assert TOKEN not in caplog.text
    assert (await client.put("/api/telegram", json={"clear_token": True}, headers=HEADERS)).json()[
        "has_token"
    ] is False


async def test_settings_api_and_maintenance(client, tmp_path):
    await login(client)
    settings = (await client.get("/api/settings")).json()
    assert settings["poll_seconds"] == 30
    settings["poll_seconds"] = 45
    assert (await client.put("/api/settings", json=settings, headers=HEADERS)).json()[
        "poll_seconds"
    ] == 45
    assert (await client.get("/api/history?state=sent")).json() == []
    assert (await client.get("/api/logs?level=ERROR")).json() == []
    (tmp_path / ".maintenance").touch()
    assert (await client.put("/api/settings", json=settings, headers=HEADERS)).status_code == 503


async def test_cli_password_change_invalidates_existing_session(client, tmp_path):
    assert (await login(client)).status_code == 200
    store_admin(SecretFiles(tmp_path / "secrets"), "rotated disposable password")
    assert (await client.get("/api/overview")).status_code == 401
    assert (
        await client.post(
            "/api/login", json={"password": "rotated disposable password"}, headers=HEADERS
        )
    ).status_code == 200
