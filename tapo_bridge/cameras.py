import asyncio
import json
import math
import re
import time
from dataclasses import asdict
from datetime import datetime
from zoneinfo import ZoneInfo

from ontapo import __version__ as ONTAPO_VERSION

from .errors import BridgeError

BASE = {
    "device": "device_info",
    "summary": "summary",
    "components": "capabilities",
    "orientation": "orientation",
    "firmware": "get_firmware_status",
    "clock": "camera_now",
    "sd": "sd_card_status",
    "presets": "presets",
}
READINGS = {
    "privacy": "get_privacy_mode",
    "night": "get_day_night_mode",
    "motion": "get_motion_detection",
    "person": "get_person_detection",
    "line": "get_linecrossing_detection",
    "intrusion": "get_intrusion_detection",
    "tamper": "get_tamper_detection",
    "lamp": "get_whitelamp_status",
    "lamp_config": "get_whitelamp_config",
    "alarm": "get_alert_config",
    "push": "get_notifications",
    "patrol_status": "get_patrol_status",
    "patrol": "get_patrol_info",
    "patrol_action": "get_patrol_action",
    "tracking": "get_target_track",
    "stream": "get_stream_capability",
    "loop": "get_circular_recording",
}
CONTROLS = ("ptz", "recall", "reboot", "live", "archive", "talk")
MUTABLE = ("ptz", "recall")
CACHE_SECONDS = 600
RESTRICTED = {"cloud_permission", "cloud_model_rejected", "cloud_unauthorized", "cloud_signin_required"}
OFFLINE = {"camera_unavailable", "camera_missing"}


def capability_error(exc):
    if exc.code in RESTRICTED:
        return {"state": "restricted", "reason": exc.code}
    if exc.code == "camera_unsupported":
        return {"state": "unsupported", "reason": exc.code}
    return {"state": "unavailable", "reason": exc.code}


def public_value(key, result):
    if key == "device":
        basic = result.get("device_info", {}).get("basic_info", {})
        return {
            key: str(basic[name])[:160]
            for key, name in {
                "model": "device_model",
                "firmware": "sw_version",
                "hardware": "hw_version",
            }.items()
            if basic.get(name)
        }
    if key == "summary":
        return {
            "model": result.model,
            "firmware": result.firmware,
            "has_ptz": result.has_ptz,
            "has_sd_card": result.has_sd_card,
        }
    if key == "components":
        return sorted(result)
    if key == "orientation":
        return {**asdict(result), "flipped": result.flipped, "rotated": result.rotated}
    if key == "clock":
        return {"iso": result.isoformat(), "offset": int(result.utcoffset().total_seconds())}
    if key == "sd":
        return {
            **asdict(result),
            "recording_since": result.recording_since.isoformat() if result.recording_since else None,
            "used_bytes": result.used_bytes,
            "percent_used": result.percent_used if result.total_bytes else None,
            "healthy": result.healthy,
            "present": result.present,
        }
    if key == "presets":
        return [{"id": preset.id, "name": preset.name} for preset in result]
    return sanitize(result)


def sanitize(value, depth=0):
    """Render only bounded status data and omit private identifiers and credentials."""
    if depth > 12:
        return None
    if isinstance(value, dict):
        return {
            k: sanitize(v, depth + 1)
            for k, v in list(value.items())[:150]
            if isinstance(k, str)
            and not re.search(
                r"password|secret|token|psk|encrypt|user.?id|device.?id|account|mac|barcode|location|longitude|latitude|url|uuid",
                k,
                re.IGNORECASE,
            )
        }
    if isinstance(value, (list, tuple)):
        return [sanitize(v, depth + 1) for v in value[:150]]
    if isinstance(value, str):
        return value[:1024]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value if value is None or isinstance(value, (int, float, bool)) else None


class Cameras:
    def __init__(self, service):
        self.service = service
        self.db = service.db
        self.cloud = service.cloud
        self.gate = asyncio.Semaphore(4)
        self.refreshing = set()
        self.command_after = {}
        self.monitor_after = {}

    def camera(self, key):
        camera = self.db.camera(key)
        if not camera or not camera["present"]:
            raise BridgeError("camera_missing")
        if not self.cloud.usable:
            raise BridgeError("cloud_signin_required")
        return camera

    def cached(self, key):
        row = self.db.one("SELECT * FROM camera_features WHERE camera_id=?", (key,))
        if row:
            return {**row, "data": json.loads(row["data"])}
        return {"surveyed": 0, "info_at": None, "firmware": None, "data": {}}

    def store(self, key, *, surveyed, info_at, firmware, data):
        with self.db.transaction():
            self.db.conn.execute(
                """INSERT INTO camera_features VALUES (?,?,?,?,?) ON CONFLICT(camera_id) DO UPDATE SET
                   surveyed=excluded.surveyed,info_at=excluded.info_at,firmware=excluded.firmware,data=excluded.data""",
                (key, surveyed, info_at, firmware, json.dumps(data)),
            )

    async def read(self, camera, key, method, generation=None):
        if generation is None:
            generation = self.cloud.generation
        async with self.gate:
            if generation != self.cloud.generation:
                return capability_error(BridgeError("account_changed"))

            async def invoke(device):
                return await getattr(device, method)()

            try:
                async with asyncio.timeout(12):
                    value = await self.cloud.device(camera, invoke)
                    return {
                        "state": "working",
                        "value": public_value(key, value),
                        "at": int(time.time()),
                    }
            except BridgeError as exc:
                return capability_error(exc)
            except TimeoutError:
                return capability_error(BridgeError("operation_timeout"))
            except (TypeError, KeyError, AttributeError, ValueError):
                return capability_error(BridgeError("camera_response_invalid"))

    def controls(self, readings):
        components = readings.get("components", {})
        known = components.get("state") == "working"
        have = set(components.get("value", ())) if known else set()
        results = {
            "talk": {"state": "not_implemented", "reason": "camera_no_talk"},
            "reboot": {"state": "unverified", "reason": "camera_reboot_unverified"},
        }
        for key in ("ptz", "recall", "live", "archive"):
            if key in {"ptz", "recall"} and known and "ptz" not in have:
                results[key] = {"state": "unsupported", "reason": "camera_unsupported"}
            elif key in readings:
                results[key] = readings[key]
            else:
                results[key] = {"state": "unverified", "reported": "ptz" in have}
        return results

    def view(self, camera, cached):
        readings = cached["data"]
        info = readings.get("device", {}).get("value", {})
        summary = readings.get("summary", {}).get("value", {})
        fw = cached["firmware"]
        build = re.search(r"\bBuild\s+(\S+)", fw or "", re.IGNORECASE)
        return {
            "id": camera["id"],
            "name": camera["label"] or camera["name"],
            "model": info.get("model") or summary.get("model") or camera["model"],
            "firmware": fw,
            "build": build[1] if build else None,
            "hardware": info.get("hardware"),
            "info_at": cached["info_at"],
            "surveyed": cached["surveyed"],
            "ontapo": ONTAPO_VERSION,
            "connection": self.connection(camera, readings),
            "features": {
                **{key: readings.get(key, {"state": "unverified"}) for key in BASE | READINGS},
                "last_alarm": self.service.alarms.view(camera["id"]),
            },
            "controls": self.controls(readings),
        }

    @staticmethod
    def connection(camera, readings):
        current = readings.get("device", {})
        if current.get("state") == "working":
            return "online"
        if current.get("reason") in OFFLINE:
            return "offline"
        return current.get("state", camera["status"])

    async def profile(self, key, *, force=False):
        camera = self.camera(key)
        generation = self.cloud.generation
        await self.service.alarms.observe(camera)
        if generation != self.cloud.generation:
            raise BridgeError("account_changed")
        cached = self.cached(key)
        if not force and cached["surveyed"] and time.time() - cached["surveyed"] < CACHE_SECONDS:
            return self.view(camera, cached)
        if key in self.refreshing:
            if cached["surveyed"]:
                return self.view(camera, cached)
            raise BridgeError("camera_refresh_busy")
        self.refreshing.add(key)
        try:
            methods = BASE | READINGS
            basic = await self.read(camera, "device", BASE["device"], generation)
            if generation != self.cloud.generation:
                raise BridgeError("account_changed")
            firmware = basic.get("value", {}).get("firmware")
            if firmware and firmware != cached["firmware"]:
                cached["data"] = {}
            rows = await asyncio.gather(
                *(
                    self.read(camera, name, method, generation)
                    for name, method in methods.items()
                    if name != "device"
                )
            )
            if generation != self.cloud.generation:
                raise BridgeError("account_changed")
            # Preserve results of explicitly attempted controls during the survey.
            newest = self.cached(key)
            readings = (
                {k: v for k, v in newest["data"].items() if k in CONTROLS}
                if not firmware or firmware == newest["firmware"]
                else {}
            )
            readings.update(zip((name for name in methods if name != "device"), rows, strict=True))
            readings["device"] = basic
            now = int(time.time())
            info_at = basic.get("at", cached["info_at"])
            known_fw = (
                firmware or cached["firmware"] or readings["summary"].get("value", {}).get("firmware")
            )
            self.store(key, surveyed=now, info_at=info_at, firmware=known_fw, data=readings)
            return self.view(camera, self.cached(key))
        finally:
            self.refreshing.discard(key)

    def record(self, camera_id, control, result):
        cached = self.cached(camera_id)
        cached["data"][control] = result
        self.store(camera_id, **{k: cached[k] for k in ("surveyed", "info_at", "firmware", "data")})

    async def command(self, camera_id, action, *, x=0, y=0, preset=None):
        camera = self.camera(camera_id)
        cached = self.cached(camera_id)
        reason = self.controls(cached["data"])[action]
        if reason["state"] in {"restricted", "unsupported"}:
            raise BridgeError(reason["reason"])
        components = cached["data"].get("components", {})
        if components.get("state") != "working" or "ptz" not in components["value"]:
            raise BridgeError("camera_check_ptz")
        if action == "recall":
            presets = cached["data"].get("presets", {}).get("value", [])
            if preset not in {p["id"] for p in presets}:
                raise BridgeError("camera_preset_unknown")
        if self.command_after.get(camera_id, 0) > time.monotonic():
            raise BridgeError("camera_command_cooldown")
        self.command_after[camera_id] = time.monotonic() + 0.6
        generation = self.cloud.generation

        async def run(device):
            if action == "recall":
                await device.move_to_preset(preset)
            elif x and y:
                await device.move_motor(x, y)
            elif x:
                await device.pan(x)
            else:
                await device.tilt(y)

        try:
            await self.cloud.device(camera, run)
        except BridgeError as exc:
            if generation == self.cloud.generation:
                self.record(camera_id, action, capability_error(exc))
            raise
        self.record(camera_id, action, {"state": "working", "at": int(time.time())})

    async def day(self, camera, iso_day):
        try:
            clips = await self.cloud.search(camera, iso_day)
        except BridgeError as exc:
            if exc.code != "account_changed":
                self.record(camera["id"], "archive", capability_error(exc))
            raise
        self.record(camera["id"], "archive", {"state": "working", "at": int(time.time())})
        newest = {}
        for clip in clips:
            previous = newest.get(clip.start)
            if not previous or clip.end > previous.end:
                newest[clip.start] = clip
        return sorted(newest.values(), key=lambda clip: clip.start)

    async def dates(self, camera, first, last):
        return await self.cloud.device(camera, lambda dev: dev.recording_dates(first, last))

    async def monitor(self, camera):
        key = camera["id"]
        settings = self.db.get(f"monitor:{key}", {})
        cached = self.cached(key)
        if not settings.get("connection") and not settings.get("storage") and not cached["surveyed"]:
            return
        previous = self.db.one("SELECT * FROM camera_monitor WHERE camera_id=?", (key,)) or {}
        if not camera["present"] and not previous:
            return
        now = int(time.time())
        if self.monitor_after.get(key, 0) > now:
            return
        self.monitor_after[key] = now + (
            120 if settings.get("connection") or settings.get("storage") else 900
        )
        generation = self.cloud.generation
        basic = (
            (await self.read(camera, "device", BASE["device"], generation))
            if camera["present"]
            else {
                "state": "unavailable",
                "reason": "camera_missing",
            }
        )
        if generation != self.cloud.generation:
            self.monitor_after.pop(key, None)
            return
        sd = (
            await self.read(camera, "sd", BASE["sd"], generation)
            if settings.get("storage") and camera["present"]
            else {}
        )
        if generation != self.cloud.generation:
            self.monitor_after.pop(key, None)
            return
        firmware = basic.get("value", {}).get("firmware")
        if firmware and cached["firmware"] and firmware != cached["firmware"]:
            # Force the next camera card request to re-read the complete capability set.
            self.store(key, surveyed=0, info_at=basic["at"], firmware=firmware, data={"device": basic})
            self.db.event("INFO", "camera_firmware_changed", key)
        elif cached["surveyed"]:
            # Always publish the latest reachability result, including failure.
            # Preserve the last successful info timestamp/firmware, not its
            # stale online status.
            cached["data"]["device"] = basic
            self.store(
                key,
                surveyed=cached["surveyed"],
                info_at=basic.get("at", cached["info_at"]),
                firmware=firmware or cached["firmware"],
                data=cached["data"],
            )
        connection = previous.get("connection")
        failures = previous.get("failures", 0)
        storage = previous.get("storage")
        alerts = []
        if settings.get("connection") and basic["state"] == "working":
            if connection == "offline":
                alerts.append("camera_online_alert")
            connection, failures = "online", 0
        elif settings.get("connection") and basic.get("reason") in OFFLINE:
            failures += 1
            if failures >= 2 and connection != "offline":
                connection = "offline"
                alerts.append("camera_offline_alert")
        elif settings.get("connection"):
            # A cloud-side failure cannot confirm camera unreachability and
            # breaks the sequence of consecutive device failures.
            failures = 0
        if settings.get("storage") and sd.get("state") == "working":
            state = sd["value"]
            new_storage = (
                "ok"
                if state["healthy"] and not state["write_protected"] and not state["read_only"]
                else "fault"
            )
            if new_storage == "fault" and storage != "fault":
                alerts.append("camera_sd_alert")
            storage = new_storage
        with self.db.transaction():
            self.db.conn.execute(
                "INSERT OR REPLACE INTO camera_monitor VALUES (?,?,?,?,?)",
                (key, now, connection, failures, storage),
            )
            self.db.conn.executemany(
                "INSERT INTO camera_alerts(camera_id,code,at) VALUES (?,?,?)",
                [(key, code, now) for code in alerts],
            )
        for code in alerts:
            self.db.event("WARNING" if code != "camera_online_alert" else "INFO", code, key)
        if alerts:
            self.service.work_wake.set()

    async def resurvey(self):
        if not self.db.get("ontapo_resurvey", False):
            return
        generation = self.cloud.generation
        try:
            await self.service.discover()
            for row in self.db.all("SELECT id FROM cameras WHERE present=1 ORDER BY id"):
                if self.cloud.generation != generation:
                    return
                await self.profile(row["id"])
        except BridgeError:
            return
        if self.cloud.generation == generation:
            self.db.put("ontapo_resurvey", False)
            self.db.event("INFO", "ontapo_camera_resurvey")

    async def run(self):
        while True:
            if self.cloud.usable and not (
                self.service.maintenance and self.service.maintenance.exists()
            ):
                await self.resurvey()
                generation = self.cloud.generation
                for camera in self.db.all("SELECT * FROM cameras ORDER BY id"):
                    if generation != self.cloud.generation or not self.cloud.usable:
                        break
                    await self.monitor(camera)
            await asyncio.sleep(20)


def camera_calendar(camera, sampled_clock):
    zone = (
        ZoneInfo(camera["timezone"])
        if camera["timezone"]
        else datetime.fromisoformat(sampled_clock["iso"]).tzinfo
    )
    return datetime.now(zone).date()
