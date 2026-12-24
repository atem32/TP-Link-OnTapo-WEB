import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from ontapo import Camera, Unauthorized
from test_index import SimulatedIndex, configure
from test_pipeline import queue
from test_viewing import make_viewing

from tapo_bridge.cameras import Cameras
from tapo_bridge.cloud import Cloud
from tapo_bridge.config import MIB, Settings, private_dir
from tapo_bridge.errors import BridgeError
from tapo_bridge.media import Media
from tapo_bridge.service import Service
from tapo_bridge.telegram import MAX_REPLY, Telegram
from tapo_bridge.viewing import LIVE_VIEWER_MAX


async def test_logout_between_first_request_and_refresh_never_retries_old_operation(
    storage, monkeypatch
):
    db, vault = storage
    vault.write("tapo", {"token": "offline", "refreshToken": "offline"})
    cloud = Cloud(vault, db)
    calls = []

    async def operation(snapshot):
        calls.append(snapshot)
        raise Unauthorized("offline")

    async def logout_during_refresh(*args):
        await cloud.sign_out()

    monkeypatch.setattr(cloud, "refresh", logout_during_refresh)
    with pytest.raises(BridgeError, match="account_changed"):
        await cloud.call(operation)
    assert len(calls) == 1 and not cloud.usable


async def test_malformed_provider_data_preserves_inventory_and_returns_diagnostic(storage, monkeypatch):
    db, vault = storage
    db.discover([Camera("one", "Gate", "Fixture", "fixture.tplinkcloud.com")])
    vault.write("tapo", {"token": "offline"})
    cloud = Cloud(vault, db)

    async def operation(snapshot):
        raise KeyError("invalid provider field")

    with pytest.raises(BridgeError, match="camera_response_invalid"):
        await cloud.call(operation)

    async def response(*args, **kwargs):
        return [SimpleNamespace(device_id="bad", name=None)]

    monkeypatch.setattr(cloud, "call", response)
    with pytest.raises(BridgeError, match="camera_response_invalid"):
        await cloud.discover()
    assert db.camera(1)["present"] == 1
    assert db.one("SELECT count(*) AS total FROM cameras")["total"] == 1

    async def invalid_time(*args, **kwargs):
        return datetime(2026, 12, 24)

    monkeypatch.setattr(cloud, "call", invalid_time)
    with pytest.raises(BridgeError, match="camera_response_invalid"):
        await cloud.camera_time(db.camera(1))


async def test_account_changed_in_alarm_check_stops_old_camera_poll(storage):
    db, vault = storage
    now = int(datetime(2026, 12, 24, 12, tzinfo=UTC).timestamp())
    camera = configure(db, now - 60, timezone="UTC")

    class Relogin(SimulatedIndex):
        async def get_last_alarm(self):
            self.generation += 1
            return {"system": {}}

    cloud = Relogin()
    service = Service(db, vault, cloud, None, None, lambda: now)
    with pytest.raises(BridgeError, match="account_changed"):
        await service.poll_camera(camera, Settings())
    assert cloud.queries == []
    assert db.one("SELECT id FROM jobs") is None


async def test_zone_cache_does_not_cross_cloud_login_generation(storage):
    db, vault = storage
    camera = configure(db, 100)
    cloud = SimulatedIndex()
    service = Service(db, vault, cloud, None, None)
    first = await service.camera_zone(camera, 200)
    cloud.zone = UTC
    cloud.generation += 1
    assert first != UTC
    assert await service.camera_zone(camera, 201) == UTC


def test_manual_send_reselects_changed_extent_only_before_preparation(storage):
    db, _ = storage
    job = queue(db)
    db.update_job(job["id"], "failed", attempts=4, error="relay_failed", next_at=999)
    end = job["end"] + 50
    result = db.manual_job(job["camera_id"], job["start"], end, 2, 10000)
    assert result == {"id": job["id"], "state": "pending"}
    updated = db.one("SELECT * FROM jobs")
    assert (updated["end"], updated["attempts"], updated["next_at"], updated["error"]) == (
        end,
        0,
        0,
        None,
    )
    with pytest.raises(BridgeError, match="archive_clip_changed"):
        db.manual_job(job["camera_id"], job["start"], end - 1, 2, 10001)
    db.update_job(job["id"], "preparing")
    with pytest.raises(BridgeError, match="archive_clip_changed"):
        db.manual_job(job["camera_id"], job["start"], end + 1, 2, 10001)
    db.prepared(job["id"], [10, 11])
    db.intent(job["id"], 1, "123", None)
    db.confirm_part(job["id"], 1, 45)
    with pytest.raises(BridgeError, match="archive_clip_changed"):
        db.manual_job(job["camera_id"], job["start"], end + 2, 2, 10001)
    assert db.parts(job["id"])[0]["message_id"] == 45
    assert db.one("SELECT end FROM jobs")["end"] == end


async def test_monitor_reports_latest_failure_and_requires_consecutive_device_failures(
    storage, monkeypatch
):
    db, vault = storage
    camera = configure(db, 100)
    cloud = SimulatedIndex()
    service = Service(db, vault, cloud, None, None)
    cameras = Cameras(service)
    db.put("monitor:1", {"connection": True, "storage": False})
    cameras.store(
        1,
        surveyed=100,
        info_at=100,
        firmware="fixture",
        data={"device": {"state": "working", "at": 100}},
    )
    failure = {"state": "unavailable", "reason": "camera_unavailable"}

    async def read(*args):
        return failure.copy()

    monkeypatch.setattr(cameras, "read", read)
    await cameras.monitor(camera)
    cached = cameras.cached(1)
    assert cached["info_at"] == 100
    assert cameras.connection(camera, cached["data"]) == "offline"
    assert db.one("SELECT failures FROM camera_monitor")["failures"] == 1
    assert not db.one("SELECT id FROM camera_alerts")

    failure["reason"] = "cloud_network"
    cameras.monitor_after.clear()
    await cameras.monitor(camera)
    assert db.one("SELECT failures FROM camera_monitor")["failures"] == 0
    failure["reason"] = "camera_unavailable"
    cameras.monitor_after.clear()
    await cameras.monitor(camera)
    assert not db.one("SELECT id FROM camera_alerts")
    cameras.monitor_after.clear()
    await cameras.monitor(camera)
    assert db.one("SELECT code FROM camera_alerts")["code"] == "camera_offline_alert"


def test_live_spool_reservations_cannot_be_spent_by_other_media(tmp_path, monkeypatch):
    media = Media(private_dir(tmp_path / "spool"))
    settings = Settings(spool_mib=256, reserve_mib=64)
    live = private_dir(media.path / "view-one")
    free = [1000 * MIB]
    monkeypatch.setattr(
        "tapo_bridge.media.shutil.disk_usage", lambda path: SimpleNamespace(free=free[0])
    )
    before = media.budget(settings)
    limit = media.reserve_live(live, settings)
    assert limit == 12 * MIB
    after = before - limit * 12
    assert media.budget(settings) == after
    (live / "segment-000001.m4s").write_bytes(b"x" * MIB)
    free[0] -= MIB
    assert media.budget(settings) == after  # already used bytes are not double-counted
    with pytest.raises(BridgeError, match="disk_limit"):
        media.reserve_live(private_dir(media.path / "view-two"), Settings(spool_mib=128))
    media.live_reservations.pop(live)
    assert media.budget(settings) == before - MIB


async def test_snapshot_uses_bounded_spool_conversion_not_upstream_system_tmp(
    storage, tmp_path, footage
):
    viewing, camera, relay = make_viewing(storage, tmp_path, footage)
    try:
        item = viewing.asset(camera, "snapshot")
        await item.task
        assert item.status == "ready", item.error
        assert relay.preview_calls == [(4, "HD", False)]
        assert list(item.path.iterdir()) == [item.path / "snapshot.jpg"]
        assert (item.path / "snapshot.jpg").read_bytes()[:2] == b"\xff\xd8"
    finally:
        await viewing.close()


async def test_live_viewer_leases_are_bounded(storage, tmp_path, footage, monkeypatch):
    viewing, camera, _ = make_viewing(storage, tmp_path, footage)

    async def hold(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(viewing, "run_live", hold)
    try:
        for _ in range(LIVE_VIEWER_MAX):
            item, _ = viewing.start_live(camera, "VGA")
        assert len(item.viewers) == LIVE_VIEWER_MAX
        with pytest.raises(BridgeError, match="viewing_busy"):
            viewing.start_live(camera, "VGA")
        item.viewers[next(iter(item.viewers))] = 0
        assert viewing.start_live(camera, "VGA")[0] is item
        assert len(item.viewers) == LIVE_VIEWER_MAX
    finally:
        await viewing.close()


async def test_telegram_stops_reading_oversized_stream_and_keeps_delivery_uncertain():
    class LargeReply(httpx.AsyncByteStream):
        def __init__(self):
            self.count = 0
            self.closed = False

        async def __aiter__(self):
            for _ in range(1000):
                self.count += 1
                yield b"x" * 65536

        async def aclose(self):
            self.closed = True

    body = LargeReply()

    async def respond(request):
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, stream=body)

    telegram = Telegram(httpx.MockTransport(respond))
    try:
        with pytest.raises(BridgeError, match="delivery_uncertain") as exc:
            await telegram.test("offline", "123", None, "test")
        assert exc.value.uncertain
        assert body.count <= MAX_REPLY // 65536 + 1 and body.closed
    finally:
        await telegram.close()


async def test_confirmed_part_frees_disk_and_sweep_recovers_interrupted_cleanup(storage, tmp_path):
    db, vault = storage
    job = queue(db)
    vault.write("telegram", "offline")
    media = Media(private_dir(tmp_path / "spool"))
    directory = private_dir(media.ready(job["id"]))
    for number in (1, 2, 3):
        (directory / f"part-{number:03d}.mp4").write_bytes(b"part")
    db.prepared(job["id"], [4, 4, 4])
    db.intent(job["id"], 1, "-100456789", 56)
    db.confirm_part(job["id"], 1, 41)

    class Bot:
        async def upload(self, token, chat, topic, path, caption, *, base):
            assert path.name == "part-002.mp4"
            return 42

    cloud = SimulatedIndex()
    service = Service(db, vault, cloud, Bot(), media)
    service.sweep(startup=True)
    assert not (directory / "part-001.mp4").exists()
    assert await service.work_once()
    assert not (directory / "part-002.mp4").exists()
    assert (directory / "part-003.mp4").is_file()
    assert [row["message_id"] for row in db.parts(job["id"])] == [41, 42, None]


async def test_poll_waiting_for_throttle_does_not_use_next_account(storage, monkeypatch):
    from tapo_bridge.config import CameraConfig

    db, vault = storage
    db.discover([Camera(str(i), str(i), "Fixture", "fixture.tplinkcloud.com") for i in range(5)])
    for key in range(1, 6):
        db.configure_camera(key, CameraConfig(enabled=True, timezone="UTC"), 100)

    class CloudFixture(SimulatedIndex):
        async def expire_mfa(self):
            pass

    cloud = CloudFixture()
    service = Service(db, vault, cloud, None, None, lambda: 1000)
    service.discover_after = 2000
    calls = []
    four_started, release = asyncio.Event(), asyncio.Event()

    async def poll(camera, settings):
        calls.append(camera["id"])
        if len(calls) == 4:
            four_started.set()
        await release.wait()

    monkeypatch.setattr(service, "poll_camera", poll)
    running = asyncio.create_task(service.poll_once())
    try:
        await asyncio.wait_for(four_started.wait(), 2)
        cloud.generation += 1
    finally:
        release.set()
        await running
    assert calls == [1, 2, 3, 4]


async def test_profile_and_queued_capability_reads_do_not_cross_login(storage, monkeypatch):
    db, vault = storage
    camera = configure(db, 100)
    cloud = SimulatedIndex()
    service = Service(db, vault, cloud, None, None)
    cameras = Cameras(service)
    calls = []

    async def relogin(camera):
        cloud.generation += 1

    async def device(*args):
        calls.append(args)
        pytest.fail("stale camera request started under a different account")

    monkeypatch.setattr(service.alarms, "observe", relogin)
    monkeypatch.setattr(cloud, "device", device)
    with pytest.raises(BridgeError, match="account_changed"):
        await cameras.profile(1)
    for _ in range(4):
        await cameras.gate.acquire()
    read = asyncio.create_task(cameras.read(camera, "device", "device_info", cloud.generation))
    await asyncio.sleep(0)
    cloud.generation += 1
    for _ in range(4):
        cameras.gate.release()
    assert (await read)["reason"] == "account_changed"
    assert calls == []


async def test_archive_api_rejects_relogin_during_alarm_lookup(tmp_path, monkeypatch):
    from test_camera_client import HEADERS, PASSWORD, cloud_factory, seed

    from tapo_bridge.app import create_app
    from tapo_bridge.security import SecretFiles, store_admin

    vault = SecretFiles(private_dir(tmp_path / "secrets"))
    vault.write("tapo", {"token": "offline"})
    store_admin(vault, PASSWORD)
    app = create_app(tmp_path, cloud_factory=cloud_factory({"calls": []}), start_workers=False)
    async with app.router.lifespan_context(app):
        seed(app.state.service.db)

        async def relogin(camera):
            app.state.service.cloud.generation += 1

        async def day(*args):
            pytest.fail("must not query the previous account's camera")

        monkeypatch.setattr(app.state.service.alarms, "observe", relogin)
        monkeypatch.setattr(app.state.cameras, "day", day)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            (
                await client.post("/api/login", headers=HEADERS, json={"password": PASSWORD})
            ).raise_for_status()
            day_value = datetime.now(UTC).date().isoformat()
            response = await client.get(f"/api/archive/1/clips?day={day_value}", headers=HEADERS)
            assert response.status_code == 400 and response.json()["detail"] == "account_changed"
            response = await client.post(
                "/api/archive/1/send",
                headers=HEADERS,
                json={"day": day_value, "start": 100, "end": 200},
            )
            assert response.status_code == 400 and response.json()["detail"] == "account_changed"
            assert not app.state.service.db.one("SELECT id FROM jobs")
