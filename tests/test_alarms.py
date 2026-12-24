import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from ontapo import Camera, Clip
from test_index import SimulatedIndex, configure

from tapo_bridge.alarms import alarm_type, parse_alarm, video_caption
from tapo_bridge.config import Settings, private_dir
from tapo_bridge.db import DB
from tapo_bridge.errors import BridgeError
from tapo_bridge.media import Media
from tapo_bridge.service import Service

NOW = int(datetime(2026, 12, 24, 12, tzinfo=UTC).timestamp())


def payload(raw, at):
    return {"system": {"last_alarm_info": {"last_alarm_type": raw, "last_alarm_time": at}}}


@pytest.mark.parametrize(
    ("raw", "category"),
    [
        ("motion", "motion"),
        ("person", "unknown"),
        ("pet", "unknown"),
        ("vehicle", "unknown"),
        ("line_crossing", "unknown"),
        ("Motion", "unknown"),
        (None, "unknown"),
        ({"bad": "type"}, "unknown"),
    ],
)
def test_classification_is_based_on_verified_ontapo_values(raw, category):
    parsed = parse_alarm(payload(raw, str(NOW - 10)), NOW)
    assert parsed[0] == NOW - 10
    assert alarm_type(parsed[1]) == category


def test_empty_and_invalid_alarm_timestamps_do_not_create_events():
    assert parse_alarm({"system": {}}, NOW) is None
    for at in (0, "0", None, ""):
        assert parse_alarm(payload("motion", at), NOW) is None
    for reply in (
        [],
        {},
        {"system": {"last_alarm_info": []}},
        payload("motion", True),
        payload("motion", NOW * 1000),
        payload("motion", "2026-12-24T12:00:00"),
        payload("motion", NOW + 301),
    ):
        with pytest.raises(BridgeError, match="camera_response_invalid"):
            parse_alarm(reply, NOW)


def test_alarm_recording_match_requires_one_recording_and_one_alarm(storage):
    db, _ = storage
    configure(db, 100)
    db.discover(
        [
            Camera("device", "Driveway", "C520WS", "fixture.tplinkcloud.com"),
            Camera("second", "Garden", "Other", "fixture.tplinkcloud.com"),
        ]
    )
    for key, at, raw in [(1, 200, "motion"), (1, 300, "vehicle"), (2, 201, "motion")]:
        assert db.remember_alarm(key, at, raw)
        assert not db.remember_alarm(key, at, raw)
    continuous = Clip.from_unix(100, 200, 1)
    motion = Clip.from_unix(200, 250, 2)
    unknown = Clip.from_unix(280, 330, 2)
    annotated = db.correlate_alarms(
        1, [continuous, Clip.from_unix(200, 240, 2), motion, motion, unknown]
    )
    assert annotated.event(100, 200) is None
    assert annotated.event(200, 250) == "motion"
    assert annotated.event(280, 330) == "unknown"
    assert annotated.event(200, 240) is None
    assert db.alarms_in(2, 280, 330).event(280, 330) is None

    # A second matching recording can be found in a later or adjacent day listing.
    overlap = Clip.from_unix(175, 225, 1)
    assert db.correlate_alarms(1, [overlap]).event(175, 225) is None
    assert db.correlate_alarms(1, [motion]).event(200, 250) is None
    assert db.correlate_alarms(2, [overlap, motion]).event(200, 250) is None
    db.remember_alarm(1, 300, "motion")
    assert db.latest_alarm(1) == {"occurred_at": 300, "raw_type": ""}
    assert db.correlate_alarms(1, [unknown]).event(280, 330) is None
    db.remember_alarm(2, 202, "motion")
    assert db.correlate_alarms(2, [motion]).event(200, 250) is None


class AlarmCloud(SimulatedIndex):
    def __init__(self):
        super().__init__()
        self.reply = payload("motion", NOW - 391)
        self.calls = 0

    async def get_last_alarm(self):
        self.calls += 1
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.mark.parametrize("manual", [False, True])
async def test_poll_or_manual_delivery_uses_confirmed_alarm_and_keeps_multipart_flow(
    storage, tmp_path, manual
):
    db, vault = storage
    camera = configure(db, NOW - 500, timezone="Europe/Moscow", label="Дача")
    clip = Clip.from_unix(NOW - 400, NOW - 380, 2)
    cloud = AlarmCloud()
    cloud.days["2026-12-24"] = [clip]
    clock = [NOW]
    media = Media(private_dir(tmp_path / "spool"))
    uploads = []

    class Telegram:
        async def upload(self, token, chat, topic, path, caption, *, base):
            uploads.append((chat, topic, caption))
            return len(uploads)

    service = Service(db, vault, cloud, Telegram(), media, lambda: clock[0])
    start, end = int(clip.start.timestamp()), int(clip.end.timestamp())
    vault.write("telegram", "fixture")
    db.put("telegram_route", {"chat_id": "-1001234", "topic_id": 8, "caption_language": "ru"})
    if manual:
        await service.alarms.observe(camera)
        db.correlate_alarms(1, [clip])
        db.manual_job(1, start, end, 2, NOW)
    else:
        await service.poll_camera(camera, Settings())
        assert not db.one("SELECT id FROM jobs")
        clock[0] += 31
        await service.poll_camera(camera, Settings())
        assert cloud.calls == 2
    assert db.one("SELECT count(*) AS total FROM camera_alarms")["total"] == 1
    job = db.one("SELECT id FROM jobs")["id"]
    directory = private_dir(media.ready(job))
    for part in (1, 2):
        (directory / f"part-{part:03d}.mp4").write_bytes(b"fixture")
    db.prepared(job, [7, 7])
    assert await service.work_once()
    assert await service.work_once()
    assert not await service.work_once()
    assert uploads == [
        ("-1001234", 8, f"Дача — C520WS\n\nОбнаружено движение\n\n24.12.2026, 14:53:20 MSK · {i}/2")
        for i in (1, 2)
    ]
    assert db.one("SELECT state FROM jobs")["state"] == "sent"
    assert not directory.exists()


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (BridgeError("cloud_permission"), "restricted"),
        (BridgeError("camera_unsupported"), "unsupported"),
        (BridgeError("cloud_rate_limit", retry_after=500), "unavailable"),
        ({"unexpected": 1}, "unavailable"),
        (TypeError("getter contract changed"), "unavailable"),
        (None, "not_implemented"),
    ],
)
async def test_alarm_errors_do_not_block_recording_poll_and_reauth_rechecks(storage, error, status):
    db, vault = storage
    clock = [NOW]
    camera = configure(db, NOW - 500, timezone="UTC")
    cloud = AlarmCloud()
    cloud.reply = error
    if error is None:
        cloud.get_last_alarm = None
    clip = Clip.from_unix(NOW - 400, NOW - 380, 2)
    cloud.days["2026-12-24"] = [clip]
    service = Service(db, vault, cloud, None, None, lambda: clock[0])
    await service.poll_camera(camera, Settings())
    assert service.alarms.view(1)["state"] == status
    clock[0] += 31
    await service.poll_camera(camera, Settings())
    assert db.one("SELECT state FROM jobs")["state"] == "pending"
    assert db.camera(1)["status"] == "online"
    assert cloud.calls == (0 if error is None else 1)
    cloud.generation += 1
    cloud.reply = payload("motion", NOW - 390)
    if error is None:
        del cloud.get_last_alarm
    await service.poll_camera(camera, Settings())
    assert service.alarms.view(1)["latest"] == {"at": NOW - 390, "type": "motion"}


def test_neutral_caption_and_continuous_format():
    job = {"camera": "Driveway", "model": "C520WS", "start": NOW, "timezone": "", "video_type": 2}
    assert video_caption(job, None, "en", 1, 1) == (
        "Driveway — C520WS\n\nEvent detected\n\n24.12.2026, 12:00:00 UTC"
    )
    job["video_type"] = 1
    assert video_caption(job, None, "ru", 1, 1) == "Driveway · 2026-12-24 12:00:00 UTC"


def test_additive_migration_keeps_previous_delivery_and_persistent_dedup(tmp_path):
    path = tmp_path / "before-0.5.0.sqlite3"
    schema = Path(__file__).parents[1] / "tapo_bridge" / "migrations"
    with sqlite3.connect(path) as old:
        old.executescript((schema / "001_initial.sql").read_text())
        old.executescript((schema / "002_camera_client.sql").read_text())
        old.executescript(
            """PRAGMA user_version=1;
            INSERT INTO config VALUES ('schema:002_camera_client','true'),('telegram_route','{"chat_id":"-100123"}');
            INSERT INTO cameras(id,device_id,host,name,model) VALUES (1,'one','host','Gate','Model');
            INSERT INTO jobs(id,camera_id,start,end,video_type,updated,state) VALUES
                (1,1,100,150,2,200,'sent'),(2,1,250,300,2,350,'pending');
            INSERT INTO parts VALUES (1,1,40,12,'sent');
            INSERT INTO delivered VALUES (1,100);"""
        )
    db = DB(path)
    try:
        assert db.get("schema:003_camera_alarms") is True
        assert db.get("telegram_route") == {"chat_id": "-100123"}
        assert db.conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert db.remember_alarm(1, 110, "motion")
        assert db.remember_alarm(1, 280, "motion")
        assert db.manual_job(1, 100, 150, 2, NOW) is None
        assert db.parts(1)[0]["message_id"] == 12
        assert db.one("SELECT state FROM jobs WHERE id=2")["state"] == "pending"
        db.prune(150)
        assert db.latest_alarm(1) == {"occurred_at": 280, "raw_type": "motion"}
        assert db.one("SELECT count(*) AS total FROM camera_alarms") == {"total": 1}
    finally:
        db.close()
    db = DB(path)
    try:
        assert not db.remember_alarm(1, 280, "motion")
        assert db.one("SELECT count(*) AS total FROM camera_alarms") == {"total": 1}
    finally:
        db.close()
