import asyncio
import os
import re
import secrets
import shutil
import sys
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile

from .archive import EXPORT_LEASE, ExportProgress, append_mp4, recording_filename
from .cameras import capability_error
from .config import MIB, private_dir
from .errors import BridgeError

LIVE_SECONDS = 240
LIVE_LEASE = 28
ASSET_TTL = 900
FILE_NAME = re.compile(r"(?:index\.m3u8|init\.mp4|segment-[0-9]{6}\.m4s)")
LIVE_MAX = 3
LIVE_VIEWER_MAX = 32
ASSET_MAX = 3


@dataclass
class Asset:
    id: str
    camera: int
    generation: int
    key: tuple
    path: Path
    expires: float
    task: asyncio.Task | None = None
    status: str = "preparing"
    error: str | None = None
    file: str | None = None
    filename: str | None = None
    export: ExportProgress | None = None


@dataclass
class Live:
    id: str
    camera: int
    generation: int
    resolution: str
    path: Path
    viewers: dict = field(default_factory=dict)
    task: asyncio.Task | None = None
    error: str | None = None
    audio: bool = False


class Viewing:
    def __init__(self, service, cameras):
        self.service = service
        self.media = service.media
        self.cloud = service.cloud
        self.cameras = cameras
        self.assets = {}
        self.live = {}
        self.initialized = False

    def reset_files(self):
        active = {item.path for item in [*self.assets.values(), *self.live.values()]}
        for path in self.media.path.iterdir():
            if path.name.startswith(("view-", "asset-")) and path not in active:
                shutil.rmtree(path, ignore_errors=True)
        self.initialized = True

    def valid(self, item):
        camera = self.service.db.camera(item.camera)
        return bool(
            camera
            and camera["present"]
            and item.generation == self.cloud.generation
            and self.cloud.usable
        )

    async def close(self):
        items = [*self.assets.values(), *self.live.values()]
        for item in items:
            item.task.cancel()
        await asyncio.gather(*(item.task for item in items), return_exceptions=True)
        for item in items:
            shutil.rmtree(item.path, ignore_errors=True)
        self.assets.clear()
        self.live.clear()

    async def sweep(self):
        now = time.monotonic()
        for item in list(self.assets.values()):
            if item.expires <= now or not self.valid(item):
                await self.remove_asset(item)
        for item in list(self.live.values()):
            item.viewers = {lease: expires for lease, expires in item.viewers.items() if expires > now}
            if not item.viewers or not self.valid(item):
                await self.remove_live(item)

    async def run(self):
        while True:
            if not self.initialized and not (
                self.service.maintenance and self.service.maintenance.exists()
            ):
                self.reset_files()
            await self.sweep()
            await asyncio.sleep(4)

    def asset(self, camera, kind, *, clip=None, seconds=10, resolution="HD"):
        selection = (kind, clip.start, clip.end) if clip else (kind, secrets.token_hex(4))
        for item in self.assets.values():
            if (
                item.camera == camera["id"]
                and item.key == selection
                and item.status != "failed"
                and self.valid(item)
            ):
                item.expires = time.monotonic() + ASSET_TTL
                return item
        item = self.new_asset(camera, selection)
        item.task = asyncio.create_task(
            self.prepare_asset(item, camera, kind, clip, seconds, resolution)
        )
        return item

    def new_asset(self, camera, selection, lease=ASSET_TTL):
        if (
            sum(item.status == "preparing" for item in self.assets.values()) >= ASSET_MAX
            or len(self.assets) >= 24
        ):
            raise BridgeError("viewing_busy")
        key = secrets.token_hex(16)
        stage = private_dir(self.media.path / f"asset-{key}")
        item = Asset(
            key, camera["id"], self.cloud.generation, selection, stage, time.monotonic() + lease
        )
        self.assets[key] = item
        return item

    def export(self, camera, request):
        if any(
            item.export and item.camera == camera["id"] and item.status == "preparing"
            for item in self.assets.values()
        ):
            raise BridgeError("archive_export_busy")
        item = self.new_asset(camera, ("export",), EXPORT_LEASE)
        item.export = ExportProgress()
        item.task = asyncio.create_task(self.prepare_export(item, camera, request))
        return item

    async def prepare_export(self, item, camera, request):
        settings = self.service.db.settings()
        progress = item.export
        try:
            if not self.valid(item):
                raise BridgeError("account_changed")
            clips = await progress.resolve(request, self.cameras, camera, settings)
            progress.phase = "downloading"
            if len(clips) == 1:
                _, clip = clips[0]
                async with self.media.disk_lock:
                    path, progress.size = await self.export_clip(item, camera, clip, settings)
                item.file = path.name
                item.filename = recording_filename(clip)
                progress.done = 1
            else:
                await self.export_zip(item, camera, clips, settings)
            progress.phase = "ready"
            self.asset_ready(item)
        except (BridgeError, OSError) as exc:
            self.asset_failed(item, exc)
        finally:
            if item.status != "ready":
                shutil.rmtree(item.path, ignore_errors=True)

    async def export_clip(self, item, camera, clip, settings):
        if not self.valid(item):
            raise BridgeError("account_changed")
        path, _ = await self.media.from_archive(item.path, self.cloud, camera, clip, settings)
        return path, path.stat().st_size

    async def export_zip(self, item, camera, clips, settings):
        target = item.path / "archive.zip"
        progress = item.export
        with ZipFile(target, "x", compression=ZIP_STORED, allowZip64=True) as archive:
            for day, clip in clips:
                async with self.media.disk_lock:
                    progress.phase = "downloading"
                    path, size = await self.export_clip(item, camera, clip, settings)
                    progress.phase = "packing"
                    await append_mp4(
                        archive,
                        path,
                        f"{day}/{recording_filename(clip)}",
                        size,
                        self.media.budget(settings),
                    )
                    path.unlink()
                    progress.done += 1
                    progress.size = target.stat().st_size
        item.file = target.name
        item.filename = f"tapo-{clips[0][0]}-{clips[-1][0]}.zip"
        progress.size = target.stat().st_size

    def asset_ready(self, item):
        item.status = "ready"
        item.expires = time.monotonic() + ASSET_TTL

    def asset_failed(self, item, exc):
        item.status = "failed"
        item.error = exc.code if isinstance(exc, BridgeError) else "media_failed"
        self.service.db.event("WARNING", item.error, item.camera)

    async def prepare_asset(self, item, camera, kind, clip, seconds, resolution):
        settings = self.service.db.settings()
        try:
            async with self.media.disk_lock:
                if not self.valid(item):
                    raise BridgeError("account_changed")
                if kind == "snapshot":
                    # The upstream snapshot helper writes its intermediate TS
                    # to the system temporary directory (outside our spool
                    # budget) and spawns an untracked ffmpeg. Keep both files
                    # in the reserved spool and invoke our bounded converter.
                    limit = min(32 * MIB, self.media.budget(settings) // 2)
                    if limit < 8 * MIB:
                        raise BridgeError("disk_limit")
                    raw = item.path / "snapshot.ts"
                    await self.cloud.preview(camera, raw, seconds=4, resolution="HD", limit=limit)
                    await self.media.ffmpeg(
                        min(limit, self.media.budget(settings)),
                        "-protocol_whitelist",
                        "file",
                        "-f",
                        "mpegts",
                        "-threads",
                        "1",
                        "-i",
                        raw,
                        "-frames:v",
                        "1",
                        "-threads",
                        "1",
                        "-q:v",
                        "3",
                        item.path / "snapshot.jpg",
                        deadline=45,
                    )
                    raw.unlink()
                    item.file = "snapshot.jpg"
                elif kind == "archive":
                    path, _ = await self.media.from_archive(
                        item.path, self.cloud, camera, clip, settings, compatible=True
                    )
                    item.file = path.name
                else:

                    async def produce(path, limit):
                        await self.cloud.preview(
                            camera, path, seconds=seconds, resolution=resolution, limit=limit
                        )

                    path, _ = await self.media.materialize(
                        item.path, produce, settings, compatible=True, source_limit=96 * MIB
                    )
                    item.file = path.name
            self.asset_ready(item)
        except (BridgeError, OSError) as exc:
            self.asset_failed(item, exc)
        finally:
            if item.status != "ready":
                shutil.rmtree(item.path, ignore_errors=True)

    async def remove_asset(self, item):
        self.assets.pop(item.id, None)
        item.task.cancel()
        await asyncio.gather(item.task, return_exceptions=True)
        shutil.rmtree(item.path, ignore_errors=True)

    def start_live(self, camera, resolution):
        item = next(
            (
                view
                for view in self.live.values()
                if view.camera == camera["id"] and self.valid(view) and not view.task.done()
            ),
            None,
        )
        if item and item.resolution != resolution:
            raise BridgeError("live_profile_busy")
        if not item:
            if len(self.live) >= LIVE_MAX:
                raise BridgeError("viewing_busy")
            key = secrets.token_hex(16)
            item = Live(
                key,
                camera["id"],
                self.cloud.generation,
                resolution,
                private_dir(self.media.path / f"view-{key}"),
            )
            self.live[key] = item
            item.task = asyncio.create_task(self.run_live(item, camera))
        now = time.monotonic()
        item.viewers = {lease: expiry for lease, expiry in item.viewers.items() if expiry > now}
        if len(item.viewers) >= LIVE_VIEWER_MAX:
            raise BridgeError("viewing_busy")
        lease = secrets.token_hex(16)
        item.viewers[lease] = now + LIVE_LEASE
        return item, lease

    async def remove_live(self, item):
        self.live.pop(item.id, None)
        item.task.cancel()
        await asyncio.gather(item.task, return_exceptions=True)
        shutil.rmtree(item.path, ignore_errors=True)

    def live_status(self, item):
        if item.error:
            return {"status": "failed", "error": item.error, "audio": item.audio}
        if item.task.done():
            return {"status": "expired", "audio": item.audio}
        return {
            "status": "ready" if (item.path / "index.m3u8").is_file() else "preparing",
            "audio": item.audio,
        }

    async def run_live(self, item, camera):
        settings = self.service.db.settings()
        sample = item.path / "probe.ts"
        pcm = item.path / "probe.g711"
        try:
            async with self.media.disk_lock:
                if not self.valid(item):
                    raise BridgeError("account_changed")
                file_limit = self.media.reserve_live(item.path, settings)
            await self.cloud.preview(
                camera, sample, seconds=4, resolution=item.resolution, limit=file_limit
            )
            video, _, audio = await self.media.probe(sample)
            encoding = (
                "none" if audio else await self.media.audio_layout(sample, pcm, settings, own=item.path)
            )
            sample.unlink()
            pcm.unlink(missing_ok=True)
            item.audio = bool(audio or encoding != "none")
            self.cameras.record(item.camera, "live", {"state": "working", "at": int(time.time())})
            await self.live_pipeline(item, camera, video, audio, encoding, file_limit)
        except (BridgeError, OSError) as exc:
            item.error = exc.code if isinstance(exc, BridgeError) else "media_failed"
            if self.valid(item):
                self.cameras.record(item.camera, "live", capability_error(BridgeError(item.error)))
                self.service.db.event("WARNING", item.error, item.camera)
        finally:
            self.media.live_reservations.pop(item.path, None)
            sample.unlink(missing_ok=True)
            pcm.unlink(missing_ok=True)

    async def live_pipeline(self, item, camera, video, audio, encoding, file_limit):
        source = item.path / "stream.pipe"
        os.mkfifo(source, mode=0o600)
        descriptors = []
        children = []
        tasks = []
        try:
            inputs = ["-f", "mpegts", "-threads", "1", "-i", str(source)]
            mapper = ["-map", "0:a:0?"]
            read_fds = ()
            if encoding != "none":
                kind, rate = encoding.split()
                video_read, video_write = os.pipe()
                descriptors.extend((video_read, video_write))
                audio_read, audio_write = os.pipe()
                descriptors.extend((audio_read, audio_write))
                read_fds = (video_read, audio_read)
                inputs = [
                    "-f",
                    "mpegts",
                    "-threads",
                    "1",
                    "-i",
                    f"pipe:{video_read}",
                    "-f",
                    kind,
                    "-ar",
                    rate,
                    "-ac",
                    "1",
                    "-i",
                    f"pipe:{audio_read}",
                ]
                mapper = ["-map", "1:a:0"]
                tee = await launch(
                    sys.executable,
                    "-m",
                    "tapo_bridge.child",
                    "tee",
                    str(source),
                    str(video_write),
                    str(audio_write),
                    pass_fds=(video_write, audio_write),
                )
                children.append(tee)
            codec = (
                ["-c:v", "copy"]
                if video == "h264"
                else [
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-threads",
                    "1",
                    "-tune",
                    "zerolatency",
                    "-pix_fmt",
                    "yuv420p",
                    "-force_key_frames",
                    "expr:gte(t,n_forced*2)",
                ]
            )
            muxer = await launch(
                "prlimit",
                f"--fsize={file_limit}:{file_limit}",
                "--",
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-filter_threads",
                "1",
                "-filter_complex_threads",
                "1",
                "-protocol_whitelist",
                "pipe,file",
                "-analyzeduration",
                "2000000",
                "-probesize",
                "750000",
                *inputs,
                "-map",
                "0:v:0",
                *mapper,
                *codec,
                "-c:a",
                "copy" if audio and audio[0] == "aac" else "aac",
                "-f",
                "hls",
                "-hls_segment_type",
                "fmp4",
                "-hls_fmp4_init_filename",
                "init.mp4",
                "-hls_time",
                "2",
                "-hls_list_size",
                "5",
                "-hls_delete_threshold",
                "2",
                "-hls_flags",
                "delete_segments+temp_file+omit_endlist+independent_segments",
                "-hls_segment_filename",
                str(item.path / "segment-%06d.m4s"),
                str(item.path / "index.m3u8"),
                pass_fds=read_fds,
            )
            children.append(muxer)
            for fd in descriptors:
                os.close(fd)
            descriptors.clear()
            producer = asyncio.create_task(
                self.cloud.preview(
                    camera,
                    source,
                    seconds=LIVE_SECONDS,
                    resolution=item.resolution,
                    limit=file_limit,
                )
            )
            encoded = asyncio.create_task(muxer.wait())

            async def monitor_spool():
                while True:
                    if self.media.directory_usage(item.path) > self.media.live_reservations[item.path]:
                        raise BridgeError("disk_limit")
                    await asyncio.sleep(0.5)

            guard = asyncio.create_task(monitor_spool())
            tasks.extend((producer, encoded, guard))
            startup_deadline = time.monotonic() + 30
            while not (item.path / "index.m3u8").is_file() and not any(task.done() for task in tasks):
                if time.monotonic() > startup_deadline:
                    raise BridgeError("operation_timeout")
                await asyncio.sleep(0.25)
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if guard in done:
                guard.result()
            if producer in done:
                producer.result()
                with suppress(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(encoded), timeout=3)
            elif muxer.returncode or not (item.path / "index.m3u8").is_file():
                raise BridgeError("relay_failed")
        finally:
            for fd in descriptors:
                os.close(fd)
            for task in tasks:
                task.cancel()
            for proc in children:
                with suppress(ProcessLookupError):
                    proc.kill()
            await asyncio.gather(*tasks, *(proc.wait() for proc in children), return_exceptions=True)
            source.unlink(missing_ok=True)


async def launch(*args, pass_fds=()):
    return await asyncio.create_subprocess_exec(
        *args,
        pass_fds=pass_fds,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
