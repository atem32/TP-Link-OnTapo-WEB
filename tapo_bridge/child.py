"""A resource-bounded OnTapo playback process. Session data is provided on stdin."""

import asyncio
import errno
import json
import os
import resource
import sys

import httpx
from ontapo import Clip, OnTapo, RelayError, Unauthorized

from .transport import PrivateAudio


async def run(request):
    limit = request["limit"]
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    async with OnTapo.from_dict(request["session"]) as session:
        try:
            device = session.device(request["device_id"])
            operation = request.get("operation")
            if operation == "preview":
                written = await device.live_preview(
                    request["path"],
                    request["seconds"],
                    resolution=request["resolution"],
                )
            elif operation == "snapshot":
                written = await device.snapshot(request["path"], seconds=request["seconds"])
            else:
                written = await device.download(
                    Clip.from_unix(*request["clip"]), request["path"], retries=0
                )
            return "ok" if written else "relay_empty"
        except Unauthorized:
            return "unauthorized"
        except RelayError as exc:
            reason = str(exc)
            if "-52405" in reason:
                return "relay_busy"
            if "http 403" in reason.lower():
                return "cloud_permission"
            return "relay_failed"
        except httpx.HTTPError:
            return "cloud_network"
        except OSError as exc:
            return "disk_limit" if exc.errno in {errno.EFBIG, errno.ENOSPC} else "relay_failed"
        except Exception:
            return "relay_failed"


def unpack_audio(source, destination, limit):
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    decoder = PrivateAudio()
    encoding = "none"
    with open(source, "rb") as file, open(destination, "wb") as output:
        while chunk := file.read(188 * 512):
            audio, kind, rate = decoder.feed(chunk)
            if audio:
                output.write(audio)
                encoding = f"{kind} {rate}"
    return encoding


async def tee_audio(source, video_fd, audio_fd):
    decoder = PrivateAudio()
    video_queue, audio_queue = asyncio.Queue(16), asyncio.Queue(128)

    async def writer(fd, queue):
        with os.fdopen(fd, "wb", buffering=0) as output:
            while (chunk := await queue.get()) is not None:

                def write_all():
                    remaining = memoryview(chunk)
                    while remaining:
                        remaining = remaining[output.write(remaining) :]

                await asyncio.to_thread(write_all)

    async def reader():
        with await asyncio.to_thread(open, source, "rb", 0) as file:
            while chunk := await asyncio.to_thread(file.read, 188 * 256):
                await video_queue.put(chunk)
                audio, _, _ = decoder.feed(chunk)
                if audio:
                    await audio_queue.put(audio)
        await video_queue.put(None)
        await audio_queue.put(None)

    async with asyncio.TaskGroup() as group:
        group.create_task(reader())
        group.create_task(writer(video_fd, video_queue))
        group.create_task(writer(audio_fd, audio_queue))
    return "ok"


if __name__ == "__main__":
    try:
        if len(sys.argv) > 1 and sys.argv[1] == "audio":
            result = unpack_audio(sys.argv[2], sys.argv[3], int(sys.argv[4]))
        elif len(sys.argv) > 1 and sys.argv[1] == "tee":
            result = asyncio.run(tee_audio(sys.argv[2], int(sys.argv[3]), int(sys.argv[4])))
        else:
            result = asyncio.run(run(json.load(sys.stdin)))
    except Exception:
        result = "relay_failed"
    print(result)
