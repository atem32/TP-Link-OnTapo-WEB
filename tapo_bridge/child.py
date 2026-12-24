"""A resource-bounded OnTapo playback process. Session data is provided on stdin."""

import asyncio
import errno
import json
import mmap
import resource
import sys

import httpx
from ontapo import Clip, OnTapo, RelayError, Unauthorized
from ontapo.tsdemux import extract_g711_audio


async def run(request):
    limit = request["limit"]
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    async with OnTapo.from_dict(request["session"]) as session:
        try:
            clip = Clip.from_unix(*request["clip"])
            device = session.device(request["device_id"])
            written = await device.download(clip, request["path"], retries=0)
            return "ok" if written else "relay_empty"
        except Unauthorized:
            return "unauthorized"
        except RelayError as exc:
            return "relay_busy" if "-52405" in str(exc) else "relay_failed"
        except httpx.HTTPError:
            return "cloud_network"
        except OSError as exc:
            return "disk_limit" if exc.errno in {errno.EFBIG, errno.ENOSPC} else "relay_failed"
        except Exception:
            return "relay_failed"


def unpack_audio(source, destination, limit):
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
    with open(source, "rb") as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as media:
        audio, encoding, sample_rate = extract_g711_audio(media)
    if audio:
        with open(destination, "wb") as file:
            file.write(audio)
        return f"{encoding} {sample_rate}"
    return "none"


if __name__ == "__main__":
    try:
        if len(sys.argv) > 1 and sys.argv[1] == "audio":
            result = unpack_audio(sys.argv[2], sys.argv[3], int(sys.argv[4]))
        else:
            result = asyncio.run(run(json.load(sys.stdin)))
    except Exception:
        result = "relay_failed"
    print(result)
