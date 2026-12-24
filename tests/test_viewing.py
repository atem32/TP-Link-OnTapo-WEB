import asyncio
import shutil
import stat
import time

import pytest
from ontapo import Camera, Clip

from tapo_bridge.cameras import Cameras
from tapo_bridge.config import private_dir
from tapo_bridge.errors import BridgeError
from tapo_bridge.media import Media
from tapo_bridge.service import Service
from tapo_bridge.transport import PrivateAudio
from tapo_bridge.viewing import Viewing


class FixtureRelay:
    generation = 1
    usable = True

    def __init__(self, path):
        self.path = path
        self.preview_calls = []
        self.downloads = 0

    async def preview(self, camera, out, *, seconds, resolution, limit, snapshot=False):
        self.preview_calls.append((seconds, resolution, snapshot))
        assert self.path.stat().st_size < limit
        if snapshot:
            await Media(out.parent).ffmpeg(
                limit, "-f", "mpegts", "-i", self.path, "-frames:v", "1", "-threads", "1", out
            )
            return
        if not out.exists() or not stat.S_ISFIFO(out.stat().st_mode):
            shutil.copyfile(self.path, out)
            return

        def write():
            with out.open("wb") as file, self.path.open("rb") as source:
                shutil.copyfileobj(source, file, 65536)

        await asyncio.to_thread(write)
        await asyncio.sleep(0.8)

    async def download(self, job, out, limit):
        self.downloads += 1
        shutil.copyfile(self.path, out)


def make_viewing(storage, tmp_path, footage):
    db, vault = storage
    db.discover([Camera("fixture", "Entrance", "Fixture", "sample.tplinkcloud.com")])
    relay = FixtureRelay(footage)
    service = Service(db, vault, relay, None, Media(private_dir(tmp_path / "spool")))
    return Viewing(service, Cameras(service)), db.camera(1), relay


async def test_live_hls_profile_viewer_limits_and_cleanup(storage, tmp_path, footage):
    viewing, camera, relay = make_viewing(storage, tmp_path, footage)
    first, lease = viewing.start_live(camera, "VGA")
    second, second_lease = viewing.start_live(camera, "VGA")
    assert first is second and second_lease != lease
    with pytest.raises(BridgeError, match="live_profile_busy"):
        viewing.start_live(camera, "HD")
    try:
        async with asyncio.timeout(12):
            while not (first.path / "index.m3u8").exists():
                if first.error:
                    pytest.fail(first.error)
                await asyncio.sleep(0.15)
        playlist = (first.path / "index.m3u8").read_text()
        assert "#EXTM3U" in playlist and 'URI="init.mp4"' in playlist
        assert (first.path / "init.mp4").is_file()
        assert list(first.path.glob("segment-*.m4s"))
        assert relay.preview_calls[:2] == [(4, "VGA", False), (240, "VGA", False)]
        first.viewers.pop(lease)
        await viewing.sweep()
        assert first.id in viewing.live
        first.viewers[second_lease] = time.monotonic() - 1
        await viewing.sweep()
        assert not first.path.exists() and not viewing.live
    finally:
        await viewing.close()


async def test_archive_range_assets_capture_and_snapshot(storage, tmp_path, footage):
    viewing, camera, relay = make_viewing(storage, tmp_path, footage)
    clip = Clip.from_unix(1700000010, 1700000018, 2)
    try:
        archive = viewing.asset(camera, "archive", clip=clip)
        assert viewing.asset(camera, "archive", clip=clip) is archive
        await archive.task
        assert archive.status == "ready" and relay.downloads == 1
        assert (archive.path / archive.file).stat().st_size > 0
        capture = viewing.asset(camera, "capture", seconds=8, resolution="VGA")
        await capture.task
        assert capture.status == "ready" and (8, "VGA", False) in relay.preview_calls
        snapshot = viewing.asset(camera, "snapshot")
        await snapshot.task
        assert (
            snapshot.status == "ready"
            and (snapshot.path / snapshot.file).read_bytes()[:2] == b"\xff\xd8"
        )
        assert not list(archive.path.glob("*.ts"))
    finally:
        await viewing.close()
    assert not list(viewing.media.path.iterdir())


def ts_packet(pid, payload):
    header = bytes((0x47, 0x40 | (pid >> 8), pid & 255, 0x10))
    return (header + payload).ljust(188, b"\xff")


def test_g711_decoder_retains_program_headers_between_chunks():
    pat = ts_packet(0, bytes.fromhex("0000b00d0001c100000001e10000000000"))
    pmt = ts_packet(256, bytes.fromhex("0002b0120001c10000e101f00091e101f00000000000"))
    audio = ts_packet(257, bytes.fromhex("000001bd0000800000") + b"fixture-data")
    decoder = PrivateAudio()
    assert not decoder.feed(pat[:80])[0]
    assert not decoder.feed(pat[80:] + pmt)[0]
    frame, kind, rate = decoder.feed(audio)
    assert frame.startswith(b"fixture-data") and (kind, rate) == ("mulaw", 16000)
    assert decoder.feed(audio)[0].startswith(b"fixture-data")
