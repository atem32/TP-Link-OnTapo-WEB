import asyncio
import hashlib
import sqlite3
from collections import Counter
from pathlib import Path

import pytest
from ontapo import Camera

from tapo_bridge.config import CameraConfig, private_dir
from tapo_bridge.db import DB, JOB_VIEW
from tapo_bridge.errors import BridgeError
from tapo_bridge.media import Media
from tapo_bridge.security import SecretFiles
from tapo_bridge.service import Service

NOW = 2_000_000_000
TOKEN = "fixture-bot-credentials"
THREE = "101;202;303"


class Cloud:
    usable = True
    generation = 0


class FixtureMedia(Media):
    def __init__(self, path):
        super().__init__(path)
        self.preparations = 0
        self.started = None
        self.release = None

    async def prepare(self, job, cloud, settings):
        self.preparations += 1
        if self.started:
            self.started.set()
            await self.release.wait()
        path = private_dir(self.ready(job["id"]))
        (path / "part-001.mp4").write_bytes(b"first")
        (path / "part-002.mp4").write_bytes(b"second")
        return [5, 6]


class FixtureBot:
    def __init__(self):
        self.calls = []
        self.alerts = []
        self.errors = {}
        self.alert_errors = {}

    async def upload(self, token, chat, topic, path, caption, *, base):
        call = (chat, topic, path.name)
        self.calls.append(call)
        error = self.errors.pop(call, None)
        if error:
            raise error
        return len(self.calls) + 100

    async def test(self, token, chat, topic, text, *, base):
        self.alerts.append((chat, topic, text))
        error = self.alert_errors.pop(chat, None)
        if error:
            raise error
        return len(self.alerts) + 200


def configure(db, vault, route=THREE, *, override=None, topic=None):
    db.discover([Camera("one", "Gate", "Fixture", "fixture.tplinkcloud.com")])
    db.configure_camera(
        1, CameraConfig(enabled=True, timezone="UTC", chat_id=override, topic_id=topic), NOW - 500
    )
    vault.write("telegram", TOKEN)
    db.put("telegram_route", {"chat_id": route, "topic_id": None})
    return db.manual_job(1, NOW - 100, NOW - 90, 2, NOW)["id"]


def history(db, job):
    return db.enrich_history(db.all(JOB_VIEW + " WHERE j.id=?", (job,)))[0]


def services(tmp_path):
    db = DB(tmp_path / "bridge.sqlite3")
    vault = SecretFiles(private_dir(tmp_path / "secrets"))
    media = FixtureMedia(private_dir(tmp_path / "spool"))
    bot = FixtureBot()
    clock = [NOW]
    return db, vault, media, bot, clock


def make_service(db, vault, bot, media, clock):
    return Service(db, vault, Cloud(), bot, media, lambda: clock[0])


async def drain(service, maximum=30):
    for _ in range(maximum):
        if not await service.work_once():
            return
    pytest.fail("work did not become idle")


async def test_three_destinations_two_parts_one_download_retry_only_failed_after_restart(tmp_path):
    db, vault, media, bot, clock = services(tmp_path)
    job = configure(db, vault)
    bot.errors[("202", None, "part-001.mp4")] = BridgeError("telegram_chat_rejected", permanent=True)
    try:
        service = make_service(db, vault, bot, media, clock)
        await drain(service)
        assert media.preparations == 1
        first = history(db, job)
        assert first["state"] == "failed"
        assert first["recipient_count"] == 3 and first["delivered_recipients"] == 2
        assert first["delivery_parts"] == 6 and first["delivered_delivery_parts"] == 4
        failed = next(r for r in first["recipients"] if r["chat_id"] == "202")
        assert failed["state"] == "failed" and failed["delivered_parts"] == 0
        assert (media.ready(job) / "part-001.mp4").is_file()
        assert (media.ready(job) / "part-002.mp4").is_file()
        assert not db.one("SELECT 1 FROM delivered")
        db.close()
        db = DB(tmp_path / "bridge.sqlite3")
        db.recover()
        service = make_service(db, vault, bot, media, clock)
        service.sweep(startup=True)
        assert not await service.work_once()
        assert service.retry_job(job, recipient_id=failed["id"])
        await drain(service)
        counts = Counter(bot.calls)
        assert counts[("202", None, "part-001.mp4")] == 2
        assert all(
            counts[(chat, None, f"part-{part:03d}.mp4")] == 1
            for chat in ("101", "303")
            for part in (1, 2)
        )
        assert counts[("202", None, "part-002.mp4")] == 1
        assert history(db, job)["delivered_recipients"] == 3
        assert history(db, job)["state"] == "sent"
        assert media.preparations == 1 and not media.ready(job).exists()
        assert db.one("SELECT 1 FROM delivered")
        assert db.manual_job(1, NOW - 100, NOW - 90, 2, NOW) is None
    finally:
        db.close()


async def test_transient_error_per_recipient_does_not_block_others(tmp_path):
    db, vault, media, bot, clock = services(tmp_path)
    try:
        job = configure(db, vault)
        bot.errors[("101", None, "part-001.mp4")] = BridgeError("telegram_network")
        service = make_service(db, vault, bot, media, clock)
        await drain(service)
        state = history(db, job)
        assert state["state"] == "retry" and state["delivered_recipients"] == 2
        delayed = next(r for r in state["recipients"] if r["chat_id"] == "101")
        assert delayed["next_at"] > clock[0]
        clock[0] = delayed["next_at"] + 1
        await drain(service)
        assert state["delivered_recipients"] == 2 and history(db, job)["state"] == "sent"
        assert [c[0] for c in bot.calls[-2:]] == ["101", "101"]
    finally:
        db.close()


async def test_crash_between_one_recipient_intent_and_confirmation_is_uncertain_only_for_it(tmp_path):
    db, vault, media, bot, clock = services(tmp_path)
    job = configure(db, vault)
    try:
        service = make_service(db, vault, bot, media, clock)
        assert await service.work_once()  # prepare all recipients
        first = db.next_recipient_part(job, NOW)
        db.recipient_result(job, first["recipient_id"], first["number"], "sending")
        db.close()
        db = DB(tmp_path / "bridge.sqlite3")
        db.recover()
        assert db.get("telegram_recipient_state_used") is True
        service = make_service(db, vault, bot, media, clock)
        await drain(service)
        status = history(db, job)
        assert status["state"] == "uncertain" and status["delivered_recipients"] == 2
        assert not any(c[0] == first["chat_id"] for c in bot.calls)
        assert db.recover_uncertain(job, received=True, recipient_id=first["recipient_id"])
        await drain(service)
        assert bot.calls[-1] == (first["chat_id"], None, "part-002.mp4")
        assert history(db, job)["state"] == "sent"
        assert media.preparations == 1
    finally:
        db.close()


async def test_revocation_and_new_route_during_preparation_hold_original_destinations(tmp_path):
    db, vault, media, bot, clock = services(tmp_path)
    try:
        job = configure(db, vault)
        service = make_service(db, vault, bot, media, clock)
        media.started, media.release = asyncio.Event(), asyncio.Event()
        preparing = asyncio.create_task(service.work_once())
        await asyncio.wait_for(media.started.wait(), 2)
        db.put("telegram_route", {"chat_id": "101;404", "topic_id": None})
        service.refresh_routes()
        media.release.set()
        await preparing
        await drain(service)
        assert [c[0] for c in bot.calls] == ["101", "101"]
        state = history(db, job)
        assert {r["chat_id"]: r["state"] for r in state["recipients"]} == {
            "101": "sent",
            "202": "held",
            "303": "held",
        }
        assert state["state"] == "held"
        assert db.get("telegram_recipient_state_used") is True
        # Restore the first revoked destination, but never add 404 to this job.
        db.put("telegram_route", {"chat_id": "101;202;404", "topic_id": None})
        service.refresh_routes()
        await drain(service)
        assert [c[0] for c in bot.calls] == ["101", "101", "202", "202"]
        # A different bot, even with an authorized chat ID, cannot take over
        # an old durable delivery without explicit restoration of its token.
        vault.write("telegram", "different-token")
        db.put("telegram_route", {"chat_id": THREE, "topic_id": None})
        service.refresh_routes()
        assert not await service.work_once()
        assert len(bot.calls) == 4
        vault.write("telegram", TOKEN)
        assert await service.work_once()
        await drain(service)
        assert [c[0] for c in bot.calls[-2:]] == ["303", "303"]
        assert history(db, job)["state"] == "sent"
        assert media.preparations == 1
    finally:
        db.close()


@pytest.mark.parametrize(
    "override,topic,expected",
    [("404;505;606", None, ["404", "505", "606"]), ("-100777", 123, ["-100777"])],
)
async def test_per_camera_override_is_entire_route_and_preserves_legacy_topic(
    tmp_path, override, topic, expected
):
    db, vault, media, bot, clock = services(tmp_path)
    try:
        job = configure(db, vault, override=override, topic=topic)
        service = make_service(db, vault, bot, media, clock)
        await drain(service)
        assert [chat for chat, _, _ in bot.calls] == expected * 2
        assert all(target == topic for _, target, _ in bot.calls)
        assert history(db, job)["state"] == "sent"
        if len(expected) > 1:
            assert db.get("telegram_multi_route_used") is True
    finally:
        db.close()


async def test_malformed_or_mismatched_route_token_marker_fails_closed(tmp_path):
    db, vault, media, bot, clock = services(tmp_path)
    try:
        job = configure(db, vault)
        service = make_service(db, vault, bot, media, clock)
        assert await service.work_once()
        with db.transaction():
            db.conn.execute("INSERT INTO config VALUES ('telegram_route_token','not-json')")
        assert not await service.work_once() and not bot.calls
        assert history(db, job)["state"] == "held"
        assert db.get("telegram_recipient_state_used") is True
        db.put("telegram_route_token", hashlib.sha256(b"different-token").hexdigest())
        assert not await service.work_once() and not bot.calls
        db.put("telegram_route_token", hashlib.sha256(TOKEN.encode()).hexdigest())
        await drain(service)
        assert history(db, job)["state"] == "sent"
    finally:
        db.close()


async def test_alert_fanout_is_durable_and_retry_isolated(tmp_path):
    db, vault, media, bot, clock = services(tmp_path)
    try:
        configure(db, vault)
        with db.transaction():
            db.conn.execute(
                "INSERT INTO camera_alerts(camera_id,code,at) VALUES (1,'camera_offline_alert',?)",
                (NOW,),
            )
        bot.alert_errors["202"] = BridgeError("telegram_network")
        service = make_service(db, vault, bot, media, clock)
        await drain(service)
        states = {r["chat_id"]: r["state"] for r in db.all("SELECT * FROM alert_recipients")}
        assert states == {"101": "sent", "202": "retry", "303": "sent"}
        assert [call[0] for call in bot.alerts] == ["101", "202", "303"]
        delay = db.one("SELECT next_at FROM alert_recipients WHERE chat_id='202'")["next_at"]
        db.close()
        db = DB(tmp_path / "bridge.sqlite3")
        db.recover()
        service = make_service(db, vault, bot, media, clock)
        assert not await service.work_once()
        clock[0] = delay + 1
        await drain(service)
        assert [call[0] for call in bot.alerts] == ["101", "202", "303", "202"]
        assert db.one("SELECT state FROM camera_alerts")["state"] == "sent"
    finally:
        db.close()


def test_legacy_migration_preserves_partial_receipt_and_pinned_destination(tmp_path):
    path = tmp_path / "bridge.sqlite3"
    migrations = Path(__file__).parents[1] / "tapo_bridge" / "migrations"
    with sqlite3.connect(path) as old:
        for name in ("001_initial", "002_camera_client", "003_camera_alarms"):
            old.executescript((migrations / f"{name}.sql").read_text())
            if name != "001_initial":
                old.execute("INSERT INTO config VALUES (?, 'true')", (f"schema:{name}",))
        old.executescript("""PRAGMA user_version=1;
            INSERT INTO cameras(id,device_id,host,name,model,chat_id,topic_id,enabled) VALUES (1,'one','host','Gate','Model','-100123',77,1);
            INSERT INTO jobs(id,camera_id,start,end,video_type,updated,state,chat_id,topic_id) VALUES (1,1,100,150,2,200,'uncertain','-100123',77);
            INSERT INTO parts VALUES (1,1,40,12,'sent'),(1,2,30,NULL,'sending');
            INSERT INTO camera_alerts(camera_id,code,at,state) VALUES (1,'camera_offline_alert',200,'sending');""")
    db = DB(path)
    try:
        db.recover()
        status = history(db, 1)
        recipient = status["recipients"][0]
        assert (
            recipient["chat_id"],
            recipient["topic_id"],
            recipient["state"],
            recipient["delivered_parts"],
            recipient["uncertain_part"],
        ) == ("-100123", 77, "uncertain", 1, 2)
        assert db.parts(1)[0]["message_id"] == 12
        assert db.one("SELECT state FROM camera_alerts")["state"] == "uncertain"
        assert not db.one("SELECT id FROM alert_recipients")
        assert db.recover_uncertain(1, received=True, recipient_id=recipient["id"])
        assert db.one("SELECT state FROM jobs WHERE id=1")["state"] == "sent"
        assert db.one("SELECT 1 FROM delivered WHERE camera_id=1 AND start=100")
        assert db.conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        db.close()


def test_reupgrade_imports_jobs_created_by_permitted_single_recipient_downgrade(tmp_path):
    path = tmp_path / "bridge.sqlite3"
    db = DB(path)
    db.discover([Camera("one", "Gate", "Fixture", "fixture.tplinkcloud.com")])
    db.close()
    # Simulate the legacy single-recipient worker after a safe rollback. The
    # additive 004 marker/table still exists, but the worker never writes it.
    with sqlite3.connect(path) as old:
        old.executescript("""INSERT INTO jobs(id,camera_id,start,end,video_type,updated,state,chat_id,topic_id)
            VALUES (1,1,100,150,2,200,'uncertain','-100123',77),
                   (2,1,200,250,2,300,'sent','-100123',77);
            INSERT INTO parts VALUES (1,1,40,12,'sent'),(1,2,30,NULL,'sending'),(2,1,20,13,'sent');
            INSERT INTO delivered VALUES (1,200);""")
    db = DB(path)
    try:
        db.recover()
        uncertain = history(db, 1)["recipients"][0]
        delivered = history(db, 2)["recipients"][0]
        assert uncertain["state"] == "uncertain" and uncertain["uncertain_part"] == 2
        assert delivered["state"] == "sent"
        assert (
            db.one(
                "SELECT message_id FROM recipient_parts WHERE recipient_id=? AND number=1",
                (delivered["id"],),
            )["message_id"]
            == 13
        )
        assert db.recover_uncertain(1, received=True, recipient_id=uncertain["id"])
    finally:
        db.close()
    db = DB(path)
    try:
        assert len(db.all("SELECT id FROM job_recipients")) == 2
        assert history(db, 1)["recipients"][0]["id"] == uncertain["id"]
        assert history(db, 1)["state"] == "sent"
    finally:
        db.close()


@pytest.mark.parametrize("verified_token", [True, False])
async def test_legacy_partial_receipt_pins_only_verified_startup_token(tmp_path, verified_token):
    from tapo_bridge.db import LEGACY_UNVERIFIED

    path = tmp_path / "bridge.sqlite3"
    db = DB(path)
    db.discover([Camera("one", "Gate", "Fixture", "fixture.tplinkcloud.com")])
    db.close()
    with sqlite3.connect(path) as old:
        old.executescript("""UPDATE cameras SET enabled=1,chat_id='-100123',topic_id=77 WHERE id=1;
            INSERT INTO jobs(id,camera_id,start,end,video_type,updated,state,chat_id,topic_id)
              VALUES (1,1,100,150,2,200,'uncertain','-100123',77);
            INSERT INTO parts VALUES (1,1,5,12,'sent'),(1,2,6,NULL,'sending');""")
    vault = SecretFiles(private_dir(tmp_path / "secrets"))
    if verified_token:
        vault.write("telegram", TOKEN)
    db = DB(path)
    media = FixtureMedia(private_dir(tmp_path / "spool"))
    (private_dir(media.ready(1)) / "part-002.mp4").write_bytes(b"second")
    bot = FixtureBot()
    try:
        service = make_service(db, vault, bot, media, [NOW])
        service.refresh_routes()  # the real app now calls this during startup
        db.recover()
        recipient = history(db, 1)["recipients"][0]
        expected = hashlib.sha256(TOKEN.encode()).hexdigest() if verified_token else LEGACY_UNVERIFIED
        assert (
            db.one("SELECT token_digest FROM job_recipients WHERE id=?", (recipient["id"],))[
                "token_digest"
            ]
            == expected
        )
        assert db.recover_uncertain(1, received=False, recipient_id=recipient["id"])
        vault.write("telegram", TOKEN)
        await drain(service)
        if verified_token:
            assert bot.calls == [("-100123", 77, "part-002.mp4")]
            assert history(db, 1)["state"] == "sent"
        else:
            assert bot.calls == []
            assert history(db, 1)["state"] == "held"
            assert history(db, 1)["recipients"][0]["state"] == "held"
            assert (
                db.one("SELECT token_digest FROM job_recipients WHERE id=?", (recipient["id"],))[
                    "token_digest"
                ]
                == LEGACY_UNVERIFIED
            )
        assert db.parts(1)[0]["message_id"] == 12
    finally:
        db.close()


@pytest.mark.parametrize(
    "corruption", ["token-json", "token-read", "route-json", "route-list", "route-topic"]
)
async def test_malformed_telegram_state_holds_queue_without_crashing_monitor(
    tmp_path, monkeypatch, corruption
):
    db, vault, media, bot, clock = services(tmp_path)
    try:
        job = configure(db, vault)
        service = make_service(db, vault, bot, media, clock)
        assert await service.work_once()
        if corruption == "token-json":
            (vault.path / "telegram.json").write_text("not-json")
        elif corruption == "token-read":

            def failed_read(name):
                raise OSError("private fixture")

            monkeypatch.setattr(vault, "read", failed_read)
        elif corruption == "route-json":
            with db.transaction():
                db.conn.execute("UPDATE config SET value='not-json' WHERE key='telegram_route'")
        elif corruption == "route-list":
            db.put("telegram_route", ["invalid"])
        else:
            db.put("telegram_route", {"chat_id": "101", "topic_id": ["invalid"]})
        assert service.refresh_routes()[0] is None
        assert not await service.work_once()
        assert history(db, job)["state"] == "held"
        assert not bot.calls
        assert (
            db.one("SELECT count(*) AS total FROM events WHERE code='telegram_route_changed'")["total"]
            == 1
        )
    finally:
        db.close()


def test_migration_of_legacy_discard_keeps_receipt_but_total_unknown(tmp_path):
    path = tmp_path / "bridge.sqlite3"
    migrations = Path(__file__).parents[1] / "tapo_bridge" / "migrations"
    with sqlite3.connect(path) as old:
        for name in ("001_initial", "002_camera_client", "003_camera_alarms"):
            old.executescript((migrations / f"{name}.sql").read_text())
            if name != "001_initial":
                old.execute("INSERT INTO config VALUES (?, 'true')", (f"schema:{name}",))
        # Same stored state as the actual 0.5.2 intent/confirm/reject/discard
        # lifecycle: retain the confirmed receipt, delete only unsent physical
        # rows, and preserve the historical clip deduplication marker.
        old.executescript("""
            PRAGMA user_version=1;
            INSERT INTO cameras(id,device_id,host,name,model,chat_id,enabled)
                VALUES (1,'one','host','Gate','Model','101',1);
            INSERT INTO jobs(id,camera_id,start,end,video_type,updated,state,chat_id)
                VALUES (1,1,100,150,2,200,'failed','101'),
                       (2,1,200,250,2,300,'sent','101');
            INSERT INTO parts VALUES (1,1,40,12,'sent'),(1,2,30,NULL,'pending'),
                                     (2,1,20,13,'sent'),(2,2,25,14,'sent');
            UPDATE jobs SET state='discarded' WHERE id=1 AND state='failed';
            INSERT OR IGNORE INTO delivered SELECT camera_id,start FROM jobs WHERE id IN (1,2);
            DELETE FROM parts WHERE job_id=1 AND state!='sent';
        """)
    db = DB(path)
    try:
        discarded = history(db, 1)
        recipient = discarded["recipients"][0]
        assert discarded["state"] == "discarded"
        assert discarded["parts"] is None and discarded["delivery_parts"] is None
        assert discarded["delivered_recipients"] == 0
        assert discarded["delivered_delivery_parts"] == 1
        assert recipient["state"] == "discarded" and recipient["parts"] is None
        assert recipient["delivered_parts"] == 1
        assert db.one(
            "SELECT number,message_id FROM recipient_parts WHERE recipient_id=?", (recipient["id"],)
        ) == {
            "number": 1,
            "message_id": 12,
        }
        assert db.one("SELECT 1 FROM delivered WHERE camera_id=1 AND start=100")
        delivered = history(db, 2)
        assert delivered["state"] == "sent" and delivered["delivered_recipients"] == 1
        assert delivered["recipients"][0]["state"] == "sent"
        assert delivered["delivery_parts"] == delivered["delivered_delivery_parts"] == 2
    finally:
        db.close()


async def test_modern_discard_preserves_full_recipient_completion(tmp_path):
    db, vault, media, bot, clock = services(tmp_path)
    try:
        configure(db, vault)
        service = make_service(db, vault, bot, media, clock)
        bot.errors[("202", None, "part-002.mp4")] = BridgeError("telegram_rejected", permanent=True)
        await drain(service)
        # 101 and 303 received every part; 202 received the first part only.
        job = history(db, 1)
        assert job["state"] == "failed"
        assert db.discard(1)
        job = history(db, 1)
        assert job["state"] == "discarded"
        assert job["delivered_recipients"] == 2 and job["delivery_parts"] == 6
        results = {r["chat_id"]: r for r in job["recipients"]}
        assert results["101"]["state"] == results["303"]["state"] == "sent"
        assert results["202"]["state"] == "discarded" and results["202"]["delivered_parts"] == 1
        assert results["202"]["parts"] == 2
    finally:
        db.close()


@pytest.mark.parametrize("revoke_during_preparation", [True, False])
@pytest.mark.parametrize("finalize", ["restore", "discard"])
async def test_pre_media_revocation_holds_parent_and_preserves_retry(
    tmp_path, monkeypatch, revoke_during_preparation, finalize
):
    db, vault, media, bot, clock = services(tmp_path)
    try:
        job_id = configure(db, vault, route="101")
        service = make_service(db, vault, bot, media, clock)
        entered, finish = asyncio.Event(), asyncio.Event()
        real_prepare = media.prepare

        async def transient_prepare(*args):
            entered.set()
            await finish.wait()
            raise BridgeError("relay_failed")

        monkeypatch.setattr(media, "prepare", transient_prepare)
        task = asyncio.create_task(service.work_once())
        await asyncio.wait_for(entered.wait(), 2)
        assert history(db, job_id)["state"] == "preparing"
        if revoke_during_preparation:
            db.put("telegram_route", {"chat_id": "404"})
            service.refresh_routes()
            assert history(db, job_id)["state"] == "preparing"
            assert not db.discard(job_id)
        finish.set()
        assert await asyncio.wait_for(task, 2)
        if not revoke_during_preparation:
            assert history(db, job_id)["state"] == "retry"
            db.put("telegram_route", {"chat_id": "404"})
            service.refresh_routes()
        held = db.one("SELECT state,attempts,next_at,error FROM jobs WHERE id=?", (job_id,))
        assert held["state"] == "held" and held["attempts"] == 1
        assert held["next_at"] > NOW and held["error"] == "relay_failed"
        assert not db.parts(job_id)
        detail = history(db, job_id)
        assert detail["state"] == "held" and detail["error"] == "telegram_route_changed"
        assert detail["recipients"][0]["state"] == "held"
        assert not bot.calls

        db.close()
        db = DB(tmp_path / "bridge.sqlite3")
        db.recover()
        service = make_service(db, vault, bot, media, clock)
        assert not await service.work_once()
        assert history(db, job_id)["state"] == "held"
        if finalize == "discard":
            assert db.discard(job_id)
            assert history(db, job_id)["state"] == "discarded"
            assert db.one("SELECT 1 FROM delivered WHERE camera_id=1 AND start=?", (NOW - 100,))
            assert not bot.calls
        else:
            db.put("telegram_route", {"chat_id": "101;404"})
            service.refresh_routes()
            restored = db.one("SELECT state,attempts,next_at,error FROM jobs WHERE id=?", (job_id,))
            assert restored == {**held, "state": "retry"}
            assert not await service.work_once()
            clock[0] = restored["next_at"] + 1
            monkeypatch.setattr(media, "prepare", real_prepare)
            await drain(service)
            assert [chat for chat, _, _ in bot.calls] == ["101", "101"]
            assert history(db, job_id)["state"] == "sent"
    finally:
        db.close()


@pytest.mark.parametrize("transition", ["retry", "rebuild", "extent"])
@pytest.mark.parametrize("finalize", ["restore", "discard"])
async def test_explicit_queue_actions_preserve_pre_media_hold(
    tmp_path, monkeypatch, transition, finalize
):
    db, vault, media, bot, clock = services(tmp_path)
    try:
        job_id = configure(db, vault, route="101")
        service = make_service(db, vault, bot, media, clock)
        real_prepare = media.prepare
        if transition == "rebuild":
            assert await service.work_once()
            (media.ready(job_id) / "part-001.mp4").unlink()
            assert await service.work_once()
            assert db.parts(job_id)
        else:

            async def fail_prepare(*args):
                raise BridgeError("relay_failed", permanent=True)

            monkeypatch.setattr(media, "prepare", fail_prepare)
            assert await service.work_once()
            assert not db.parts(job_id)
        assert history(db, job_id)["state"] == "failed"
        rid = db.job_recipients(job_id)[0]["id"]
        db.put("telegram_route", {"chat_id": "404"})
        service.refresh_routes()
        assert db.job_recipients(job_id)[0]["held"] == 1
        assert not await service.work_once()
        if transition == "extent":
            result = db.manual_job(1, NOW - 100, NOW - 80, 2, NOW)
            assert result == {"id": job_id, "state": "held"}
            assert history(db, job_id)["end"] == NOW - 80
        else:
            # Same Service entry point as POST /api/history/{id}/retry,
            # including regeneration after a physical media failure.
            assert service.retry_job(job_id, recipient_id=rid)
        assert db.one("SELECT state,attempts,next_at,error FROM jobs WHERE id=?", (job_id,)) == {
            "state": "held",
            "attempts": 0,
            "next_at": 0,
            "error": None,
        }
        assert history(db, job_id)["recipients"][0]["state"] == "held"
        assert not db.parts(job_id)
        assert not await service.work_once()
        assert not bot.calls

        db.close()
        db = DB(tmp_path / "bridge.sqlite3")
        db.recover()
        service = make_service(db, vault, bot, media, clock)
        assert history(db, job_id)["state"] == "held"
        assert not await service.work_once()
        if finalize == "discard":
            assert db.discard(job_id)
            assert history(db, job_id)["state"] == "discarded"
            assert db.one("SELECT 1 FROM delivered WHERE camera_id=1 AND start=?", (NOW - 100,))
            assert not bot.calls
        else:
            db.put("telegram_route", {"chat_id": "101;404"})
            service.refresh_routes()
            assert history(db, job_id)["state"] == "pending"
            monkeypatch.setattr(media, "prepare", real_prepare)
            await drain(service)
            assert [chat for chat, _, _ in bot.calls] == ["101", "101"]
            assert history(db, job_id)["state"] == "sent"
    finally:
        db.close()
