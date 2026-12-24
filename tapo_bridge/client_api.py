import time
from datetime import UTC, date, datetime, timedelta
from datetime import time as wall_time
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import Field, model_validator

from .archive import EXPORT_LEASE, RANGE_DAYS, ArchiveClip, ArchiveExport, check_clip, recording_days
from .config import Input
from .errors import BridgeError
from .viewing import ASSET_TTL, FILE_NAME, LIVE_LEASE

Resolution = Literal["HD", "VGA"]
Token = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


class Move(Input):
    x: int = Field(0, ge=-150, le=150)
    y: int = Field(0, ge=-150, le=150)

    @model_validator(mode="after")
    def check_movement(self):
        if not (self.x or self.y):
            raise ValueError("zero_step")
        return self


class Preset(Input):
    preset: str = Field(min_length=1, max_length=80)


class Monitoring(Input):
    connection: bool = False
    storage: bool = False


class LiveInput(Input):
    resolution: Resolution = "HD"


class Lease(Input):
    lease: Token


class Capture(LiveInput):
    seconds: int = Field(10, ge=5, le=30)


def create_client_router(access):
    router = APIRouter(prefix="/api", dependencies=access)

    def objects(request):
        return request.app.state.cameras, request.app.state.viewing, request.app.state.service

    @router.get("/cameras/{camera_id}/profile")
    async def profile(camera_id: int, request: Request):
        cameras, _, _ = objects(request)
        return await cameras.profile(camera_id)

    @router.post("/cameras/{camera_id}/profile")
    async def refresh(camera_id: int, request: Request):
        cameras, _, _ = objects(request)
        return await cameras.profile(camera_id, force=True)

    @router.post("/cameras/{camera_id}/ptz")
    async def move(camera_id: int, body: Move, request: Request):
        cameras, _, _ = objects(request)
        await cameras.command(camera_id, "ptz", x=body.x, y=body.y)
        return {"ok": True}

    @router.post("/cameras/{camera_id}/preset")
    async def preset(camera_id: int, body: Preset, request: Request):
        cameras, _, _ = objects(request)
        await cameras.command(camera_id, "recall", preset=body.preset)
        return {"ok": True}

    @router.get("/cameras/{camera_id}/monitor")
    async def monitor(camera_id: int, request: Request):
        _, _, service = objects(request)
        if not service.db.camera(camera_id):
            raise HTTPException(404, "not_found")
        return Monitoring.model_validate(service.db.get(f"monitor:{camera_id}", {}))

    @router.put("/cameras/{camera_id}/monitor")
    async def set_monitor(camera_id: int, body: Monitoring, request: Request):
        cameras, _, service = objects(request)
        if not service.db.camera(camera_id):
            raise HTTPException(404, "not_found")
        service.db.put(f"monitor:{camera_id}", body.model_dump())
        cameras.monitor_after.pop(camera_id, None)
        return body

    @router.get("/archive/{camera_id}/dates")
    async def dates(camera_id: int, first: date, last: date, request: Request):
        cameras, _, _ = objects(request)
        if first > last or (last - first).days >= RANGE_DAYS:
            raise HTTPException(422, "archive_range")
        camera = cameras.camera(camera_id)
        return await recording_days(cameras, camera, first, last)

    @router.get("/archive/{camera_id}/clips")
    async def archive_day(
        camera_id: int,
        day: date,
        request: Request,
        kind: Literal["all", "continuous", "events"] = "all",
    ):
        cameras, _, service = objects(request)
        if day == date.max:
            raise HTTPException(422, "archive_range")
        camera = cameras.camera(camera_id)
        generation = service.cloud.generation
        await service.alarms.observe(camera)
        if generation != service.cloud.generation:
            raise BridgeError("account_changed")
        clips = await cameras.day(camera, day.isoformat())
        if generation != service.cloud.generation:
            raise BridgeError("account_changed")
        alarms = service.db.correlate_alarms(camera_id, clips)
        settled = time.time() - service.db.settings().settle_seconds
        approximate = False
        if camera["timezone"]:
            zone = ZoneInfo(camera["timezone"])
        else:
            try:
                zone = (await service.cloud.camera_time(camera)).tzinfo
            except BridgeError as exc:
                if exc.code == "account_changed":
                    raise
                zone, approximate = UTC, True
        if generation != service.cloud.generation:
            raise BridgeError("account_changed")
        midnight = datetime.combine(day, wall_time.min, zone)
        tomorrow = datetime.combine(day + timedelta(days=1), wall_time.min, zone)
        rows = []
        for clip in clips:
            if kind != "all" and clip.video_type != (1 if kind == "continuous" else 2):
                continue
            start, end = int(clip.start.timestamp()), int(clip.end.timestamp())
            category = alarms.event(start, end)
            rows.append(
                {
                    "start": start,
                    "end": end,
                    "video_type": clip.video_type,
                    "settled": end <= settled,
                    "event_type": category or ("unknown" if clip.video_type == 2 else None),
                }
            )
        return {
            "midnight": int(midnight.timestamp()),
            "next_midnight": int(tomorrow.timestamp()),
            "offset": int(midnight.utcoffset().total_seconds()),
            "approximate": approximate,
            "clips": rows,
        }

    async def find_clip(camera, body, cameras, service, *, annotate=False):
        if body.day > date.today() + timedelta(days=2):
            raise HTTPException(422, "archive_range")
        generation = service.cloud.generation
        clips = await cameras.day(camera, body.day.isoformat())
        if generation != service.cloud.generation:
            raise BridgeError("account_changed")
        selected = next(
            (clip for clip in reversed(clips) if int(clip.start.timestamp()) == body.start), None
        )
        clip = check_clip(selected, body, time.time() - service.db.settings().settle_seconds)
        if annotate:
            service.db.correlate_alarms(camera["id"], clips)
        return clip

    @router.post("/archive/{camera_id}/prepare", status_code=202)
    async def prepare(camera_id: int, body: ArchiveClip, request: Request):
        cameras, viewing, service = objects(request)
        camera = cameras.camera(camera_id)
        clip = await find_clip(camera, body, cameras, service)
        item = viewing.asset(camera, "archive", clip=clip)
        return {"id": item.id, "status": item.status}

    @router.post("/archive/{camera_id}/export", status_code=202)
    async def archive_export(camera_id: int, body: ArchiveExport, request: Request):
        cameras, viewing, _ = objects(request)
        item = viewing.export(cameras.camera(camera_id), body)
        return {"id": item.id, "status": item.status}

    @router.post("/archive/{camera_id}/send", status_code=202)
    async def archive_send(camera_id: int, body: ArchiveClip, request: Request):
        cameras, _, service = objects(request)
        camera = cameras.camera(camera_id)
        generation = service.cloud.generation
        await service.alarms.observe(camera)
        if generation != service.cloud.generation:
            raise BridgeError("account_changed")
        clip = await find_clip(camera, body, cameras, service, annotate=True)
        job = service.db.manual_job(
            camera_id,
            int(clip.start.timestamp()),
            int(clip.end.timestamp()),
            clip.video_type,
            int(time.time()),
        )
        if job is None:
            raise HTTPException(409, "archive_already_delivered")
        service.work_wake.set()
        return job

    @router.post("/live/{camera_id}", status_code=202)
    async def start_live(camera_id: int, body: LiveInput, request: Request):
        cameras, viewing, _ = objects(request)
        await viewing.sweep()
        item, lease = viewing.start_live(cameras.camera(camera_id), body.resolution)
        return {"id": item.id, "lease": lease, **viewing.live_status(item)}

    @router.post("/live/view/{key}/keep")
    async def live_keep(key: Token, body: Lease, request: Request):
        _, viewing, _ = objects(request)
        item = viewing.live.get(key)
        if not item or not viewing.valid(item) or item.viewers.get(body.lease, 0) <= time.monotonic():
            raise HTTPException(404, "view_expired")
        item.viewers[body.lease] = time.monotonic() + LIVE_LEASE
        return viewing.live_status(item)

    @router.post("/live/view/{key}/stop")
    async def live_stop(key: Token, body: Lease, request: Request):
        _, viewing, _ = objects(request)
        item = viewing.live.get(key)
        if item and body.lease in item.viewers:
            item.viewers.pop(body.lease)
            if not item.viewers:
                await viewing.remove_live(item)
        return {"ok": True}

    @router.get("/live/view/{key}/{filename}")
    async def live_file(key: Token, filename: str, request: Request):
        _, viewing, _ = objects(request)
        item = viewing.live.get(key)
        if not item or not viewing.valid(item) or not FILE_NAME.fullmatch(filename):
            raise HTTPException(404, "view_expired")
        path = item.path / filename
        if not path.is_file():
            raise HTTPException(404, "view_expired")
        content_type = {
            ".m3u8": "application/vnd.apple.mpegurl",
            ".m4s": "video/iso.segment",
            ".mp4": "video/mp4",
        }
        return FileResponse(path, media_type=content_type[path.suffix])

    @router.post("/live/{camera_id}/snapshot", status_code=202)
    async def snapshot(camera_id: int, request: Request):
        cameras, viewing, _ = objects(request)
        item = viewing.asset(cameras.camera(camera_id), "snapshot")
        return {"id": item.id, "status": item.status}

    @router.post("/live/{camera_id}/capture", status_code=202)
    async def capture(camera_id: int, body: Capture, request: Request):
        cameras, viewing, _ = objects(request)
        item = viewing.asset(
            cameras.camera(camera_id), "capture", seconds=body.seconds, resolution=body.resolution
        )
        return {"id": item.id, "status": item.status}

    @router.get("/viewing/assets/{key}")
    async def asset_status(key: Token, request: Request):
        _, viewing, _ = objects(request)
        item = viewing.assets.get(key)
        if not item or not viewing.valid(item):
            raise HTTPException(404, "view_expired")
        result = {"status": item.status, "error": item.error, "kind": item.key[0]}
        if item.export:
            if item.status == "preparing":
                item.expires = time.monotonic() + EXPORT_LEASE
            result.update(item.export.status(item.path, item.status), filename=item.filename)
        return result

    @router.delete("/viewing/assets/{key}")
    async def asset_cancel(key: Token, request: Request):
        _, viewing, _ = objects(request)
        item = viewing.assets.get(key)
        if item and (item.export or item.status != "ready"):
            await viewing.remove_asset(item)
        return {"ok": True}

    @router.get("/viewing/assets/{key}/file")
    async def asset_file(key: Token, request: Request, download: bool = False):
        _, viewing, _ = objects(request)
        item = viewing.assets.get(key)
        if not item or not viewing.valid(item) or item.status != "ready" or not item.file:
            raise HTTPException(404, "view_expired")
        path = item.path / item.file
        if not path.is_file():
            raise HTTPException(404, "view_expired")
        item.expires = time.monotonic() + ASSET_TTL
        photo = item.file.endswith(".jpg")
        zip_archive = item.file.endswith(".zip")
        return FileResponse(
            path,
            media_type="application/zip" if zip_archive else "image/jpeg" if photo else "video/mp4",
            filename=item.filename or ("snapshot.jpg" if photo else "recording.mp4"),
            content_disposition_type="attachment" if download or item.export else "inline",
        )

    return router
