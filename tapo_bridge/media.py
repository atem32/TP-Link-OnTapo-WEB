import asyncio
import json
import math
import os
import shutil
import sys
from contextlib import suppress
from pathlib import Path

from .config import MIB
from .errors import BridgeError
from .process import run_process

TOOLS = ("ffmpeg", "ffprobe", "prlimit")


class Media:
    def __init__(self, path: Path):
        self.path = path
        self.disk_lock = asyncio.Lock()
        # Live streams run concurrently with the serial recording/export
        # writer. Reserve their worst-case rolling-file space before starting.
        self.live_reservations: dict[Path, int] = {}

    def available(self):
        return all(shutil.which(tool) for tool in TOOLS)

    def usage(self, *, except_dirs=()):
        size = 0
        for path in self.path.glob("*/*"):
            if path.parent in except_dirs:
                continue
            with suppress(FileNotFoundError):
                if path.is_file():
                    size += path.stat().st_size
        return size

    @staticmethod
    def directory_usage(directory):
        size = 0
        for path in directory.iterdir():
            with suppress(FileNotFoundError):
                if path.is_file():
                    size += path.stat().st_size
        return size

    def budget(self, settings, *, own=None):
        free = shutil.disk_usage(self.path).free
        # Use full reservations, not their measured unspent balances; rolling
        # segment deletion/writing can race filesystem accounting. For the
        # spool quota exclude the reserved directories. For physical free
        # space retain the full reservation as a conservative margin.
        others = {
            directory: limit for directory, limit in self.live_reservations.items() if directory != own
        }
        reserved = sum(others.values())
        return (
            min(
                settings.spool_mib * MIB - self.usage(except_dirs=others),
                free - settings.reserve_mib * MIB,
            )
            - reserved
        )

    def reserve_live(self, directory, settings):
        # Caller holds disk_lock, preventing a concurrent recording from
        # allocating space based on the old budget. HLS keeps five listed
        # segments + two old segments, an in-progress segment, init, playlist,
        # and a temporary playlist. Reserve twelve file limits conservatively.
        file_limit = min(12 * MIB, self.budget(settings) // 12)
        if file_limit < 8 * MIB:
            raise BridgeError("disk_limit")
        self.live_reservations[directory] = 12 * file_limit
        return file_limit

    def stage(self, job_id):
        return self.path / f"{job_id}.work"

    def ready(self, job_id):
        return self.path / str(job_id)

    def clean(self, job_id):
        shutil.rmtree(self.ready(job_id), ignore_errors=True)

    def sync_ready(self, stage, ready):
        for file in stage.iterdir():
            with file.open("rb") as handle:
                os.fsync(handle.fileno())
        for directory in (stage, self.path):
            fd = os.open(directory, os.O_DIRECTORY)
            try:
                if directory == self.path:
                    stage.rename(ready)
                os.fsync(fd)
            finally:
                os.close(fd)

    async def probe(self, path):
        output = await run_process(
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-f",
            "mpegts" if path.suffix == ".ts" else "mov",
            "-show_entries",
            "format=duration:stream=codec_type,codec_name,duration",
            "-of",
            "json",
            str(path),
            deadline=45,
            capture=True,
            error="media_invalid",
        )
        try:
            result = json.loads(output)
            streams = result["streams"]
            video = next(stream for stream in streams if stream["codec_type"] == "video")
            stream_duration = video.get("duration")
            duration = float(
                stream_duration if stream_duration not in {None, "N/A"} else result["format"]["duration"]
            )
            if not math.isfinite(duration) or duration <= 0:
                raise ValueError
            return (
                video["codec_name"],
                duration,
                [s["codec_name"] for s in streams if s["codec_type"] == "audio"],
            )
        except (ValueError, KeyError, TypeError, StopIteration):
            raise BridgeError("media_invalid") from None

    async def ffmpeg(self, limit, *args, deadline=600):
        if limit < MIB:
            raise BridgeError("disk_limit")
        await run_process(
            "prlimit",
            f"--fsize={limit}:{limit}",
            "--",
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-filter_threads",
            "1",
            "-filter_complex_threads",
            "1",
            "-y",
            *map(str, args),
            deadline=deadline,
        )

    @staticmethod
    def verify_duration(got, expected):
        # The relay can stop at a GOP boundary. Reject large shortfalls and
        # tolerate at most two seconds (less for short clips).
        tolerance = min(2, max(0.35, expected * 0.1))
        if got + tolerance < expected:
            raise BridgeError("incomplete_clip")
        if got > expected + 3:
            raise BridgeError("media_invalid")

    async def audio_layout(self, raw, pcm, settings, *, own=None):
        budget = self.budget(settings) if own is None else self.budget(settings, own=own)
        if budget < MIB:
            raise BridgeError("disk_limit")
        output = await run_process(
            sys.executable,
            "-m",
            "tapo_bridge.child",
            "audio",
            str(raw),
            str(pcm),
            str(max(MIB, min(raw.stat().st_size, budget // 3))),
            deadline=300,
            capture=True,
        )
        encoding = output.decode().strip()
        if encoding in {"alaw 8000", "mulaw 16000", "none"}:
            return encoding
        raise BridgeError("media_invalid")

    async def materialize(
        self, stage, produce, settings, *, expected=None, compatible=False, source_limit=None
    ):
        limit = self.budget(settings) // 2
        if source_limit:
            limit = min(limit, source_limit)
        if limit < 8 * MIB:
            raise BridgeError("disk_limit")
        raw, pcm, master = (stage / filename for filename in ("clip.ts", "clip.g711", "master.mp4"))
        await produce(raw, limit)
        video, duration, audio = await self.probe(raw)
        if expected is not None:
            tolerance = min(2, max(0.35, expected * 0.1))
            if duration + tolerance < expected:
                raise BridgeError("incomplete_clip")
        audio_input = []
        audio_mapping = ["-map", "0:a:0?"]
        if not audio:
            encoding = await self.audio_layout(raw, pcm, settings)
            if encoding != "none":
                kind, rate = encoding.split()
                audio_input = ["-f", kind, "-ar", rate, "-ac", "1", "-i", pcm]
                audio_mapping = ["-map", "1:a:0"]
        passthrough = {"h264"} if compatible else {"h264", "hevc", "mpeg4", "av1"}
        video_codec = (
            ["-c:v", "copy"]
            if video in passthrough
            else [
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-threads",
                "1",
                "-pix_fmt",
                "yuv420p",
            ]
        )
        if video == "hevc" and video in passthrough:
            video_codec += ["-tag:v", "hvc1"]
        await self.ffmpeg(
            self.budget(settings),
            "-protocol_whitelist",
            "file",
            "-f",
            "mpegts",
            "-threads",
            "1",
            "-i",
            raw,
            *audio_input,
            "-map",
            "0:v:0",
            *audio_mapping,
            *video_codec,
            "-c:a",
            "copy" if audio and audio[0] == "aac" else "aac",
            "-movflags",
            "+faststart",
            *([] if expected is None else ["-t", str(expected)]),
            master,
            deadline=max(600, min(7200, duration * 2)),
        )
        raw.unlink()
        pcm.unlink(missing_ok=True)
        _, actual, _ = await self.probe(master)
        if expected is not None:
            self.verify_duration(actual, expected)
        return master, actual

    async def from_archive(self, stage, cloud, camera, clip, settings, *, compatible=False):
        job = {
            **camera,
            "start": int(clip.start.timestamp()),
            "end": int(clip.end.timestamp()),
            "video_type": clip.video_type,
        }

        async def produce(path, limit):
            await cloud.download(job, path, limit)

        return await self.materialize(
            stage, produce, settings, expected=job["end"] - job["start"], compatible=compatible
        )

    async def prepare(self, job, cloud, settings):
        async with self.disk_lock:
            job_id = job["id"]
            stage, ready = self.stage(job_id), self.ready(job_id)
            shutil.rmtree(stage, ignore_errors=True)
            self.clean(job_id)
            stage.mkdir(mode=0o700)
            try:

                async def fetch(path, limit):
                    await cloud.download(job, path, limit)

                master, duration = await self.materialize(
                    stage,
                    fetch,
                    settings,
                    expected=job["end"] - job["start"],
                )
                parts = await self.split(master, duration, settings)
                sizes = [part.stat().st_size for part in parts]
                self.sync_ready(stage, ready)
                return sizes
            finally:
                shutil.rmtree(stage, ignore_errors=True)

    async def split(self, master, duration, settings):
        size = master.stat().st_size
        maximum = settings.telegram_bytes
        if size <= maximum:
            target = master.with_name("part-001.mp4")
            master.rename(target)
            return [target]
        budget = self.budget(settings)
        if budget < size + max(MIB, size // 5):
            raise BridgeError("disk_limit")
        target_seconds = duration * maximum / size * 0.74
        for _ in range(6):
            if target_seconds < 0.25 or duration / target_seconds > 150:
                break
            await self.ffmpeg(
                min(budget, size + size // 5 + MIB),
                "-protocol_whitelist",
                "file",
                "-f",
                "mov",
                "-i",
                master,
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-c",
                "copy",
                "-f",
                "segment",
                "-segment_time",
                f"{target_seconds:.3f}",
                "-segment_start_number",
                "1",
                "-reset_timestamps",
                "1",
                "-segment_format_options",
                "movflags=+faststart",
                master.with_name("part-%03d.mp4"),
            )
            files = sorted(master.parent.glob("part-*.mp4"))
            if len(files) > 1 and all(0 < part.stat().st_size <= maximum for part in files):
                master.unlink()
                return files
            for part in files:
                part.unlink()
            target_seconds *= 0.58
        raise BridgeError("telegram_oversize", permanent=True, size=size)
