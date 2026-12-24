"""Public HTTP API regressions for semicolon-separated Telegram destinations."""

import hashlib
from contextlib import asynccontextmanager
from email.parser import BytesParser
from email.policy import default
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import ValidationError
from test_camera_client import HEADERS, PASSWORD, cloud_factory, seed

from tapo_bridge.app import create_app
from tapo_bridge.config import CameraConfig, Route, TelegramConfig, private_dir, routes, split_chat_ids
from tapo_bridge.security import SecretFiles, store_admin
from tapo_bridge.telegram import Telegram

TOKEN = "123456789:fixture-token-for-integration"
OTHER_TOKEN = "987654321:other-fixture-token-value"
CHATS = ("101", "-100202", "303")


def test_route_normalization_and_legacy_topic():
    legacy = Route(chat_id="-100123", topic_id=77)
    assert legacy.model_dump() == {"chat_id": "-100123", "topic_id": 77}
    assert routes(legacy.chat_id, legacy.topic_id) == (("-100123", 77),)
    merged = TelegramConfig(chat_id=" 101 ; @Example_User ; 101 ; @example_user ; -100202 ")
    assert merged.chat_id == "101;@Example_User;-100202"
    assert routes(merged.chat_id) == (("101", None), ("@Example_User", None), ("-100202", None))
    assert split_chat_ids(";".join(str(i) for i in range(1, 11))) == tuple(str(i) for i in range(1, 11))


@pytest.mark.parametrize(
    "value",
    [
        "1;;2",
        "1;",
        ";1",
        "01;2",
        "1;0",
        "1;@bad!",
        "1;https://evil.invalid",
        "1;1e3",
        "1;２",
        123,
        ";".join(str(i) for i in range(1, 12)),
    ],
)
def test_invalid_route_values_rejected(value):
    with pytest.raises(ValidationError):
        TelegramConfig(chat_id=value)


@pytest.mark.parametrize("route_type", [Route, TelegramConfig, CameraConfig])
def test_topic_not_allowed_for_multiple_destinations(route_type):
    with pytest.raises(ValidationError):
        route_type(chat_id="101;202", topic_id=9)


@asynccontextmanager
async def web(state, transport, *, mismatch=False):
    vault = SecretFiles(private_dir(state / "secrets"))
    store_admin(vault, PASSWORD)
    app = create_app(
        state,
        cloud_factory=cloud_factory({"calls": [], "shared": "shared"}),
        telegram_factory=lambda: Telegram(transport),
        start_workers=False,
    )
    async with app.router.lifespan_context(app):
        seed(app.state.service.db)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.post("/api/login", json={"password": PASSWORD}, headers=HEADERS)
            response.raise_for_status()
            yield app, client, vault


async def configure(client, *, chat_id="101;-100202;303", **kwargs):
    response = await client.put(
        "/api/telegram", json={"chat_id": chat_id, "token": TOKEN, **kwargs}, headers=HEADERS
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_global_multi_route_persistence_and_per_camera_override(tmp_path, caplog):
    def no_provider(_):
        pytest.fail("Configuration must not call Telegram")

    async with web(tmp_path, httpx.MockTransport(no_provider)) as (app, client, _):
        result = await configure(client, chat_id=" 101 ; -100202 ; 101 ; 303 ")
        assert result["chat_id"] == ";".join(CHATS)
        assert result["has_token"] is True
        db = app.state.service.db
        assert db.get("telegram_multi_route_used") is True
        marker = hashlib.sha256(TOKEN.encode()).hexdigest()
        assert db.get("telegram_route_token") == marker
        original = db.get("telegram_route")
        # No topic or invalid list may be committed, and the token binding
        # must remain unchanged after the rejected request.
        invalid = await client.put(
            "/api/telegram", headers=HEADERS, json={"chat_id": "101;202", "topic_id": 1}
        )
        assert invalid.status_code == 422
        assert db.get("telegram_route") == original
        camera = await client.put(
            "/api/cameras/1", headers=HEADERS, json={"chat_id": "404; 505;404", "enabled": True}
        )
        assert camera.status_code == 200, camera.text
        assert camera.json()["chat_id"] == "404;505"
        inherit = await client.put("/api/cameras/2", headers=HEADERS, json={"enabled": True})
        assert inherit.status_code == 200 and inherit.json()["chat_id"] is None
        listing = (await client.get("/api/cameras", headers=HEADERS)).json()
        assert {item["id"]: item["chat_id"] for item in listing} == {1: "404;505", 2: None}
        assert db.get("telegram_route") == original
        shown = (await client.get("/api/telegram", headers=HEADERS)).text
        logs = (await client.get("/api/logs", headers=HEADERS)).text
        for secret in (TOKEN, marker):
            assert secret not in shown + logs + caplog.text
        # Once multi-recipient mode is used, reverting to a single route may
        # not erase the durable compatibility guard.
        await configure(client, chat_id="303")
        assert db.get("telegram_multi_route_used") is True

    async with web(tmp_path, httpx.MockTransport(no_provider)) as (app, client, _):
        assert (await client.get("/api/telegram", headers=HEADERS)).json()["chat_id"] == "303"
        assert app.state.service.db.get("telegram_multi_route_used") is True
        assert app.state.service.db.get("telegram_route_token") == marker


async def test_direct_message_test_attempts_all_distinct_recipients(tmp_path, caplog):
    calls = []

    async def send(request):
        assert request.url.host == "api.telegram.org"
        assert request.url.path == f"/bot{TOKEN}/sendMessage"
        fields = parse_qs((await request.aread()).decode())
        chat = fields["chat_id"][0]
        calls.append(chat)
        if chat == CHATS[1]:
            return httpx.Response(
                400, json={"ok": False, "error_code": 400, "description": "Chat not found"}
            )
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    async with web(tmp_path, httpx.MockTransport(send)) as (app, client, _):
        await configure(client, chat_id="101;-100202;303;101")
        response = await client.post("/api/telegram/test", headers=HEADERS)
        assert response.status_code == 200
        assert response.json() == {
            "ok": False,
            "recipients": [
                {"chat_id": "101", "ok": True},
                {"chat_id": "-100202", "ok": False, "error": "telegram_chat_rejected"},
                {"chat_id": "303", "ok": True},
            ],
        }
        assert calls == list(CHATS)
        assert (await client.post("/api/telegram/test", headers=HEADERS)).status_code == 429
        assert calls == list(CHATS)
        assert TOKEN not in response.text + caplog.text
        assert (
            app.state.service.db.one("SELECT code FROM events ORDER BY id DESC LIMIT 1")["code"]
            == "telegram_test_partial"
        )


async def test_direct_rate_limit_is_not_followed_by_additional_sends(tmp_path):
    calls = []

    async def send(request):
        chat = parse_qs((await request.aread()).decode())["chat_id"][0]
        calls.append(chat)
        return httpx.Response(
            429, json={"ok": False, "error_code": 429, "parameters": {"retry_after": 15}}
        )

    async with web(tmp_path, httpx.MockTransport(send)) as (_, client, _):
        await configure(client)
        response = await client.post("/api/telegram/test", headers=HEADERS)
        assert response.status_code == 200
        assert calls == ["101"]
        assert response.json() == {
            "ok": False,
            "recipients": [
                {"chat_id": chat, "ok": False, "error": "telegram_rate_limit"} for chat in CHATS
            ],
        }


async def test_direct_video_real_silent_fixture_one_upload_per_unique_chat(tmp_path):
    calls = []
    videos = []

    async def send(request):
        assert request.url.path == f"/bot{TOKEN}/sendVideo"
        header = f"Content-Type: {request.headers['Content-Type']}\r\n\r\n".encode()
        message = BytesParser(policy=default).parsebytes(header + await request.aread())
        parts = {
            part.get_param("name", header="content-disposition"): part for part in message.iter_parts()
        }
        calls.append(parts["chat_id"].get_payload(decode=True).decode())
        videos.append(parts["video"].get_payload(decode=True))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    async with web(tmp_path, httpx.MockTransport(send)) as (app, client, _):
        if not app.state.service.media.available():
            pytest.skip("FFmpeg not available")
        await configure(client)
        response = await client.post("/api/telegram/test-video", headers=HEADERS)
        assert response.status_code == 200, response.text
        assert response.json() == {
            "ok": True,
            "recipients": [{"chat_id": chat, "ok": True} for chat in CHATS],
        }
        assert calls == list(CHATS)
        assert len(videos) == 3 and videos[0] == videos[1] == videos[2]
        assert b"ftyp" in videos[0][:32]
        video = tmp_path / "synthetic.mp4"
        video.write_bytes(videos[0])
        import json
        import subprocess

        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type", "-of", "json", str(video)],
            capture_output=True,
            text=True,
            check=True,
        )
        assert [stream["codec_type"] for stream in json.loads(probe.stdout)["streams"]] == ["video"]


async def test_token_mismatch_blocks_test_message_video_and_identity(tmp_path):
    calls = []

    def never_send(request):
        calls.append(request)
        pytest.fail("A mismatched token must never reach the provider")

    async with web(tmp_path, httpx.MockTransport(never_send)) as (app, client, vault):
        await configure(client)
        vault.write("telegram", OTHER_TOKEN)
        shown = (await client.get("/api/telegram", headers=HEADERS)).json()
        assert shown["has_token"] is False
        for path in ("test", "test-video", "me"):
            response = await client.post(f"/api/telegram/{path}", headers=HEADERS)
            assert response.status_code == 400
            assert response.json()["detail"] == "telegram_not_configured"
        assert calls == []
        assert (
            app.state.service.db.get("telegram_route_token")
            == hashlib.sha256(TOKEN.encode()).hexdigest()
        )


async def test_history_resolves_only_selected_recipient_and_holds_removed_route(tmp_path):
    import time

    def no_provider(_):
        pytest.fail("History review must not send anything")

    async with web(tmp_path, httpx.MockTransport(no_provider)) as (app, client, _):
        await configure(client)
        db = app.state.service.db
        route = db.get("telegram_route")
        digest = db.get("telegram_route_token")
        now = int(time.time())
        job_id = db.manual_job(1, now - 60, now - 30, 2, now)["id"]
        job = db.next_job(now, route["chat_id"], True)
        assert db.ensure_job_recipients(job, route, digest)
        db.prepared(job_id, [20])
        recipients = db.job_recipients(job_id)
        assert [r["chat_id"] for r in recipients] == list(CHATS)
        db.recipient_result(job_id, recipients[0]["id"], 1, "uncertain", error="delivery_uncertain")
        db.recipient_result(job_id, recipients[1]["id"], 1, "uncertain", error="delivery_uncertain")
        review = f"/api/history/{job_id}/resolve"
        assert (
            await client.post(review, headers=HEADERS, json={"action": "received"})
        ).status_code == 409
        assert (
            await client.post(
                review, headers=HEADERS, json={"action": "received", "recipient_id": 999999}
            )
        ).status_code == 409
        accepted = await client.post(
            review, headers=HEADERS, json={"action": "received", "recipient_id": recipients[0]["id"]}
        )
        assert accepted.status_code == 200
        history = (await client.get("/api/history", headers=HEADERS)).json()[0]
        assert [r["state"] for r in history["recipients"]] == ["sent", "uncertain", "pending"]
        assert history["delivered_recipients"] == 1
        assert digest not in str(history) and TOKEN not in str(history)
        # Revoke the third recipient while ambiguity remains for the second.
        await configure(client, chat_id="101;-100202")
        accepted = await client.post(
            review, headers=HEADERS, json={"action": "received", "recipient_id": recipients[1]["id"]}
        )
        assert accepted.status_code == 200
        history = (await client.get("/api/history?state=held", headers=HEADERS)).json()
        assert len(history) == 1
        assert history[0]["id"] == job_id
        assert [r["state"] for r in history[0]["recipients"]] == ["sent", "sent", "held"]
        assert history[0]["delivered_recipients"] == 2
        # The removed recipient remains part of the original immutable set.
        assert history[0]["recipients"][2]["chat_id"] == CHATS[2]


async def test_camera_multi_override_snapshots_independently_of_inherited_route(tmp_path):
    import time

    def no_provider(_):
        pytest.fail("Route setup must not call Telegram")

    async with web(tmp_path, httpx.MockTransport(no_provider)) as (app, client, _):
        await configure(client, chat_id="303")
        db = app.state.service.db
        assert not db.get("telegram_multi_route_used", False)
        result = await client.put(
            "/api/cameras/1", headers=HEADERS, json={"chat_id": "101;-100202", "enabled": True}
        )
        assert result.status_code == 200
        assert db.get("telegram_multi_route_used") is True
        result = await client.put("/api/cameras/2", headers=HEADERS, json={"enabled": True})
        assert result.status_code == 200
        route = db.get("telegram_route")
        digest = db.get("telegram_route_token")
        now = int(time.time())
        for camera_id, expected in ((1, ("101", "-100202")), (2, ("303",))):
            job_id = db.manual_job(camera_id, now - 60, now - 30, 2, now)["id"]
            job = db.one(
                """SELECT j.*,c.chat_id AS override_chat,c.topic_id AS override_topic
                   FROM jobs j JOIN cameras c ON c.id=j.camera_id WHERE j.id=?""",
                (job_id,),
            )
            assert db.ensure_job_recipients(job, route, digest)
            assert tuple(r["chat_id"] for r in db.job_recipients(job_id)) == expected


async def test_history_retry_after_revocation_remains_held_and_discardable(tmp_path):
    import time

    def no_provider(_):
        pytest.fail("A revoked recording destination must never reach Telegram")

    async with web(tmp_path, httpx.MockTransport(no_provider)) as (app, client, _):
        await configure(client, chat_id="101")
        db = app.state.service.db
        route, digest = db.get("telegram_route"), db.get("telegram_route_token")
        now = int(time.time())
        job_id = db.manual_job(1, now - 60, now - 30, 2, now)["id"]
        job = db.next_job(now, route["chat_id"], True)
        assert db.ensure_job_recipients(job, route, digest)
        db.update_job(job_id, "failed", attempts=1, error="relay_failed")
        await configure(client, chat_id="404")
        assert db.job_recipients(job_id)[0]["held"] == 1
        retry = await client.post(f"/api/history/{job_id}/retry", headers=HEADERS)
        assert retry.status_code == 200
        held = (await client.get("/api/history?state=held", headers=HEADERS)).json()
        assert len(held) == 1 and held[0]["id"] == job_id
        assert held[0]["recipients"][0]["chat_id"] == "101"
        assert held[0]["recipients"][0]["state"] == "held"
        assert db.next_job(now, "404", True) is None
        discard = await client.post(f"/api/history/{job_id}/discard", headers=HEADERS)
        assert discard.status_code == 200
        discarded = (await client.get("/api/history?state=discarded", headers=HEADERS)).json()
        assert len(discarded) == 1 and discarded[0]["id"] == job_id
        assert discarded[0]["delivered_recipients"] == discarded[0]["delivered_delivery_parts"] == 0
        assert db.one("SELECT 1 FROM delivered WHERE camera_id=1 AND start=?", (now - 60,))
