import asyncio
import base64
import json
import stat

import httpx
import pytest
from ontapo import session as upstream

from tapo_bridge.cloud import Cloud
from tapo_bridge.errors import BridgeError


@pytest.fixture
def cloud_fixture(monkeypatch, storage):
    db, vault = storage
    state = {"refreshes": 0, "calls": [], "expire": False, "invalid": False}

    def handle(request):
        path = request.url.path
        body = json.loads(request.content) if request.content else {}
        state["calls"].append((path, body))
        if path == "/api/v2/account/login":
            return httpx.Response(
                200, json={"result": {"MFAProcessId": "fixture-mfa", "supportedMFATypes": [2]}}
            )
        if path == "/api/v2/account/getPushVC4TerminalMFA":
            assert body["MFAType"] == 2
            return httpx.Response(200, json={})
        if path == "/api/v2/account/checkMFACodeAndLogin":
            return httpx.Response(
                200, json={"result": {"token": "access-a", "refreshToken": "refresh-a"}}
            )
        if path == "/":
            assert body["params"]["refreshToken"] in {"refresh-a", "refresh-b"}
            state["refreshes"] += 1
            reply = {} if state["invalid"] else {"token": "access-b", "refreshToken": "refresh-b"}
            return httpx.Response(200, json={"result": reply})
        if path == "/v2/things":
            if state["expire"] and request.headers["Authorization"] != "ut|access-b":
                return httpx.Response(401)
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "thingName": "camera-id",
                            "deviceType": "SMART.IPCAMERA",
                            "model": "C520WS(EU)",
                            "nickname": base64.b64encode("Вход".encode()).decode(),
                            "appServerUrlV2": "https://eu-fixture.tplinkcloud.com",
                        }
                    ]
                },
            )
        if path == "/v1/things/camera-id/services-sync":
            assert request.url.host == "eu-fixture.tplinkcloud.com"
            call = body["inputParams"]["requestData"]["params"]["requests"][0]
            match call["method"]:
                case "getUserID":
                    result = {"user_id": 41}
                case "getTimezone":
                    result = {"system": {"basic": {"timezone": "UTC+08:00"}}}
                case "searchVideoOfDay":
                    assert call["params"]["playback"]["search_video_utility"]["date"] == "20261225"
                    result = {
                        "playback": {
                            "search_video_results": [
                                {
                                    "0": {
                                        "startTime": 1798130000,
                                        "endTime": 1798130050,
                                        "vedio_type": 2,
                                    }
                                }
                            ]
                        }
                    }
                case _:
                    raise AssertionError(call["method"])
            response = {"error_code": 0, "result": result}
            return httpx.Response(
                200, json={"outputParams": {"responseData": {"result": {"responses": [response]}}}}
            )
        raise AssertionError(path)

    monkeypatch.setattr(
        upstream, "new_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle))
    )
    return Cloud(vault, db), state


async def signed_in(cloud):
    status = await cloud.login("operator@example.test", "fixture-password")
    assert status["mfa"]["types"] == [2]
    await cloud.send_code(2)
    return await cloud.verify_code("123456")


async def test_ontapo_public_mfa_discovery_today_and_rotation(storage, cloud_fixture):
    db, vault = storage
    cloud, state = cloud_fixture
    assert (await signed_in(cloud))["state"] == "connected"
    assert stat.S_IMODE((vault.path / "tapo.json").stat().st_mode) == 0o600
    assert "fixture-password" not in (vault.path / "tapo.json").read_text()
    state["expire"] = True
    assert await asyncio.gather(cloud.discover(), cloud.discover()) == [1, 1]
    assert state["refreshes"] == 1
    assert vault.read("tapo")["refreshToken"] == "refresh-b"
    camera = db.camera(1)
    assert camera["name"] == "Вход"
    assert (await cloud.camera_time(camera)).utcoffset().total_seconds() == 28800
    recordings = await cloud.search(camera, "2026-12-25")
    assert recordings[0].duration_seconds == 50
    reloaded = Cloud(vault, db)
    assert await reloaded.discover() == 1
    assert state["refreshes"] == 1
    await reloaded.sign_out()
    assert not reloaded.usable and not db.camera(1)["present"]


async def test_rejected_refresh_does_not_repeat(storage, cloud_fixture):
    db, vault = storage
    cloud, state = cloud_fixture
    await signed_in(cloud)
    state["expire"] = state["invalid"] = True
    with pytest.raises(BridgeError, match="cloud_signin_required"):
        await cloud.discover()
    assert Cloud(vault, db).status()["state"] == "relogin"
    with pytest.raises(BridgeError, match="cloud_signin_required"):
        await cloud.discover()
    assert state["refreshes"] == 1
    with pytest.raises(BridgeError, match="login_cooldown"):
        await cloud.login("operator@example.test", "fixture-password")


async def test_playback_child_contract_is_private(monkeypatch, storage, cloud_fixture, tmp_path):
    _, vault = storage
    cloud, _ = cloud_fixture
    await signed_in(cloud)
    calls = []

    async def process(*args, **kw):
        assert "access-a" not in " ".join(args)
        request = json.loads(kw["data"])
        assert request["session"]["refreshToken"] == ""
        assert request["clip"] == [1, 15, 2]
        assert request["limit"] == 10_000_000
        calls.append(request["session"]["token"])
        return b"unauthorized\n" if len(calls) == 1 else b"ok\n"

    monkeypatch.setattr("tapo_bridge.cloud.run_process", process)
    job = {
        "device_id": "camera-id",
        "host": "eu-fixture.tplinkcloud.com",
        "start": 1,
        "end": 15,
        "video_type": 2,
    }
    await cloud.download(job, tmp_path / "recording.ts", 10_000_000)
    assert calls == ["access-a", "access-b"]
    assert vault.read("tapo")["token"] == "access-b"
