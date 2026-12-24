"""HTTP boundary for the separate constrained Bridge updater."""

import pytest
from test_admin_access import CURRENT, HEADERS, access, login, running, secrets_for

from tapo_bridge.bridge_update import BridgeUpdateManager
from tapo_bridge.security import store_admin


@pytest.mark.parametrize("protected", [True, False])
async def test_bridge_update_requires_session_csrf_and_explicit_version(
    tmp_path, monkeypatch, protected
):
    store_admin(secrets_for(tmp_path), CURRENT)
    async with running(tmp_path) as (app, first, second):
        assert (await login(first, CURRENT)).status_code == 200
        if not protected:
            assert (await access(first, False, current_password=CURRENT)).status_code == 200

        calls = []
        nonce = "ab" * 16
        status = {
            "current": "0.5.3",
            "previous": "0.5.2",
            "available": "0.5.4",
            "nonce": nonce,
            "state": "idle",
            "helper": True,
            "error": None,
        }

        async def broker(operation):
            calls.append(operation)
            return (
                status if operation["action"] in {"status", "check"} else {**status, "state": "running"}
            )

        monkeypatch.setattr(app.state.bridge_update, "request", broker)
        endpoint = "/api/bridge/update"
        action = endpoint + "/action"
        payload = {"action": "update", "version": "0.5.4", "confirmed": True, "nonce": nonce}
        assert (await second.get(endpoint, headers=HEADERS)).status_code == 401
        assert (await second.post(action, headers=HEADERS, json=payload)).status_code == 401
        assert (await first.get(endpoint)).status_code == 403
        assert (await first.post(action, json=payload)).status_code == 403
        assert (
            await first.post(
                action, headers={**HEADERS, "Origin": "https://foreign.example"}, json=payload
            )
        ).status_code == 403
        assert not calls

        if not protected:
            # Fresh passwordless browser obtains a normal cookie, no admin
            # password required again for this explicitly authorized action.
            assert (await login(second)).status_code == 200
            first = second
        assert (await first.get(endpoint, headers=HEADERS)).json()["available"] == "0.5.4"
        assert (await first.post(endpoint + "/check", headers=HEADERS)).status_code == 200
        for changes in (
            {"confirmed": False},
            {"confirmed": "true"},
            {"version": "../release"},
            {"version": "0.5.4rc1"},
            {"nonce": "x"},
            {"password": CURRENT},
            {"url": "https://foreign.example/"},
            {"path": "/tmp/archive.tar.gz"},
            {"sha256": "0" * 64},
        ):
            assert (
                await first.post(action, headers=HEADERS, json={**payload, **changes})
            ).status_code == 422
        assert calls == [{"action": "status"}, {"action": "check"}]
        accepted = await first.post(action, headers=HEADERS, json=payload)
        assert accepted.status_code == 202
        assert accepted.json()["state"] == "running"
        assert calls[-1] == payload and "password" not in calls[-1]
        assert (
            await first.post(
                action,
                headers={**HEADERS, "Host": "foreign.example"},
                json={**payload, "action": "rollback", "version": "0.5.2"},
            )
        ).status_code == 400
        rollback = {**payload, "action": "rollback", "version": "0.5.2"}
        assert (await first.post(action, headers=HEADERS, json=rollback)).status_code == 202
        assert calls[-1] == rollback


async def test_missing_bridge_helper_status_degrades_without_breaking_app(tmp_path):
    manager = BridgeUpdateManager(socket_path=tmp_path / "not-installed.sock")
    state = await manager.request({"action": "status"})
    assert state["helper"] is False
    assert state["state"] == "unavailable"
    assert state["current"] == manager.installed
    assert state["nonce"] is None


async def test_socket_client_sends_only_exact_operation_and_accepts_null_error(monkeypatch, tmp_path):
    import json
    from types import SimpleNamespace

    from tapo_bridge import bridge_update
    from tapo_bridge.errors import BridgeError

    sent = []
    replies = iter(
        [
            {"state": "idle", "current": "0.5.3", "error": None},
            {"state": "running", "current": "0.5.3", "error": None},
            {"state": "failed", "error": "bridge_confirmation_expired"},
        ]
    )

    class Reader:
        async def readline(self):
            return json.dumps(next(replies)).encode() + b"\n"

    class Writer:
        def write(self, data):
            sent.append(json.loads(data))

        async def drain(self):
            pass

        def close(self):
            pass

        async def wait_closed(self):
            # A socket peer may close immediately after a complete response.
            raise BrokenPipeError

    async def connect(*args, **kwargs):
        return Reader(), Writer()

    monkeypatch.setattr(bridge_update.asyncio, "open_unix_connection", connect)
    manager = BridgeUpdateManager(tmp_path / "fake.sock")
    manager.socket = SimpleNamespace(is_socket=lambda: True)
    operation = {"action": "update", "version": "0.5.4", "confirmed": True, "nonce": "ab" * 16}
    assert (await manager.request({"action": "status"}))["state"] == "idle"
    assert (await manager.request(operation))["state"] == "running"
    with pytest.raises(BridgeError, match="bridge_confirmation_expired"):
        await manager.request(operation)
    assert sent == [{"action": "status"}, operation, operation]
