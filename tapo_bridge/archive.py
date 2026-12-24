import asyncio
import time
from datetime import UTC, date, datetime, timedelta
from zipfile import ZIP_STORED, ZipInfo

from pydantic import Field, model_validator

from .config import Input
from .errors import BridgeError

RANGE_DAYS = 62
SELECTION_LIMIT = 200
EXPORT_LIMIT = 20_000
EXPORT_LEASE = 180


class ArchiveClip(Input):
    day: date
    start: int = Field(ge=0, le=253402300799)
    end: int | None = Field(None, ge=0, le=253402300799)


class ArchiveExport(Input):
    clips: list[ArchiveClip] | None = Field(None, min_length=1, max_length=SELECTION_LIMIT)
    first: date | None = None
    last: date | None = None

    @model_validator(mode="after")
    def selection(self):
        latest = date.today() + timedelta(days=2)
        if self.clips is not None:
            if (
                self.first
                or self.last
                or any(
                    item.day > latest or item.end is None or item.end <= item.start
                    for item in self.clips
                )
            ):
                raise ValueError("archive_selection")
        elif (
            not (self.first and self.last and self.first <= self.last <= latest)
            or (self.last - self.first).days >= RANGE_DAYS
        ):
            raise ValueError("archive_range")
        return self


async def recording_days(cameras, camera, first, last):
    keys = await cameras.dates(camera, first.strftime("%Y%m%d"), last.strftime("%Y%m%d"))
    result = set()
    for value in keys:
        try:
            day = datetime.strptime(value, "%Y%m%d").date()
        except (TypeError, ValueError):
            continue
        if first <= day <= last:
            result.add(day)
    return sorted(result)


def check_clip(clip, selection, settled):
    if not clip or (selection.end is not None and int(clip.end.timestamp()) != selection.end):
        raise BridgeError("archive_clip_changed")
    if clip.end.timestamp() > settled:
        raise BridgeError("archive_clip_growing")
    return clip


def recording_filename(clip):
    return clip.start.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ.mp4")


class ExportProgress:
    def __init__(self):
        self.phase = "listing"
        self.total = self.done = self.skipped = self.size = 0

    def status(self, path, status):
        current = 0
        if status == "preparing" and self.phase == "downloading":
            for name in ("clip.ts", "master.mp4"):
                try:
                    current = max(current, (path / name).stat().st_size)
                except FileNotFoundError:
                    pass
        return {
            "phase": self.phase,
            "total": self.total,
            "done": self.done,
            "skipped": self.skipped,
            "size": self.size,
            "current_bytes": current,
        }

    async def resolve(self, request, cameras, camera, settings):
        selected = {}
        if request.clips is not None:
            for item in request.clips:
                selected.setdefault(item.day, []).append(item)
            days = sorted(selected)
        elif request.first == request.last:
            days = [request.first]
        else:
            days = await self.range_days(request, cameras, camera)
        settled = time.time() - settings.settle_seconds
        results = {}
        growing = set()
        for day in days:
            clips = await cameras.day(camera, day.isoformat())
            if request.clips is not None:
                by_start = {int(clip.start.timestamp()): clip for clip in clips}
                clips = [check_clip(by_start.get(item.start), item, settled) for item in selected[day]]
            for clip in clips:
                if clip.end.timestamp() > settled:
                    growing.add(clip.start)
                    continue
                previous = results.get(clip.start)
                if previous is None or clip.end > previous[1].end:
                    results[clip.start] = (day, clip)
                if len(results) > EXPORT_LIMIT:
                    raise BridgeError("archive_export_limit")
        self.skipped = len(growing - results.keys())
        self.total = len(results)
        if not results:
            raise BridgeError("archive_export_empty")
        return [results[start] for start in sorted(results)]

    @staticmethod
    async def range_days(request, cameras, camera):
        days = set(await recording_days(cameras, camera, request.first, request.last))
        now = time.time()
        if request.last >= datetime.fromtimestamp(now, UTC).date() - timedelta(days=2):
            try:
                zone = await cameras.service.camera_zone(camera, now)
            except BridgeError:
                return sorted(days)
            today = datetime.fromtimestamp(now, zone).date()
            # The calendar index can lag behind the current playback list.
            days.update(
                day for day in (today - timedelta(days=1), today) if request.first <= day <= request.last
            )
        return sorted(days)


async def append_mp4(archive, path, filename, size, budget):
    # Allow for local headers, ZIP64 records and the central directory.
    overhead = (len(archive.filelist) + 1) * 512 + 128
    if size + overhead > budget:
        raise BridgeError("disk_limit")
    entry = ZipInfo(filename)
    entry.file_size = size
    entry.compress_type = ZIP_STORED
    with path.open("rb") as source, archive.open(entry, "w", force_zip64=True) as target:
        while chunk := source.read(1024 * 1024):
            target.write(chunk)
            await asyncio.sleep(0)
