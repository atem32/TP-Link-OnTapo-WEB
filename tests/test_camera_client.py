import asyncio
import time
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from ontapo import Camera, Clip, CloudError, DeviceError, Orientation, Preset, SDCard, UnsupportedMethod

from tapo_bridge.app import create_app
from tapo_bridge.cameras import Cameras
from tapo_bridge.cloud import Cloud
from tapo_bridge.config import private_dir
from tapo_bridge.errors import BridgeError
from tapo_bridge.security import SecretFiles, store_admin
from tapo_bridge.service import Service

HOST = "fixture.tplinkcloud.com"
PASSWORD = "fixture camera administrator password"
HEADERS = {"X-Tapo-Request": "1"}


class SimDevice:
    def __init__(self, state, serial):
        self.state = state
        self.serial = serial

    def __getattr__(self, method):
        async def call(*args, **kwargs):
            self.state["calls"].append((self.serial, method, args))
            variant = self.state.get(self.serial, "owner")
            if method == "device_info":
                if self.state.get("offline"):
                    raise DeviceError("getDeviceInfo", -1)
                return {
                    "device_info": {
                        "basic_info": {
                            "device_model": "Fixture",
                            "hw_version": "2.0",
                            "sw_version": self.state.get("firmware", "1.0 Build 240123"),
                            "dev_id": "never-returned",
                        }
                    }
                }
            if method == "summary":
                return SimpleNamespace(
                    model="Fixture",
                    firmware="1.0 Build 240123",
                    has_ptz=variant == "owner",
                    has_sd_card=True,
                )
            if method == "capabilities":
                return {"sdCard", "ptz"} if variant == "owner" else {"sdCard"}
            if method == "orientation":
                return Orientation(flip_type="center")
            if method == "camera_now":
                return datetime.now(timezone(timedelta(hours=3)))
            if method == "sd_card_status":
                return SDCard(
                    self.state.get("sd", "normal"),
                    total_bytes=1000,
                    free_bytes=300,
                    write_protected=self.state.get("sd") == "fault",
                    loop_recording=True,
                )
            if method == "presets":
                return [Preset("one", "Door")]
            if method == "get_person_detection":
                raise UnsupportedMethod("getPersonDetectionConfig")
            if method == "get_notifications":
                raise CloudError(403, "fixture detail never returned")
            if method == "get_stream_capability" and variant == "shared":
                raise CloudError(400, "MODEL_SCHEMA_CHECK_FAILED")
            if method == "get_whitelamp_status":
                raise CloudError(503, "fixture timeout")
            if method == "get_firmware_status":
                return {"cloud_config": {"upgrade_status": {"state": "normal"}}}
            if method == "get_last_alarm":
                if variant == "shared":
                    raise CloudError(403, "fixture detail never returned")
                now = self.state.setdefault("recorded", int(time.time()) - 420)
                return {
                    "system": {
                        "last_alarm_info": {
                            "last_alarm_type": "motion",
                            "last_alarm_time": str(now + 22),
                        }
                    }
                }
            if method == "recording_dates":
                return [datetime.now(UTC).strftime("%Y%m%d")]
            if method == "search_day":
                now = self.state.setdefault("recorded", int(time.time()) - 420)
                return [Clip.from_unix(now, now + 8, 1), Clip.from_unix(now + 20, now + 28, 2)]
            if method == "get_motion_detection":
                return {"enabled": "on", "api_token": "must-not-appear"}
            if method in {"pan", "tilt", "move_motor", "move_to_preset"} and variant == "shared":
                raise CloudError(403)
            return {"example": "ok"}

        return call


def cloud_factory(state):
    class Session:
        @classmethod
        def from_dict(cls, data):
            return cls()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        def device(self, serial, **kwargs):
            return SimDevice(state, serial)

    return lambda vault, db: Cloud(vault, db, client=Session)


def seed(db):
    db.discover([Camera("owner", "Gate", "Fixture", HOST), Camera("shared", "Garden", "Other", HOST)])


async def test_profile_control_permissions_and_cache(tmp_path):
    vault = SecretFiles(private_dir(tmp_path / "secrets"))
    vault.write("tapo", {"token": "fixture"})
    store_admin(vault, PASSWORD)
    state = {"calls": [], "shared": "shared"}
    app = create_app(tmp_path, cloud_factory=cloud_factory(state), start_workers=False)
    async with app.router.lifespan_context(app):
        seed(app.state.service.db)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            (
                await client.post("/api/login", json={"password": PASSWORD}, headers=HEADERS)
            ).raise_for_status()
            profile = (await client.get("/api/cameras/1/profile", headers=HEADERS)).json()
            assert profile["hardware"] == "2.0" and profile["build"] == "240123"
            assert profile["info_at"] and profile["ontapo"] == "0.1.0"
            assert profile["features"]["person"]["state"] == "unsupported"
            assert profile["features"]["push"]["state"] == "restricted"
            assert profile["features"]["lamp"]["state"] == "unavailable"
            assert profile["features"]["sd"]["value"]["percent_used"] == 70
            assert (
                profile["features"]["last_alarm"]["value"]["system"]["last_alarm_info"][
                    "last_alarm_type"
                ]
                == "motion"
            )
            assert profile["controls"]["ptz"]["reported"]
            assert profile["controls"]["reboot"]["state"] == "unverified"
            assert "must-not-appear" not in str(profile) and "never-returned" not in str(profile)
            assert not any(
                method in {"pan", "reboot", "move_to_preset"} for _, method, _ in state["calls"]
            )
            calls = len(state["calls"])
            await client.get("/api/cameras/1/profile", headers=HEADERS)
            assert len(state["calls"]) == calls
            (
                await client.post("/api/cameras/1/ptz", json={"x": -45}, headers=HEADERS)
            ).raise_for_status()
            assert ("owner", "pan", (-45,)) in state["calls"]
            app.state.cameras.command_after.clear()
            (
                await client.post("/api/cameras/1/preset", json={"preset": "one"}, headers=HEADERS)
            ).raise_for_status()
            assert ("owner", "move_to_preset", ("one",)) in state["calls"]
            shared = (await client.get("/api/cameras/2/profile", headers=HEADERS)).json()
            assert shared["controls"]["ptz"]["state"] == "unsupported"
            assert shared["features"]["stream"]["state"] == "restricted"
            response = await client.post("/api/cameras/2/ptz", json={"y": 45}, headers=HEADERS)
            assert response.json()["detail"] == "camera_unsupported"
            assert not any(
                serial == "shared" and method == "tilt" for serial, method, _ in state["calls"]
            )
            state["firmware"] = "2.0 Build 260603"
            await app.state.cameras.monitor(app.state.service.db.camera(1))
            assert app.state.cameras.cached(1)["surveyed"] == 0
            changed = (await client.get("/api/cameras/1/profile", headers=HEADERS)).json()
            assert changed["build"] == "260603" and changed["controls"]["ptz"]["state"] == "unverified"


async def test_archive_independent_of_history_and_manual_delivery(tmp_path):
    vault = SecretFiles(private_dir(tmp_path / "secrets"))
    vault.write("tapo", {"token": "fixture"})
    store_admin(vault, PASSWORD)
    app = create_app(
        tmp_path, cloud_factory=cloud_factory({"calls": [], "shared": "shared"}), start_workers=False
    )
    async with app.router.lifespan_context(app):
        db = app.state.service.db
        seed(db)
        day = datetime.now(UTC).date().isoformat()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            (
                await client.post("/api/login", json={"password": PASSWORD}, headers=HEADERS)
            ).raise_for_status()
            assert (
                await client.get(f"/api/archive/2/dates?first={day}&last={day}", headers=HEADERS)
            ).json() == [day]
            assert not db.all("SELECT * FROM jobs")
            listing = (
                await client.get(f"/api/archive/2/clips?day={day}&kind=events", headers=HEADERS)
            ).json()
            assert listing["offset"] == 10_800
            assert listing["next_midnight"] - listing["midnight"] == 86400
            (clip,) = listing["clips"]
            assert clip["video_type"] == 2 and clip["settled"] and clip["event_type"] == "unknown"
            body = {key: clip[key] for key in ["start", "end"]} | {"day": day}
            first = (await client.post("/api/archive/2/send", json=body, headers=HEADERS)).json()
            assert (await client.post("/api/archive/2/send", json=body, headers=HEADERS)).json() == first
            assert db.next_job(int(time.time()), "-1001234", True)["id"] == first["id"]
            db.prepared(first["id"], [24])
            db.intent(first["id"], 1, "-1001234", None)
            db.confirm_part(first["id"], 1, 1)
            assert (
                await client.post("/api/archive/2/send", json=body, headers=HEADERS)
            ).status_code == 409


async def test_monitor_transitions_and_account_invalidation(storage):
    db, vault = storage
    vault.write("tapo", {"token": "fixture"})
    state = {"calls": []}
    cloud = cloud_factory(state)(vault, db)
    seed(db)
    service = Service(db, vault, cloud, None, None)
    cameras = Cameras(service)
    db.put("monitor:1", {"connection": True, "storage": True})
    for offline, storage_state in [
        (False, "normal"),
        (True, "fault"),
        (True, "fault"),
        (False, "normal"),
    ]:
        state.update(offline=offline, sd=storage_state)
        cameras.monitor_after.clear()
        await cameras.monitor(db.camera(1))
    assert [row["code"] for row in db.all("SELECT code FROM camera_alerts ORDER BY id")] == [
        "camera_sd_alert",
        "camera_offline_alert",
        "camera_online_alert",
    ]
    await cameras.profile(1)
    await cloud.sign_out()
    assert not db.all("SELECT * FROM camera_features") and not db.all("SELECT * FROM camera_monitor")


async def test_relay_playback_lock_applies_across_operations(monkeypatch, storage, tmp_path):
    db, vault = storage
    vault.write("tapo", {"token": "fixture"})
    cloud = Cloud(vault, db)
    arrived, release = asyncio.Event(), asyncio.Event()

    async def transfer(*args):
        arrived.set()
        await release.wait()

    monkeypatch.setattr(cloud, "media_child", transfer)
    job = {"device_id": "same-camera", "host": HOST, "start": 10, "end": 18, "video_type": 2}
    first = asyncio.create_task(cloud.download(job, tmp_path / "archive.ts", 100))
    await arrived.wait()
    with pytest.raises(BridgeError, match="relay_busy"):
        await cloud.download(job, tmp_path / "delivery.ts", 100)
    release.set()
    await first
    await cloud.download(job, tmp_path / "delivery.ts", 100)


async def test_alerts_use_camera_route_and_persist_acknowledgment(storage):
    db, vault = storage
    seed(db)
    with db.transaction():
        db.conn.execute("UPDATE cameras SET chat_id='-10055',topic_id=13 WHERE id=1")
        db.conn.execute(
            "INSERT INTO camera_alerts(camera_id,code,at) VALUES (1,'camera_sd_alert',unixepoch())"
        )
    vault.write("telegram", "fixture-token")

    class Bot:
        async def test(self, token, chat, topic, text, *, base):
            assert (chat, topic) == ("-10055", 13)
            assert "microSD" in text
            return 15

    service = Service(db, vault, None, Bot(), None)
    assert await service.work_once()
    assert db.one("SELECT state FROM camera_alerts")["state"] == "sent"
    service.cloud = type("CloudFixture", (), {"usable": False})()
    assert not await service.work_once()
