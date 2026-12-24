import asyncio
import re
from bisect import bisect_left
from datetime import UTC, datetime
from heapq import heappop, heappush
from zoneinfo import ZoneInfo

from .errors import BridgeError

# Only map values observed in OnTapo's published get_last_alarm response.
ONTAPO_TYPES = {"motion": "motion"}
CAPTIONS = {
    "motion": ("Обнаружено движение", "Motion detected"),
    "person": ("Обнаружен человек", "Person detected"),
    "animal": ("Обнаружено животное", "Animal detected"),
    "vehicle": ("Обнаружен автомобиль", "Vehicle detected"),
    "other": ("Обнаружено другое событие", "Other event detected"),
    "unknown": ("Обнаружено событие", "Event detected"),
}
RESTRICTED = {"cloud_permission", "cloud_model_rejected", "cloud_unauthorized", "cloud_signin_required"}


def alarm_type(raw):
    return ONTAPO_TYPES.get(raw, "unknown")


def parse_alarm(payload, now):
    if not isinstance(payload, dict) or not isinstance(payload.get("system"), dict):
        raise BridgeError("camera_response_invalid")
    alarm = payload["system"].get("last_alarm_info")
    if alarm is None or alarm == {}:
        return None
    if not isinstance(alarm, dict):
        raise BridgeError("camera_response_invalid")
    at = alarm.get("last_alarm_time")
    if at is None or at == "":
        return None
    if isinstance(at, str) and re.fullmatch(r"[0-9]{1,10}", at):
        at = int(at)
    if type(at) is not int or at < 0 or at > now + 300:
        raise BridgeError("camera_response_invalid")
    if at == 0:
        return None
    raw = alarm.get("last_alarm_type")
    if not isinstance(raw, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", raw):
        raw = ""
    return at, raw


def intervals(clips):
    # The SD index can return a newer end time for the same recording start.
    by_start = {}
    for clip in clips:
        start, end = int(clip.start.timestamp()), int(clip.end.timestamp())
        if end > start and end > by_start.get(start, start):
            by_start[start] = end
    return sorted(by_start.items())


def matches(recordings, alarms):
    """Find all overlaps at each observed instant without scanning every clip per alarm."""
    active = []
    index = 0
    for alarm in alarms:
        at = alarm["occurred_at"]
        while index < len(recordings) and recordings[index][0] <= at:
            start, end = recordings[index]
            heappush(active, (end, start))
            index += 1
        while active and active[0][0] <= at:
            heappop(active)
        if len(active) == 1:
            end, start = active[0]
            yield alarm, start, end, alarm["clip_start"] not in (None, start)
        elif active:
            yield alarm, None, None, True


class AlarmInterval:
    def __init__(self, rows):
        self.rows = rows
        self.times = [row["occurred_at"] for row in rows]

    def event(self, start, end):
        first = bisect_left(self.times, start)
        if first == len(self.times) or self.times[first] >= end:
            return None
        alarm = self.rows[first]
        if (
            (first + 1 < len(self.times) and self.times[first + 1] < end)
            or alarm["ambiguous"]
            or (alarm["clip_start"], alarm["clip_end"]) != (start, end)
        ):
            return None
        return alarm_type(alarm["raw_type"])


class CameraAlarms:
    def __init__(self, db, cloud, clock):
        self.db = db
        self.cloud = cloud
        self.clock = clock
        self.checked = {}
        self.reading = set()

    @staticmethod
    async def latest(device):
        method = getattr(device, "get_last_alarm", None)
        if not callable(method):
            raise BridgeError("camera_alarm_not_implemented")
        return await method()

    async def observe(self, camera):
        key = camera["id"]
        generation = self.cloud.generation
        now = int(self.clock())
        previous = self.checked.get(key)
        if key in self.reading or (previous and previous[0] == generation and now < previous[1]):
            return
        self.reading.add(key)
        try:
            try:
                async with asyncio.timeout(5):
                    payload = await self.cloud.device(camera, self.latest)
                event = parse_alarm(payload, int(self.clock()))
                if generation != self.cloud.generation:
                    return
                if event:
                    self.db.remember_alarm(key, *event)
                state, retry = {"state": "working", "at": int(self.clock())}, 5
            except TimeoutError:
                state, retry = {"state": "unavailable", "reason": "operation_timeout"}, 120
            except (AttributeError, KeyError, TypeError, ValueError):
                state, retry = {"state": "unavailable", "reason": "camera_response_invalid"}, 120
            except BridgeError as exc:
                if exc.code == "account_changed":
                    return
                state = {"state": "unavailable", "reason": exc.code}
                if exc.code in RESTRICTED:
                    state["state"] = "restricted"
                elif exc.code == "camera_unsupported":
                    state["state"] = "unsupported"
                elif exc.code == "camera_alarm_not_implemented":
                    state["state"] = "not_implemented"
                retry = max(120 if state["state"] == "unavailable" else 3600, exc.retry_after)
            if generation == self.cloud.generation:
                self.checked[key] = (generation, self.clock() + retry, state)
        finally:
            self.reading.discard(key)

    def view(self, key):
        cached = self.checked.get(key)
        state = cached[2] if cached and cached[0] == self.cloud.generation else {"state": "unverified"}
        latest = self.db.latest_alarm(key)
        if not latest:
            return {**state, "latest": None}
        category = alarm_type(latest["raw_type"])
        at = latest["occurred_at"]
        return {
            **state,
            "latest": {"type": category, "at": at},
            "value": {
                "system": {"last_alarm_info": {"last_alarm_type": category, "last_alarm_time": str(at)}}
            },
        }


def video_caption(job, event, language, part_number, parts):
    time = datetime.fromtimestamp(job["start"], UTC)
    if event or job["video_type"] == 2:
        zone = ZoneInfo(job["timezone"]) if job["timezone"] else UTC
        local = time.astimezone(zone)
        heading = " — ".join(dict.fromkeys(filter(None, (job["camera"], job["model"]))))
        label = CAPTIONS[event or "unknown"][language == "en"]
        caption = f"{heading}\n\n{label}\n\n{local:%d.%m.%Y, %H:%M:%S %Z}"
    else:
        caption = f"{job['camera']} · {time:%Y-%m-%d %H:%M:%S UTC}"
    if parts > 1:
        caption += f" · {part_number}/{parts}"
    return caption
