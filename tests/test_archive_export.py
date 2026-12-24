import asyncio
import io
import shutil
import time
from datetime import UTC, date, datetime, timedelta
from zipfile import ZIP_STORED, ZipFile

import httpx
import pytest
from ontapo import Clip
from test_camera_client import HEADERS, PASSWORD, cloud_factory, seed

from tapo_bridge.app import create_app
from tapo_bridge.config import private_dir
from tapo_bridge.security import SecretFiles, store_admin


@pytest.fixture
async def exporter(tmp_path, footage, monkeypatch):
    vault = SecretFiles(private_dir(tmp_path / "secrets"))
    vault.write("tapo", {"token": "fixture"})
    store_admin(vault, PASSWORD)
    app = create_app(tmp_path, cloud_factory=cloud_factory({"calls": []}), start_workers=False)
    async with app.router.lifespan_context(app):
        seed(app.state.service.db)
        with app.state.service.db.transaction():
            app.state.service.db.conn.execute("UPDATE cameras SET timezone='UTC' WHERE id=1")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            path = "/api/archive/1/export"
            today = datetime.now(UTC).date()
            yesterday = today - timedelta(days=1)
            now = int(time.time())
            finished = Clip.from_unix(now - 360, now - 352, 1)
            older = Clip.from_unix(now - 86400 - 360, now - 86400 - 352, 2)
            growing = Clip.from_unix(now - 4, now, 2)
            days = {today.isoformat(): [older, finished, growing], yesterday.isoformat(): [older]}

            async def recordings(camera, day):
                assert camera["id"] == 1
                return days.get(day, [])

            async def dates(camera, first, last):
                return [yesterday.strftime("%Y%m%d"), "invalid"]

            async def transfer(camera, output, limit, arguments, deadline):
                assert footage.stat().st_size <= limit
                shutil.copyfile(footage, output)

            monkeypatch.setattr(app.state.cameras, "day", recordings)
            monkeypatch.setattr(app.state.cameras, "dates", dates)
            monkeypatch.setattr(app.state.service.cloud, "media_child", transfer)
            period = {"first": yesterday.isoformat(), "last": today.isoformat()}
            assert (await client.post(path, headers=HEADERS, json=period)).status_code == 401
            (
                await client.post("/api/login", headers=HEADERS, json={"password": PASSWORD})
            ).raise_for_status()
            assert (await client.post(path, json=period)).status_code == 403
            yield app.state, client, path, period, finished


async def request_export(viewing, client, route, body):
    response = await client.post(route, headers=HEADERS, json=body)
    assert response.status_code == 202, response.text
    item = viewing.assets[response.json()["id"]]
    return item, f"/api/viewing/assets/{item.id}"


async def test_archive_export_range_downloads_and_delivery_fairness(exporter, monkeypatch):
    state, client, route, period, finished = exporter
    service, viewing = state.service, state.viewing
    transfer = service.cloud.media_child
    arrived, release = asyncio.Event(), asyncio.Event()
    activity = []

    async def tracked(camera, output, limit, arguments, deadline):
        activity.append("export" if output.parent.name.startswith("asset-") else "telegram")
        if len(activity) == 1:
            arrived.set()
            await release.wait()
        await transfer(camera, output, limit, arguments, deadline)

    monkeypatch.setattr(service.cloud, "media_child", tracked)
    item, status_url = await request_export(viewing, client, route, period)
    async with asyncio.timeout(20):
        await arrived.wait()
        pending = (await client.get(status_url, headers=HEADERS)).json()
        assert pending["status"] == "preparing" and pending["total"] == 2
        assert pending["skipped"] == 1 and pending["done"] == 0
        job = {
            **service.db.camera(1),
            "id": 123,
            "start": int(finished.start.timestamp()),
            "end": int(finished.end.timestamp()),
            "video_type": finished.video_type,
        }
        telegram = asyncio.create_task(service.media.prepare(job, service.cloud, service.db.settings()))
        await asyncio.sleep(0)
        release.set()
        sizes, _ = await asyncio.gather(telegram, item.task)
        assert sizes[0] > 0
    assert activity == ["export", "telegram", "export"]
    status = (await client.get(status_url, headers=HEADERS)).json()
    assert status["status"] == "ready" and status["done"] == status["total"] == 2
    response = await client.get(status_url + "/file")
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert response.headers["cache-control"] == "no-store"
    assert status["size"] == int(response.headers["content-length"]) == len(response.content)
    with ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.testzip() is None
        assert {file.filename.split("/")[0] for file in archive.infolist()} == set(period.values())
        assert len(archive.infolist()) == 2
        for file in archive.infolist():
            assert file.compress_type == ZIP_STORED
            assert archive.read(file)[4:8] == b"ftyp"
    assert list(item.path.iterdir()) == [item.path / "archive.zip"]
    assert (await client.delete(status_url, headers=HEADERS)).status_code == 200
    assert not item.path.exists()
    assert (await client.get(status_url + "/file")).status_code == 404


async def test_selection_validation_single_mp4_and_range_requests(exporter):
    state, client, route, period, clip = exporter
    selection = {
        "day": period["last"],
        "start": int(clip.start.timestamp()),
        "end": int(clip.end.timestamp()),
    }
    for bad_body in (
        {**period, "clips": [selection]},
        {"clips": [selection] * 201},
        {"clips": [{**selection, "end": None}]},
        {**period, "first": (date.fromisoformat(period["last"]) - timedelta(days=62)).isoformat()},
    ):
        assert (await client.post(route, headers=HEADERS, json=bad_body)).status_code == 422
    changed, _ = await request_export(
        state.viewing, client, route, {"clips": [{**selection, "end": selection["end"] + 1}]}
    )
    await changed.task
    assert changed.error == "archive_clip_changed" and not changed.path.exists()
    item, url = await request_export(state.viewing, client, route, {"clips": [selection, selection]})
    await item.task
    assert item.status == "ready"
    response = await client.get(url + "/file", headers={"Range": "bytes=0-7"})
    assert response.status_code == 206 and response.headers["content-type"] == "video/mp4"
    assert response.headers["content-range"].startswith("bytes 0-7/")
    assert response.content[4:8] == b"ftyp"
    assert list(item.path.iterdir()) == [item.path / "master.mp4"]
    item.expires = time.monotonic() - 1
    await state.viewing.sweep()
    assert not item.path.exists()


@pytest.mark.parametrize("expire", [False, True])
async def test_cancel_or_expire_discards_partial_export_and_releases_lock(exporter, monkeypatch, expire):
    state, client, route, period, _ = exporter
    cloud = state.service.cloud
    arrived = asyncio.Event()

    async def blocked(camera, output, limit, arguments, deadline):
        output.write_bytes(bytes(1024))
        arrived.set()
        await asyncio.Future()

    monkeypatch.setattr(cloud, "media_child", blocked)
    item, url = await request_export(state.viewing, client, route, period)
    async with asyncio.timeout(5):
        await arrived.wait()
    assert (await client.get(url, headers=HEADERS)).json()["current_bytes"] == 1024
    reply = await client.post(route, headers=HEADERS, json=period)
    assert reply.json() == {"detail": "archive_export_busy"}
    if expire:
        item.expires = time.monotonic() - 1
        await state.viewing.sweep()
    else:
        assert (await client.delete(url, headers=HEADERS)).status_code == 200
    assert item.task.cancelled()
    assert not item.path.exists()
    assert (await client.get(url, headers=HEADERS)).status_code == 404
    assert not state.service.media.disk_lock.locked()
    assert not cloud.playback_locks["owner"].locked()


async def test_disk_limit_cleans_incomplete_zip(exporter, monkeypatch):
    state, client, route, period, _ = exporter
    media = state.service.media
    budget = media.budget

    def reduced_budget(settings):
        return 512 if list(media.path.glob("asset-*/master.mp4")) else budget(settings)

    monkeypatch.setattr(media, "budget", reduced_budget)
    item, url = await request_export(state.viewing, client, route, period)
    await item.task
    assert (await client.get(url, headers=HEADERS)).json()["error"] == "disk_limit"
    assert not item.path.exists()
