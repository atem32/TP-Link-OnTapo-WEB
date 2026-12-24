from datetime import UTC, datetime, timedelta, timezone

import pytest
from ontapo import Camera, Clip

from tapo_bridge.config import CameraConfig, Settings
from tapo_bridge.service import Service


class SimulatedIndex:
    usable = True
    generation = 0

    def __init__(self):
        self.days = {}
        self.queries = []
        self.zone = timezone(timedelta(hours=8))

    async def camera_time(self, camera):
        return datetime.now(self.zone)

    async def device(self, camera, operation):
        return await operation(self)

    async def get_last_alarm(self):
        return {"system": {}}

    async def search(self, camera, day):
        self.queries.append(day)
        return self.days.get(day, [])


def configure(db, activation, **kwargs):
    db.discover([Camera("device", "Driveway", "C520WS", "fixture.tplinkcloud.com")])
    assert db.configure_camera(1, CameraConfig(enabled=True, **kwargs), activation)
    return db.camera(1)


async def test_today_growing_index_entry_stable_then_enqueued(storage):
    db, vault = storage
    # In UTC+8 it is the next day. A UTC-day scan would miss this recording.
    now = [int(datetime(2026, 12, 24, 16, 5, tzinfo=UTC).timestamp())]
    today, yesterday = "2026-12-25", "2026-12-24"
    camera = configure(db, now[0] - 500)
    cloud = SimulatedIndex()
    svc = Service(db, vault, cloud, None, None, lambda: now[0])
    old = Clip.from_unix(now[0] - 1000, now[0] - 900, 2)
    start = now[0] - 240
    cloud.days[today] = [old, Clip.from_unix(start, now[0] - 100, 2)]
    settings = Settings()
    await svc.poll_camera(camera, settings)
    assert db.all("SELECT * FROM jobs") == []
    assert cloud.queries == [today, yesterday]

    now[0] += 30
    clip = Clip.from_unix(start, now[0] - 10, 2)
    cloud.days[today] = [old, clip]
    await svc.poll_camera(camera, settings)
    now[0] += 30
    await svc.poll_camera(camera, settings)
    assert db.all("SELECT * FROM jobs") == []

    now[0] += 90
    await svc.poll_camera(camera, settings)
    assert db.all("SELECT start,end FROM jobs") == [{"start": start, "end": int(clip.end.timestamp())}]
    await svc.poll_camera(camera, settings)
    assert len(db.all("SELECT id FROM jobs")) == 1


async def test_archive_consent_and_outage_cursor(storage):
    db, vault = storage
    timestamp = int(datetime(2026, 12, 26, 10, tzinfo=UTC).timestamp())
    now = [timestamp]
    camera = configure(db, timestamp - 3 * 86400, timezone="UTC")
    cloud = SimulatedIndex()
    svc = Service(db, vault, cloud, None, None, lambda: now[0])
    archive = Clip.from_unix(timestamp - 2 * 86400 - 600, timestamp - 2 * 86400 - 500, 2)
    previous = Clip.from_unix(timestamp - 14 * 86400, timestamp - 14 * 86400 + 100, 2)
    cloud.days = {"2026-12-24": [archive], "2026-12-12": [previous]}
    settings = Settings()
    await svc.poll_camera(camera, settings)
    assert db.camera(1)["cursor_day"] == "2026-12-24"
    await svc.poll_camera(db.camera(1), settings)
    assert db.camera(1)["cursor_day"] == "2026-12-24"
    assert db.set_backfill(1, "2026-12-12", "2026-12-12")
    assert not db.set_backfill(1, "2026-12-13", "2026-12-13")
    await svc.poll_camera(db.camera(1), settings)
    now[0] += 31
    await svc.poll_camera(db.camera(1), settings)
    assert db.camera(1)["cursor_day"] == "2026-12-25"
    assert not db.one("SELECT 1 FROM backfill")
    assert [row["start"] for row in db.all("SELECT start FROM jobs ORDER BY start")] == [
        int(previous.start.timestamp()),
        int(archive.start.timestamp()),
    ]


def test_disappearing_entry_and_camera_revision(storage):
    db, _ = storage
    configure(db, 100)
    settings = Settings()
    revision = db.camera(1)["revision"]
    clip = Clip.from_unix(200, 300, 2)
    assert not db.scan(1, "2019-01-01", [clip], 100, 400, settings, revision=revision)
    assert db.scan(1, "2019-01-01", [], 100, 430, settings, revision=revision)
    assert not db.scan(1, "2019-01-01", [clip], 100, 460, settings, revision=revision)
    db.configure_camera(1, CameraConfig(enabled=False), 500)
    assert not db.scan(1, "2019-01-01", [clip], 100, 500, settings, revision=revision)
    assert not db.all("SELECT * FROM jobs")


@pytest.mark.parametrize("confirm", [True, False])
def test_recovery_after_upload_intent_and_persistent_dedup(storage, confirm):
    db, _ = storage
    configure(db, 100)
    clip = Clip.from_unix(200, 300, 2)
    revision = db.camera(1)["revision"]
    settings = Settings()
    for now in (400, 431):
        db.scan(1, "2019-01-01", [clip], 100, now, settings, revision=revision)
    job = db.one("SELECT id FROM jobs")["id"]
    db.prepared(job, [30, 40])
    db.intent(job, 1, "-100123", 12)
    db.recover()
    assert db.one("SELECT state FROM jobs WHERE id=?", (job,))["state"] == "uncertain"
    assert db.next_job(999, "-100987", True) is None
    assert db.recover_uncertain(job, received=confirm)
    if not confirm:
        assert db.parts(job)[0]["state"] == "pending"
        db.intent(job, 1, "-100123", 12)
        assert not db.confirm_part(job, 1, 123)
    assert db.parts(job)[0]["state"] == "sent"
    assert db.next_job(999, "-100987", True)["chat_id"] == "-100123"
    db.intent(job, 2, "-100123", 12)
    assert db.confirm_part(job, 2, 124)
    db.prune(10**12)
    assert not db.one("SELECT 1 FROM jobs")
    assert db.scan(1, "2019-01-01", [clip], 100, 999, settings, revision=revision)
    assert not db.one("SELECT 1 FROM jobs")


async def test_offline_camera_does_not_block_another_camera(storage):
    import asyncio

    db, vault = storage
    timestamp = int(datetime(2026, 12, 24, 12, tzinfo=UTC).timestamp())
    first = Camera("first", "First", "C520", "fixture.tplinkcloud.com")
    second = Camera("second", "Second", "C520", "fixture.tplinkcloud.com")
    db.discover([first, second])
    for key in [1, 2]:
        db.configure_camera(key, CameraConfig(enabled=True, timezone="UTC"), timestamp - 2)
    release_first = asyncio.Event()
    started_second = asyncio.Event()

    class CloudFixture(SimulatedIndex):
        async def expire_mfa(self):
            pass

        async def search(self, camera, day):
            if camera["device_id"] == "first":
                await release_first.wait()
            else:
                started_second.set()
            return []

    service = Service(db, vault, CloudFixture(), None, None, lambda: timestamp)
    service.discover_after = timestamp + 60
    task = asyncio.create_task(service.poll_once())
    try:
        await asyncio.wait_for(started_second.wait(), timeout=2)
    finally:
        release_first.set()
        await task
    assert [row["status"] for row in db.all("SELECT status FROM cameras")] == ["online", "online"]
