import asyncio
import json
import logging
import re
import sys
import time
from collections import defaultdict
from datetime import datetime
from importlib.metadata import version

import httpx
from ontapo import AuthError, CloudError, DeviceError, MFARequired, OnTapo, OnTapoError, Unauthorized

from .errors import BridgeError
from .process import run_process

KNOWN_CHILD_CODES = {
    "relay_empty",
    "relay_busy",
    "relay_failed",
    "cloud_network",
    "disk_limit",
    "cloud_permission",
}
TP_HOST = re.compile(r"(?:[a-z0-9-]+\.)+tplinkcloud\.com", re.IGNORECASE)
log = logging.getLogger(__name__)


async def _send_legacy_email_mfa(session, password):
    """Compatibility for OnTapo 0.1.0; see upstream issue #1."""
    from ontapo import _crypto

    path = "/api/v2/account/getEmailVC4TerminalMFA"
    body = json.dumps(
        {
            "appType": _crypto.APP_TYPE,
            "cloudUserName": session.email,
            "cloudPassword": password,
            "MFAProcessId": session._mfa_process_id,
            "MFAType": 2,
            "terminalUUID": session.terminal_uuid,
        }
    ).encode()
    response = await session._client.post(
        session.account_base + path, content=body, headers=session._signed_headers(path, body)
    )
    if response.status_code != 200:
        log.warning("email MFA request failed: HTTP %d", response.status_code)
        raise AuthError("mfa_send_failed")
    try:
        data = response.json()
    except ValueError:
        log.warning("email MFA request failed: invalid JSON")
        raise AuthError("mfa_send_failed") from None
    code = data.get("error_code") if isinstance(data, dict) else None
    if type(code) is not int or code != 0:
        if type(code) is int:
            log.warning("email MFA request failed: cloud error %d", code)
        else:
            log.warning("email MFA request failed: missing or invalid error code")
        raise AuthError("mfa_send_failed")


class Cloud:
    def __init__(self, vault, db, client=OnTapo, clock=time.time):
        self.vault = vault
        self.db = db
        self.client = client
        self.legacy_email_mfa = client is OnTapo and version("ontapo") == "0.1.0"
        self.clock = clock
        self.data = vault.read("tapo")
        self.lock = asyncio.Lock()
        self.generation = 0
        self.pending = None
        self.reauth = db.get("cloud_reauth", False)
        self.refresh_failures = 0
        self.refresh_after = 0
        self.playback_locks = defaultdict(asyncio.Lock)

    @property
    def usable(self):
        return self.data is not None and not self.reauth

    def status(self):
        data = {"state": "relogin" if self.reauth else "connected" if self.data else "signed_out"}
        if self.pending and self.pending["until"] > self.clock():
            data["mfa"] = {"types": self.pending["types"], "sent": self.pending["type"]}
        data["login_after"] = self.db.get("cloud_login_after", 0)
        return data

    async def close(self):
        await self.cancel_mfa()

    async def cancel_mfa(self):
        if self.pending:
            pending, self.pending = self.pending, None
            pending.pop("mfa_password", None)
            await pending["session"].aclose()

    async def expire_mfa(self):
        async with self.lock:
            if self.pending and self.pending["until"] <= self.clock():
                await self.cancel_mfa()

    def save(self, data, *, login=False):
        self.vault.write("tapo", data)
        self.data = data
        self.reauth = False
        self.db.put("cloud_reauth", False)
        self.refresh_after = self.refresh_failures = 0
        if login:
            self.generation += 1
            self.db.discover([])
            self.db.invalidate_features()
        self.db.event("INFO", "cloud_signed_in" if login else "cloud_refreshed")

    async def login(self, email, password):
        async with self.lock:
            now = self.clock()
            if now < self.db.get("cloud_login_after", 0):
                raise BridgeError("login_cooldown")
            self.db.put("cloud_login_after", int(now + 60))
            await self.cancel_mfa()
            try:
                session = await self.client.login(email, password)
            except MFARequired as exc:
                if not exc.session:
                    raise BridgeError("mfa_unavailable") from None
                # Only email (type 2) is supported by this Bridge flow.
                if 2 not in exc.supported_types:
                    await exc.session.aclose()
                    raise BridgeError("mfa_unavailable") from None
                self.pending = {
                    "session": exc.session,
                    "types": [2],
                    "type": None,
                    "until": now + 600,
                    "next": now,
                    "attempts": 0,
                }
                # Only the affected version needs the original password for email
                # MFA. Keep it in memory for resends, never in the status or vault.
                if self.legacy_email_mfa:
                    self.pending["mfa_password"] = password
                return self.status()
            except AuthError:
                self.db.event("WARNING", "cloud_login_rejected")
                raise BridgeError("cloud_login_rejected") from None
            except (OnTapoError, httpx.HTTPError, ValueError):
                self.db.event("WARNING", "cloud_network")
                raise BridgeError("cloud_network") from None
            async with session:
                self.save(session.to_dict(), login=True)
            return self.status()

    def challenge(self):
        if not self.pending or self.pending["until"] <= self.clock():
            raise BridgeError("mfa_expired")
        if self.pending["next"] > self.clock():
            raise BridgeError("login_cooldown")
        return self.pending

    async def send_code(self, method):
        async with self.lock:
            if self.pending and self.pending["until"] <= self.clock():
                await self.cancel_mfa()
            challenge = self.challenge()
            if method not in challenge["types"]:
                raise BridgeError("mfa_unavailable")
            challenge["next"] = self.clock() + 60
            try:
                if self.legacy_email_mfa:
                    await _send_legacy_email_mfa(challenge["session"], challenge["mfa_password"])
                else:
                    await challenge["session"].send_mfa_code(method)
            except (OnTapoError, httpx.HTTPError, ValueError):
                self.db.event("WARNING", "mfa_send_failed")
                raise BridgeError("mfa_send_failed") from None
            challenge["type"] = method
            challenge["verify_after"] = self.clock()
            return self.status()

    async def verify_code(self, code):
        async with self.lock:
            if self.pending and self.pending["until"] <= self.clock():
                await self.cancel_mfa()
            challenge = self.pending
            if not challenge or challenge["type"] is None:
                raise BridgeError("mfa_expired")
            if challenge["verify_after"] > self.clock():
                raise BridgeError("login_cooldown")
            challenge["verify_after"] = self.clock() + 10
            challenge["attempts"] += 1
            try:
                await challenge["session"].submit_mfa(code, challenge["type"])
            except (OnTapoError, httpx.HTTPError, ValueError):
                if challenge["attempts"] >= 3:
                    await self.cancel_mfa()
                    self.db.put("cloud_login_after", int(self.clock() + 120))
                raise BridgeError("mfa_verification_failed") from None
            try:
                self.save(challenge["session"].to_dict(), login=True)
            finally:
                await self.cancel_mfa()
            return self.status()

    async def sign_out(self):
        async with self.lock:
            await self.cancel_mfa()
            self.vault.remove("tapo")
            self.data = None
            self.generation += 1
            self.reauth = False
            self.db.put("cloud_reauth", False)
            self.db.discover([])
            self.db.invalidate_features()
            self.db.event("INFO", "cloud_signed_out")

    async def refresh(self, previous, generation):
        async with self.lock:
            if generation != self.generation:
                raise BridgeError("account_changed")
            if not self.usable:
                raise BridgeError("cloud_signin_required")
            if previous is not self.data:
                return
            now = self.clock()
            if now < self.refresh_after:
                raise BridgeError("cloud_refresh_delayed", retry_after=self.refresh_after - now)
            try:
                async with self.client.from_dict(previous) as session:
                    await session.refresh()
                    self.save(session.to_dict())
            except Unauthorized:
                self.reauth = True
                self.db.put("cloud_reauth", True)
                self.db.event("WARNING", "cloud_signin_required")
                raise BridgeError("cloud_signin_required") from None
            except (OnTapoError, httpx.HTTPError, ValueError):
                self.refresh_failures += 1
                self.refresh_after = now + min(1800, 30 * 2 ** min(self.refresh_failures - 1, 8))
                raise BridgeError("cloud_network", retry_after=self.refresh_after - now) from None

    async def call(self, operation, *, host=None):
        if not self.usable:
            raise BridgeError("cloud_signin_required")
        generation = self.generation
        for attempt in range(2):
            # Waiting for the shared refresh lock can overlap a logout or a
            # login for another account. Never construct a retry from that state.
            if generation != self.generation:
                raise BridgeError("account_changed")
            if not self.usable:
                raise BridgeError("cloud_signin_required")
            previous = self.data
            # Disable implicit refresh on operation-scoped sessions. A single shared
            # refresh is serialized and its rotated token is committed before reuse.
            snapshot = {**previous, "refreshToken": ""}
            if host:
                if not TP_HOST.fullmatch(host):
                    raise BridgeError("cloud_invalid_server", permanent=True)
                snapshot["appServer"] = host
            try:
                result = await operation(snapshot)
            except Unauthorized:
                if generation != self.generation:
                    raise BridgeError("account_changed") from None
                if attempt:
                    raise BridgeError("cloud_unauthorized") from None
                await self.refresh(previous, generation)
                continue
            except CloudError as exc:
                raise BridgeError(
                    "cloud_rate_limit"
                    if exc.status_code == 429
                    else "cloud_model_rejected"
                    if exc.status_code == 400
                    else "cloud_permission"
                    if exc.status_code == 403
                    else "cloud_gateway",
                    retry_after=60 if exc.status_code == 429 else 0,
                ) from None
            except DeviceError as exc:
                code = {-71114: "no_sd_card", -40101: "camera_unsupported"}.get(exc.error_code)
                raise BridgeError(code or "camera_unavailable") from None
            except (AttributeError, KeyError, TypeError, OverflowError):
                # Unexpected provider response fields are a failed operation,
                # not a reason to crash the polling worker or advance a cursor.
                raise BridgeError("camera_response_invalid") from None
            except (httpx.HTTPError, OSError, OnTapoError, ValueError):
                raise BridgeError("cloud_network") from None
            if generation != self.generation:
                raise BridgeError("account_changed")
            return result
        raise BridgeError("cloud_unauthorized")

    async def discover(self):
        async def list_cameras(snapshot):
            async with self.client.from_dict(snapshot) as session:
                return await session.cameras()

        cameras = await self.call(list_cameras)
        if not isinstance(cameras, list) or any(
            not isinstance(getattr(camera, name, None), str)
            for camera in cameras
            for name in ("device_id", "app_server", "name", "model")
        ):
            # Keep the last inventory on a malformed discovery, rather than
            # marking every camera absent or letting the background task die.
            raise BridgeError("camera_response_invalid")
        self.db.discover(cameras)
        return len(cameras)

    async def camera_time(self, camera):
        async def get_time(snapshot):
            async with self.client.from_dict(snapshot) as session:
                return await session.device(camera["device_id"]).camera_now()

        result = await self.call(get_time, host=camera["host"])
        if not isinstance(result, datetime) or result.utcoffset() is None:
            raise BridgeError("camera_response_invalid")
        return result

    async def search(self, camera, day):
        async def search_day(snapshot):
            async with self.client.from_dict(snapshot) as session:
                return await session.device(camera["device_id"]).search_day(
                    day.replace("-", ""), as_utc=True
                )

        result = await self.call(search_day, host=camera["host"])
        if not isinstance(result, list) or any(
            not isinstance(getattr(clip, "start", None), datetime)
            or not isinstance(getattr(clip, "end", None), datetime)
            or clip.start.utcoffset() is None
            or clip.end.utcoffset() is None
            or clip.end <= clip.start
            or type(getattr(clip, "video_type", None)) is not int
            for clip in result
        ):
            raise BridgeError("camera_response_invalid")
        return result

    async def device(self, camera, operation):
        async def apply(snapshot):
            async with self.client.from_dict(snapshot) as session:
                return await operation(session.device(camera["device_id"], name=camera.get("name", "")))

        return await self.call(apply, host=camera["host"])

    async def preview(self, camera, path, *, seconds, resolution, limit, snapshot=False):
        await self.media_child(
            camera,
            path,
            limit,
            {
                "operation": "snapshot" if snapshot else "preview",
                "seconds": seconds,
                "resolution": resolution,
            },
            seconds + 55,
        )

    async def download(self, job, path, limit):
        device_id = job["device_id"]
        # The relay grants one playback slot per physical camera. Both archive
        # and delivery acquire this lock before consuming the slot.
        lock = self.playback_locks[device_id]
        if lock.locked():
            raise BridgeError("relay_busy", retry_after=10)
        async with lock:
            await self.media_child(
                job,
                path,
                limit,
                {"clip": [job["start"], job["end"], job["video_type"]]},
                min(14_400, max(180, (job["end"] - job["start"]) * 4 + 260)),
            )

    async def media_child(self, camera, path, limit, arguments, deadline):
        async def transfer(snapshot):
            data = json.dumps(
                {
                    "session": snapshot,
                    "device_id": camera["device_id"],
                    "path": str(path),
                    "limit": limit,
                    **arguments,
                }
            ).encode()
            output = await run_process(
                sys.executable,
                "-m",
                "tapo_bridge.child",
                data=data,
                capture=True,
                deadline=deadline,
                error="relay_failed",
            )
            result = output.decode().strip()
            if result == "unauthorized":
                raise Unauthorized()
            if result != "ok":
                raise BridgeError(result if result in KNOWN_CHILD_CODES else "relay_failed")

        await self.call(transfer, host=camera["host"])
