import asyncio
import random
import shutil
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .alarms import CameraAlarms, video_caption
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

    async def send_alert(self, token, route, base):
        alert = self.db.one(
            """SELECT a.*,coalesce(nullif(c.label,''),c.name) AS name,c.chat_id,c.topic_id
               FROM camera_alerts a JOIN cameras c ON c.id=a.camera_id
               WHERE a.state='pending' AND a.next_at<=? AND coalesce(c.chat_id,?) IS NOT NULL
               ORDER BY a.id LIMIT 1""",
            (int(self.clock()), route.get("chat_id")),
        )
        if not alert:
            return False
        chat = alert["chat_id"] or route["chat_id"]
        topic = alert["topic_id"] if alert["chat_id"] else route.get("topic_id")
        messages = {
            "camera_online_alert": "Камера снова доступна / Camera reachable again",
            "camera_offline_alert": "Камера недоступна / Camera unavailable",
            "camera_sd_alert": "Неисправность microSD / microSD fault",
        }
        with self.db.transaction():
            self.db.conn.execute("UPDATE camera_alerts SET state='sending' WHERE id=?", (alert["id"],))
        try:
            await self.telegram.test(
                token, chat, topic, f"{alert['name']} · {messages[alert['code']]}", base=base
            )
        except BridgeError as exc:
            state = "uncertain" if exc.uncertain else "failed" if exc.permanent else "pending"
            attempts = alert["attempts"] + 1
            due = int(self.clock() + backoff(attempts, self.db.settings(), exc.retry_after)) + 1
            if exc.code == "telegram_rate_limit":
                self.telegram_after = max(self.telegram_after, due)
                self.db.put("telegram_after", self.telegram_after)
            self.db.event("WARNING", exc.code, alert["camera_id"])
        else:
            state, attempts, due = "sent", alert["attempts"], 0
            self.db.event("INFO", "camera_alert_sent", alert["camera_id"])
        with self.db.transaction():
            self.db.conn.execute(
                "UPDATE camera_alerts SET state=?,attempts=?,next_at=? WHERE id=?",
                (state, attempts, due, alert["id"]),
            )
        return True

    async def work_once(self):
        token = self.vault.read("telegram")
        config = self.api_config()
        if (
            not token
            or config["paused"]
            or self.clock() < self.telegram_after
            or self.telegram_lock.locked()
        ):
            return False
        route = self.db.get("telegram_route", {})
        base = self.telegram_base(config)
        async with self.telegram_lock:
            if await self.send_alert(token, route, base):
                return True
        job = self.db.next_job(int(self.clock()), route.get("chat_id"), self.cloud.usable)
        if not job:
            return False
        settings = self.db.settings().model_copy(update={"telegram_bytes": config["max_bytes"]})
        parts = self.db.parts(job["id"])
        if not parts:
            self.db.update_job(job["id"], "preparing")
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

        part = next(p for p in parts if p["state"] != "sent")
        if job["chat_id"]:
            chat, topic = job["chat_id"], job["topic_id"]
        elif job["override_chat"]:
            chat, topic = job["override_chat"], job["override_topic"]
        else:
            chat, topic = route["chat_id"], route.get("topic_id")
        path = self.media.ready(job["id"]) / f"part-{part['number']:03d}.mp4"
        if not path.is_file() or path.stat().st_size != part["bytes"]:
            self.db.update_job(job["id"], "failed", error="media_missing")
            self.db.event("ERROR", "media_missing", job["camera_id"], job["id"])
            return True
        if part["bytes"] > settings.telegram_bytes:
            self.db.update_job(job["id"], "oversize", error="telegram_oversize")
            return True
        start, end = job["start"], job["end"]
        alarm = self.db.alarms_in(job["camera_id"], start, end, limit=2).event(start, end)
        caption = video_caption(
            job, alarm, route.get("caption_language", "ru"), part["number"], len(parts)
        )
        self.db.intent(job["id"], part["number"], chat, topic)
        try:
            async with self.telegram_lock:
                message_id = await self.telegram.upload(token, chat, topic, path, caption, base=base)
        except BridgeError as exc:
            if exc.uncertain:
                self.db.update_job(job["id"], "uncertain", error=exc.code)
            else:
                state, attempts, delay = self.retry_state(job, exc, settings)
                self.db.reject_part(job["id"], part["number"], state, attempts, delay, exc.code)
                if exc.code in {"telegram_rate_limit", "telegram_network", "telegram_unavailable"}:
                    self.telegram_after = max(self.telegram_after, delay or self.clock() + 15)
                    if exc.code == "telegram_rate_limit":
                        self.db.put("telegram_after", self.telegram_after)
            self.db.event("WARNING", exc.code, job["camera_id"], job["id"])
        else:
            complete = self.db.confirm_part(job["id"], part["number"], message_id)
            if complete:
                self.media.clean(job["id"])
                self.db.event("INFO", "video_sent", job["camera_id"], job["id"])
            else:
                self.remove_sent_part(path)
        return True

    def retry_job(self, job_id):
        job = self.db.one("SELECT state,error FROM jobs WHERE id=?", (job_id,))
        if not job or not self.db.retry(job_id):
            return False
        if job["state"] in {"oversize", "failed"} and job["error"] in {
            "media_missing",
            "telegram_oversize",
        }:
            if not any(p["state"] == "sent" for p in self.db.parts(job_id)):
                with self.db.transaction():
                    self.db.conn.execute("DELETE FROM parts WHERE job_id=?", (job_id,))
                self.media.clean(job_id)
        self.work_wake.set()
        return True
