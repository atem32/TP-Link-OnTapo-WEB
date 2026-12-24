import asyncio
import hashlib
import json
import random
import shutil
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .alarms import CameraAlarms, video_caption
from .config import telegram_routes
from .errors import BridgeError
from .telegram import PUBLIC


def backoff(attempt, settings, minimum=0):
    maximum = min(settings.retry_max, settings.retry_base * 2 ** min(max(attempt - 1, 0), 16))
    return max(minimum, maximum * random.uniform(0.85, 1.0))


class Service:
    def __init__(self, db, vault, cloud, telegram, media, clock=time.time):
        self.db = db
        self.vault = vault
        self.cloud = cloud
        self.telegram = telegram
        self.media = media
        self.clock = clock
        self.alarms = CameraAlarms(db, cloud, clock)
        self.poll_wake = asyncio.Event()
        self.work_wake = asyncio.Event()
        self.tasks = []
        self.poll_failures = {}
        self.poll_after = {}
        self.zones = {}
        self.discover_after = 0
        self.discovery_attempts = 0
        self.discovery_lock = asyncio.Lock()
        self.telegram_after = db.get("telegram_after", 0)
        self.telegram_lock = asyncio.Lock()
        self.next_cleanup = 0
        self.maintenance = None
        self._route_signature = None
        self._route_mismatch = False

    def sweep(self, *, startup=False):
        for path in self.media.path.iterdir():
            if path.name.endswith(".work") and startup:
                shutil.rmtree(path, ignore_errors=True)
            if path.name.isascii() and path.name.isdecimal():
                parts = self.db.parts(int(path.name))
                if not parts or all(p["state"] == "sent" for p in parts):
                    self.media.clean(int(path.name))
                else:
                    # Confirmed parts are no longer needed for retry. Free
                    # them even when a later part remains pending/uncertain.
                    for part in parts:
                        if part["state"] == "sent":
                            self.remove_sent_part(path / f"part-{part['number']:03d}.mp4")

    def start(self):
        self.db.recover()
        if self.maintenance is None or not self.maintenance.exists():
            self.sweep(startup=True)
        self.tasks = [
            asyncio.create_task(self.poll_loop(), name="camera-poll"),
            asyncio.create_task(self.work_loop(), name="delivery"),
        ]
        self.db.event("INFO", "service_started")

    @staticmethod
    def remove_sent_part(path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            # SQLite already records successful delivery. The next sweep
            # retries the local cleanup; do not resend to recover disk space.
            pass

    async def stop(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    def wake(self, *, discover=False, camera=None):
        if discover:
            self.discover_after = 0
            self.discovery_attempts = 0
            self.poll_after.clear()
            self.poll_failures.clear()
            self.zones.clear()
        if camera is not None:
            self.zones.pop(camera, None)
            self.poll_after.pop(camera, None)
        self.poll_wake.set()
        self.work_wake.set()

    async def discover(self, *, force=False):
        async with self.discovery_lock:
            now = self.clock()
            if now < self.discover_after and (not force or self.discovery_attempts):
                if force:
                    raise BridgeError("discovery_cooldown")
                return None
            try:
                count = await self.cloud.discover()
            except BridgeError as exc:
                if exc.code == "account_changed":
                    raise
                self.discovery_attempts += 1
                self.discover_after = now + backoff(
                    self.discovery_attempts, self.db.settings(), exc.retry_after
                )
                self.db.event("WARNING", exc.code)
                raise
            self.discovery_attempts = 0
            self.discover_after = now + 300
            self.db.event("INFO", "cameras_discovered")
            return count

    async def camera_zone(self, camera, now):
        if camera["timezone"]:
            return ZoneInfo(camera["timezone"])
        cached = self.zones.get(camera["id"])
        generation = self.cloud.generation
        if cached and cached[0] > now and cached[2:] == (camera["host"], generation):
            return cached[1]
        zone = (await self.cloud.camera_time(camera)).tzinfo
        if generation != self.cloud.generation:
            raise BridgeError("account_changed")
        self.zones[camera["id"]] = (now + 900, zone, camera["host"], generation)
        return zone

    async def poll_camera(self, camera, settings):
        now = int(self.clock())
        key, revision = camera["id"], camera["revision"]
        generation = self.cloud.generation
        await self.alarms.observe(camera)
        if generation != self.cloud.generation:
            raise BridgeError("account_changed")
        zone = await self.camera_zone(camera, now)
        if generation != self.cloud.generation:
            raise BridgeError("account_changed")
        today = datetime.fromtimestamp(now, zone).date()
        yesterday = today - timedelta(days=1)
        activation = camera["activation"]
        first = datetime.fromtimestamp(activation, zone).date()
        cursor = date.fromisoformat(camera["cursor_day"]) if camera["cursor_day"] else first
        requested = self.db.one("SELECT day,end_day FROM backfill WHERE camera_id=?", (key,))
        manual = date.fromisoformat(requested["day"]) if requested else None
        days = {today}
        if yesterday >= min(first, cursor):
            days.add(yesterday)
        if cursor < yesterday:
            days.add(cursor)
        if manual and manual <= today:
            days.add(manual)
        indexed = []
        for day in sorted(days, reverse=True):
            day_key = day.isoformat()
            clips = await self.cloud.search(camera, day_key)
            if generation != self.cloud.generation:
                raise BridgeError("account_changed")
            indexed.extend(clips)
            scan_time = int(self.clock())
            settled = self.db.scan(
                key,
                day_key,
                clips,
                0 if day == manual else activation,
                scan_time,
                settings,
                revision=revision,
            )
            if settled and day == manual:
                self.db.advance(key, day_key, manual=True)
            if settled and day == cursor and day < yesterday:
                self.db.advance(key, day_key, manual=False)
        self.db.correlate_alarms(key, indexed)
        self.db.poll_status(key, revision, "online", int(self.clock()))
        self.work_wake.set()

    async def poll_once(self):
        await self.cloud.expire_mfa()
        if not self.cloud.usable:
            return
        generation = self.cloud.generation
        settings = self.db.settings()
        cameras = self.db.all("SELECT * FROM cameras WHERE present=1 AND enabled=1 ORDER BY id")
        throttle = asyncio.Semaphore(4)

        async def discover():
            try:
                await self.discover()
            except BridgeError:
                pass

        async def poll(camera):
            key = camera["id"]
            if self.poll_after.get(key, 0) > self.clock():
                return
            async with throttle:
                if generation != self.cloud.generation or not self.cloud.usable:
                    return
                current = self.db.camera(key)
                if not current or not current["present"] or current["revision"] != camera["revision"]:
                    return
                try:
                    await self.poll_camera(camera, settings)
                    if generation != self.cloud.generation:
                        return
                    self.poll_failures.pop(key, None)
                    self.poll_after.pop(key, None)
                except BridgeError as exc:
                    if exc.code == "account_changed" or generation != self.cloud.generation:
                        return
                    count = self.poll_failures.get(key, 0) + 1
                    self.poll_failures[key] = count
                    self.poll_after[key] = self.clock() + max(
                        settings.poll_seconds,
                        backoff(count, settings, exc.retry_after),
                    )
                    self.db.poll_status(key, camera["revision"], exc.code)
                    if count in {1, 2, 4, 8} or count % 32 == 0:
                        self.db.event("WARNING", exc.code, key)

        await asyncio.gather(discover(), *(poll(camera) for camera in cameras))

    async def poll_loop(self):
        while True:
            self.poll_wake.clear()
            started = self.clock()
            if self.maintenance and self.maintenance.exists():
                await self.wait(self.poll_wake, 2)
                continue
            await self.poll_once()
            period = self.db.settings().poll_seconds
            await self.wait(self.poll_wake, max(1, started + period - self.clock()))

    async def work_loop(self):
        while True:
            self.work_wake.clear()
            if self.maintenance and self.maintenance.exists():
                await self.wait(self.work_wake, 2)
                continue
            now = int(self.clock())
            if now >= self.next_cleanup:
                self.sweep(startup=True)
                self.db.prune(now - self.db.settings().retention_days * 86400)
                self.next_cleanup = now + 3600
            worked = await self.work_once()
            if not worked:
                await self.wait(self.work_wake, 3)

    @staticmethod
    async def wait(event, seconds):
        try:
            await asyncio.wait_for(event.wait(), seconds)
        except TimeoutError:
            pass

    def retry_state(self, job, exc, settings):
        attempts = job["attempts"] + 1
        if exc.code == "telegram_oversize":
            return "oversize", attempts, 0
        if exc.permanent or (settings.max_attempts and attempts >= settings.max_attempts):
            return "failed", attempts, 0
        return "retry", attempts, int(self.clock() + backoff(attempts, settings, exc.retry_after)) + 1

    def api_config(self):
        stored = self.db.get("telegram_api", {})
        mode = stored.get("mode", "public")
        return {
            "mode": mode,
            "address": stored.get("address", ""),
            "max_bytes": stored.get("max_bytes", min(50_000_000, self.db.settings().telegram_bytes)),
            "paused": stored.get("paused", False),
        }

    @staticmethod
    def telegram_base(config):
        return config["address"] if config["mode"] == "local" else PUBLIC

    def refresh_routes(self):
        """Re-read destination/token intent and hold revoked recipients.

        The private token file and the SQLite route cannot be replaced in one
        filesystem transaction. A persisted intended digest that disagrees
        with the token is a fail-closed state, not permission to send.
        """
        mismatch = False
        try:
            token = self.vault.read("telegram")
            if token is not None and (not isinstance(token, str) or not token):
                raise ValueError("invalid_token")
            digest = hashlib.sha256(token.encode()).hexdigest() if token else None
        except (OSError, ValueError, TypeError):
            token, digest, mismatch = None, None, True
        try:
            route = self.db.get("telegram_route", {})
            if not isinstance(route, dict):
                raise ValueError("invalid_route")
            topic = route.get("topic_id")
            if topic is not None and (type(topic) is not int or not 1 <= topic <= 2_147_483_647):
                raise ValueError("invalid_topic")
            telegram_routes(route.get("chat_id"), topic)
        except (OSError, ValueError, TypeError):
            route, mismatch = {}, True
        intent = self.db.one("SELECT value FROM config WHERE key='telegram_route_token'")
        if intent:
            try:
                mismatch = mismatch or json.loads(intent["value"]) != digest
            except (ValueError, TypeError):
                mismatch = True
        if mismatch:
            digest = None
            token = None
            if not self._route_mismatch:
                self.db.event("WARNING", "telegram_route_changed")
                self.db.put("telegram_recipient_state_used", True)
        self._route_mismatch = mismatch
        camera_routes = tuple(
            (row["id"], row["chat_id"], row["topic_id"])
            for row in self.db.all("SELECT id,chat_id,topic_id FROM cameras ORDER BY id")
        )
        signature = (digest, route.get("chat_id"), route.get("topic_id"), camera_routes)
        if signature != self._route_signature:
            self.db.reconcile_routes(route, digest)
            self._route_signature = signature
        return token, route, digest

    async def send_alert(self, token, route, base, digest):
        alert = self.db.next_alert(int(self.clock()), route, digest)
        if not alert:
            return False
        messages = {
            "camera_online_alert": "Камера снова доступна / Camera reachable again",
            "camera_offline_alert": "Камера недоступна / Camera unavailable",
            "camera_sd_alert": "Неисправность microSD / microSD fault",
        }
        aid, rid = alert["id"], alert["recipient_id"]
        self.db.alert_result(aid, rid, "sending", attempts=alert["attempts"])
        try:
            message_id = await self.telegram.test(
                token,
                alert["chat_id"],
                alert["topic_id"],
                f"{alert['name']} · {messages[alert['code']]}",
                base=base,
            )
        except BridgeError as exc:
            state, attempts, due = self.retry_state(alert, exc, self.db.settings())
            if exc.uncertain:
                state, due = "uncertain", 0
            elif state == "oversize":
                state = "failed"
            if exc.code == "telegram_rate_limit":
                self.telegram_after = max(
                    self.telegram_after, due or self.clock() + max(5, exc.retry_after)
                )
                self.db.put("telegram_after", self.telegram_after)
            self.db.alert_result(aid, rid, state, attempts=attempts, next_at=due, error=exc.code)
            self.db.event("WARNING", exc.code, alert["camera_id"])
        else:
            self.db.alert_result(aid, rid, "sent", message_id=message_id)
            self.db.event("INFO", "camera_alert_sent", alert["camera_id"])
        return True

    async def work_once(self):
        if self.telegram_lock.locked():
            return False
        # All configuration mutations use this lock as well as sends. Capture
        # live token/route/API settings here, never before waiting for a lock.
        async with self.telegram_lock:
            token, route, digest = self.refresh_routes()
            config = self.api_config()
            if not token or config["paused"] or self.clock() < self.telegram_after:
                return False
            base = self.telegram_base(config)
            if await self.send_alert(token, route, base, digest):
                return True
            job = self.db.next_job(int(self.clock()), route.get("chat_id"), self.cloud.usable)
            if not job:
                return False
            if not self.db.ensure_job_recipients(job, route, digest):
                return False
            settings = self.db.settings().model_copy(update={"telegram_bytes": config["max_bytes"]})
            parts = self.db.parts(job["id"])
            if parts:
                part = self.db.next_recipient_part(job["id"], int(self.clock()))
                if not part:
                    return True  # snapshot/reconciliation changed the queue; pick another job
                await self.deliver_part(job, part, parts, settings, token, route, base)
                return True
            if not any(not r["held"] for r in self.db.job_recipients(job["id"])):
                return True
            self.db.update_job(job["id"], "preparing")
        # Do not keep the Telegram configuration lock during a potentially
        # lengthy camera download/remux. The destination set is durable already.
        try:
            sizes = await self.media.prepare(job, self.cloud, settings)
            self.db.prepared(job["id"], sizes)
        except (BridgeError, OSError) as exc:
            problem = exc if isinstance(exc, BridgeError) else BridgeError("disk_limit")
            state, attempts, delay = self.retry_state(job, problem, settings)
            self.db.update_job(
                job["id"],
                state,
                error=problem.code,
                attempts=attempts,
                next_at=delay,
                size=problem.size,
            )
            self.db.event("WARNING", problem.code, job["camera_id"], job["id"])
        return True

    async def deliver_part(self, job, part, parts, settings, token, route, base):
        job_id, rid, number = job["id"], part["recipient_id"], part["number"]
        path = self.media.ready(job_id) / f"part-{number:03d}.mp4"
        if not path.is_file() or path.stat().st_size != part["bytes"]:
            self.db.recipient_result(job_id, rid, number, "failed", error="media_missing")
            self.db.event("ERROR", "media_missing", job["camera_id"], job_id)
            return
        if part["bytes"] > settings.telegram_bytes:
            self.db.recipient_result(job_id, rid, number, "oversize", error="telegram_oversize")
            return
        start, end = job["start"], job["end"]
        alarm = self.db.alarms_in(job["camera_id"], start, end, limit=2).event(start, end)
        caption = video_caption(job, alarm, route.get("caption_language", "ru"), number, len(parts))
        self.db.recipient_result(job_id, rid, number, "sending", attempts=part["attempts"])
        try:
            message_id = await self.telegram.upload(
                token, part["chat_id"], part["topic_id"], path, caption, base=base
            )
        except BridgeError as exc:
            if exc.uncertain:
                self.db.recipient_result(
                    job_id, rid, number, "uncertain", attempts=part["attempts"] + 1, error=exc.code
                )
            else:
                state, attempts, delay = self.retry_state(part, exc, settings)
                self.db.recipient_result(
                    job_id, rid, number, state, attempts=attempts, next_at=delay, error=exc.code
                )
                if exc.code == "telegram_rate_limit":
                    # Respect provider-wide rate limiting. Other failures are
                    # local to the recipient and cannot block a healthy chat.
                    self.telegram_after = max(
                        self.telegram_after, delay or self.clock() + max(5, exc.retry_after)
                    )
                    self.db.put("telegram_after", self.telegram_after)
            self.db.event("WARNING", exc.code, job["camera_id"], job_id)
        else:
            complete = self.db.recipient_result(job_id, rid, number, "sent", message_id=message_id)
            if complete:
                self.media.clean(job_id)
                self.db.event("INFO", "video_sent", job["camera_id"], job_id)
            elif (
                self.db.one("SELECT state FROM parts WHERE job_id=? AND number=?", (job_id, number))[
                    "state"
                ]
                == "sent"
            ):
                self.remove_sent_part(path)

    def retry_job(self, job_id, recipient_id=None):
        job = self.db.one("SELECT state,error FROM jobs WHERE id=?", (job_id,))
        if not job:
            return False
        heads = self.db._heads(job_id)
        if self.db.job_recipients(job_id):
            rebuild = any(
                p["error"] in {"media_missing", "telegram_oversize"}
                and (recipient_id is None or p["recipient_id"] == recipient_id)
                for p in heads
            )
            if not self.db.retry_recipients(job_id, recipient_id):
                return False
            if rebuild and self.db.reset_unconfirmed_parts(job_id, recipient_id):
                self.media.clean(job_id)
        else:
            if recipient_id is not None or not self.db.retry(job_id):
                return False
            if job["state"] in {"oversize", "failed"} and job["error"] in {
                "media_missing",
                "telegram_oversize",
            }:
                if self.db.reset_unconfirmed_parts(job_id):
                    self.media.clean(job_id)
        self.work_wake.set()
        return True
