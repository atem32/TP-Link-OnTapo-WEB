import shutil
import subprocess
from datetime import UTC, datetime

import httpx
import pytest
from ontapo import Clip
from test_index import configure

from tapo_bridge.config import MIB, Settings, private_dir
from tapo_bridge.errors import BridgeError
from tapo_bridge.media import Media
from tapo_bridge.service import Service
from tapo_bridge.telegram import Telegram


@pytest.fixture(scope="module")
def footage(tmp_path_factory):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg is required for media integration tests")
    target = tmp_path_factory.mktemp("fixtures") / "microSD.ts"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=480x270:rate=15",
            "-t",
            "8",
            "-an",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-g",
            "15",
            "-preset",
            "ultrafast",
            "-qp",
            "5",
            "-f",
            "mpegts",
            str(target),
        ],
        check=True,
    )
    return target


class RelayFixture:
    usable = True

    def __init__(self, path):
        self.path = path
        self.downloads = 0

    async def download(self, job, path, limit):
        assert self.path.stat().st_size <= limit
        shutil.copyfile(self.path, path)
        self.downloads += 1


def queue(db, expected=8):
    current = int(datetime.now(UTC).timestamp()) - 250
    camera = configure(db, current - 20, chat_id="-100456789", topic_id=56)
    clip = Clip.from_unix(current, current + expected, 2)
    for seen in [current + 200, current + 232]:
        db.scan(1, "2026-12-24", [clip], current - 20, seen, Settings(), revision=camera["revision"])
    return db.one("SELECT * FROM jobs")


async def test_real_ffmpeg_and_mock_telegram_retry_topics_cleanup(storage, tmp_path, footage):
    db, vault = storage
    job = queue(db)
    vault.write("telegram", "fixture-token")
    db.put("telegram_route", {"chat_id": "-100123", "topic_id": 2})
    requests = []

    async def respond(request):
        assert request.url.host == "api.telegram.org"
        assert request.url.path == "/botfixture-token/sendVideo"
        body = await request.aread()
        assert b'name="chat_id"\r\n\r\n-100456789' in body
        assert b'name="message_thread_id"\r\n\r\n56' in body
        assert b"ftyp" in body
        requests.append(body)
        if len(requests) == 1:
            return httpx.Response(
                429, json={"ok": False, "error_code": 429, "parameters": {"retry_after": 33}}
            )
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 124}})

    telegram = Telegram(httpx.MockTransport(respond))
    relay = RelayFixture(footage)
    media = Media(private_dir(tmp_path / "spool"))
    service = Service(db, vault, relay, telegram, media)
    try:
        assert await service.work_once()
        parts = db.parts(job["id"])
        assert len(parts) == 1
        codec, duration, _ = await media.probe(media.ready(job["id"]) / "part-001.mp4")
        assert codec == "h264" and duration == pytest.approx(8.0, abs=0.15)
        assert await service.work_once()
        queued = db.one("SELECT state,next_at,error FROM jobs")
        assert queued["state"] == "retry" and queued["error"] == "telegram_rate_limit"
        assert not await service.work_once()
        service = Service(db, vault, relay, telegram, media, lambda: queued["next_at"] + 1)
        db.recover()
        assert await service.work_once()
        assert db.one("SELECT state FROM jobs")["state"] == "sent"
        assert db.parts(job["id"])[0]["message_id"] == 124
        assert media.usage() == 0
        assert relay.downloads == 1
        assert not await service.work_once()
    finally:
        await telegram.close()


async def test_ffmpeg_splits_only_at_keyframes(storage, tmp_path, footage):
    db, _ = storage
    job = queue(db)
    media = Media(private_dir(tmp_path / "spool"))
    sizes = await media.prepare(job, RelayFixture(footage), Settings(telegram_bytes=MIB))
    assert len(sizes) > 1
    assert all(0 < size <= MIB for size in sizes)
    duration = 0
    for part in sorted(media.ready(job["id"]).glob("part-*.mp4")):
        codec, seconds, _ = await media.probe(part)
        assert codec == "h264"
        duration += seconds
    assert duration == pytest.approx(8.0, abs=0.2)


async def test_short_relay_result_is_never_sent(storage, tmp_path, footage):
    db, _ = storage
    job = queue(db, expected=100)
    media = Media(private_dir(tmp_path / "spool"))
    with pytest.raises(BridgeError, match="incomplete_clip"):
        await media.prepare(job, RelayFixture(footage), Settings())
    assert media.usage() == 0


@pytest.mark.parametrize(
    "mode,code,uncertain",
    [
        ("connect", "telegram_network", False),
        ("read", "delivery_uncertain", True),
        ("limit", "telegram_oversize", False),
        ("ambiguous", "delivery_uncertain", True),
        ("invalid", "telegram_rejected", False),
        ("temporary", "telegram_unavailable", False),
    ],
)
async def test_telegram_failure_classification(mode, code, uncertain, tmp_path):
    async def respond(request):
        match mode:
            case "connect":
                raise httpx.ConnectError("fixture secret url", request=request)
            case "read":
                raise httpx.ReadTimeout("fixture secret url", request=request)
            case "limit":
                return httpx.Response(413)
            case "ambiguous":
                return httpx.Response(502, text="gateway")
            case "invalid":
                return httpx.Response(400, json={"ok": False, "error_code": 400})
            case _:
                return httpx.Response(503, json={"ok": False, "error_code": 503})

    part = tmp_path / "part.mp4"
    part.write_bytes(b"fixture")
    telegram = Telegram(httpx.MockTransport(respond))
    try:
        with pytest.raises(BridgeError, match=code) as failure:
            await telegram.upload("fixture-token", "123", None, part, "Fixture")
        assert failure.value.uncertain is uncertain
    finally:
        await telegram.close()
