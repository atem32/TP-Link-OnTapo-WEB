"""Regression tests of the passwordless LAN session and administrator settings."""

import asyncio
import base64
import json
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager

import httpx
import pytest

from tapo_bridge import security
from tapo_bridge.app import COOKIE, create_app
from tapo_bridge.config import private_dir
from tapo_bridge.security import SecretFiles, password_digest, store_admin
from tapo_bridge.viewing import Asset

ORIGIN = "http://bridge.example.test"
HEADERS = {"X-Tapo-Request": "1", "Origin": ORIGIN}
CURRENT = "old disposable fixture password"
NEW = "new disposable fixture password"
WRONG = "incorrect disposable passphrase"


def secrets_for(state):
    return SecretFiles(private_dir(state / "secrets"))


def install_legacy(state):
    """Exact 0.5.2 record with no policy/generation fields."""
    salt = b"fixture-testsalt"
    record = {
        "salt": base64.b64encode(salt).decode(),
        "digest": base64.b64encode(password_digest(CURRENT, salt)).decode(),
    }
    secrets_for(state).write("admin", record)
    return record


@asynccontextmanager
async def running(state):
    app = create_app(
        state, start_workers=False, allowed_hosts={"bridge.example.test"}, public_origin=ORIGIN
    )
    async with app.router.lifespan_context(app):
        options = dict(transport=httpx.ASGITransport(app=app), base_url=ORIGIN)
        async with (
            httpx.AsyncClient(**options) as first,
            httpx.AsyncClient(**options) as second,
        ):
            yield app, first, second


async def auth(client, required, authenticated):
    response = await client.get("/api/auth", headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {"require_password": required, "authenticated": authenticated}


async def login(client, password=None):
    data = {"password": password} if password is not None else {}
    return await client.post("/api/login", json=data, headers=HEADERS)


async def overview(client, status):
    assert (await client.get("/api/overview", headers=HEADERS)).status_code == status


async def access(client, required, **kwargs):
    return await client.put(
        "/api/admin/access",
        json={"require_password": required, "confirmed": True, **kwargs},
        headers=HEADERS,
    )


async def password(client, current, new):
    return await client.put(
        "/api/admin/password", json={"current_password": current, "new_password": new}, headers=HEADERS
    )


async def test_legacy_record_defaults_to_password_required(tmp_path):
    record = install_legacy(tmp_path)
    async with running(tmp_path) as (_, first, second):
        await auth(first, True, False)
        await overview(first, 401)
        assert (await login(first)).status_code in (401, 422)
        # Switch to an unauthenticated fresh client, without assuming that a
        # rejected/missing password attempt is exempt from global throttling.
        await auth(second, True, False)
        assert secrets_for(tmp_path).read("admin") == record
    async with running(tmp_path) as (_, first, _):
        assert (await login(first, CURRENT)).status_code == 200
        await auth(first, True, True)
        await overview(first, 200)


async def test_password_change_checks_current_passphrase_and_invalidates_sessions(tmp_path, caplog):
    store_admin(secrets_for(tmp_path), CURRENT)
    async with running(tmp_path) as (app, first, second):
        assert (await login(first, CURRENT)).status_code == 200
        assert (await login(second, CURRENT)).status_code == 200
        stale = second.cookies[COOKIE]
        original = secrets_for(tmp_path).read("admin")
        assert (await password(first, CURRENT, "tiny")).status_code == 422
        wrong = await password(first, WRONG, NEW)
        assert wrong.status_code == 403
        assert secrets_for(tmp_path).read("admin") == original
        throttled = await password(first, WRONG, NEW)
        assert throttled.status_code == 429
        await overview(first, 200)
        # Rate limiter is not a substitute for credential verification. Reset
        # its time for this local fixture to avoid slow sleeps.
        app.state.admin.next_login = 0
        changed = await password(first, CURRENT, NEW)
        assert changed.status_code == 200, changed.text
        assert "HttpOnly" in changed.headers["Set-Cookie"]
        assert "SameSite=strict" in changed.headers["Set-Cookie"]
        assert secrets_for(tmp_path).read("admin")["salt"] != original["salt"]
        await auth(first, True, True)
        await overview(first, 200)
        await overview(second, 401)
        second.cookies.set(COOKIE, stale)
        await overview(second, 401)
        assert (await login(second, CURRENT)).status_code == 401
        app.state.admin.next_login = 0
        assert (await login(second, NEW)).status_code == 200
        log = (await first.get("/api/logs", headers=HEADERS)).text
        for secret in (CURRENT, NEW, WRONG):
            assert secret not in (wrong.text + changed.text + log + caplog.text)


async def test_passwordless_access_is_explicit_persistent_and_reversible(tmp_path):
    store_admin(secrets_for(tmp_path), CURRENT)
    async with running(tmp_path) as (app, first, second):
        assert (await login(first, CURRENT)).status_code == 200
        assert (await login(second, CURRENT)).status_code == 200
        original = secrets_for(tmp_path).read("admin")
        for payload in (
            {"require_password": False, "current_password": CURRENT},
            {"require_password": False, "confirmed": False, "current_password": CURRENT},
            {"require_password": "false", "confirmed": True, "current_password": CURRENT},
            {"require_password": False, "confirmed": True},
            {"require_password": False, "confirmed": True, "new_password": NEW},
        ):
            invalid = await first.put("/api/admin/access", json=payload, headers=HEADERS)
            assert invalid.status_code in (400, 403, 422)
            assert secrets_for(tmp_path).read("admin") == original
        wrong = await access(first, False, current_password=WRONG)
        assert wrong.status_code == 403
        assert secrets_for(tmp_path).read("admin") == original
        app.state.admin.next_login = 0
        assert (await access(first, False, current_password=CURRENT)).status_code == 200
        disabled = secrets_for(tmp_path).read("admin")
        assert disabled["require_password"] is False
        assert disabled["salt"] == original["salt"] and disabled["digest"] == original["digest"]
        await auth(first, False, True)
        await auth(second, False, False)
        await overview(second, 401)
        assert (await login(second)).status_code == 200
        await overview(second, 200)
        # A cookie-free HTTP client must bootstrap, even on a trusted LAN.
        second.cookies.clear()
        await overview(second, 401)
    async with running(tmp_path) as (_, first, second):
        await auth(first, False, False)
        assert (await login(first)).status_code == 200
        assert (await login(second)).status_code == 200
        assert (await access(first, True, current_password=CURRENT)).status_code == 200
        await auth(first, True, True)
        await overview(second, 401)
        assert (await login(second, CURRENT)).status_code == 200
    async with running(tmp_path) as (_, first, _):
        await auth(first, True, False)
        assert (await login(first, CURRENT)).status_code == 200


async def test_fresh_password_can_reenable_open_mode_and_cli_recovers_password(tmp_path):
    store_admin(secrets_for(tmp_path), CURRENT)
    async with running(tmp_path) as (_, first, _):
        assert (await login(first, CURRENT)).status_code == 200
        assert (await access(first, False, current_password=CURRENT)).status_code == 200
    async with running(tmp_path) as (app, first, second):
        assert (await login(first)).status_code == 200
        assert (await login(second)).status_code == 200
        # Even when ordinary browsing needs no password, editing the retained
        # credential must require proof, unless explicitly enabling protection.
        invalid = await password(first, WRONG, NEW)
        assert invalid.status_code == 403
        app.state.admin.next_login = 0
        assert (await access(first, True, new_password=NEW)).status_code in (400, 403, 422)
        assert (await access(first, True, current_password=WRONG, new_password=NEW)).status_code == 403
        app.state.admin.next_login = 0
        assert (await access(first, True, current_password=CURRENT, new_password=NEW)).status_code == 200
        await overview(second, 401)
        assert (await login(first, NEW)).status_code == 200
        assert (await access(first, False, current_password=NEW)).status_code == 200
        assert (await login(second)).status_code == 200
        # Exercise the actual CLI with a generated temporary password; output
        # is captured privately and never printed by the test.
        proc = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "tapo_bridge", "--state", str(tmp_path), "admin", "--generate"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert proc.returncode == 0
        generated = proc.stdout.strip()
        assert len(generated) >= 14
        assert generated not in proc.stderr
        await auth(first, True, False)
        await overview(second, 401)
        assert (await login(second, generated)).status_code == 200
    async with running(tmp_path) as (_, first, _):
        await auth(first, True, False)
        assert (await login(first, generated)).status_code == 200


@pytest.mark.parametrize(
    "damage",
    [
        "missing",
        "malformed_json",
        "not_object",
        "wrong_bool",
        "missing_hash",
        "bad_hash",
        "missing_generation",
    ],
)
async def test_invalid_record_never_turns_off_authentication(tmp_path, damage):
    store_admin(secrets_for(tmp_path), CURRENT)
    async with running(tmp_path) as (_, first, second):
        assert (await login(first, CURRENT)).status_code == 200
        assert (await access(first, False, current_password=CURRENT)).status_code == 200
        file = tmp_path / "secrets/admin.json"
        record = json.loads(file.read_text())
        if damage == "missing":
            file.unlink()
        elif damage == "malformed_json":
            file.write_text('{"require_password":false,')
        elif damage == "not_object":
            file.write_text("[]")
        else:
            if damage == "wrong_bool":
                record["require_password"] = "false"
            elif damage == "missing_hash":
                del record["digest"]
            elif damage == "bad_hash":
                record["digest"] = "garbage"
            elif damage == "missing_generation":
                del record["generation"]
            file.write_text(json.dumps(record))
        await auth(first, True, False)
        await overview(first, 401)
        assert (await login(second)).status_code in (401, 422)


async def test_open_mode_host_origin_and_read_side_effects_remain_protected(tmp_path, monkeypatch):
    store_admin(secrets_for(tmp_path), CURRENT)
    async with running(tmp_path) as (app, first, second):
        assert (await login(first, CURRENT)).status_code == 200
        assert (await access(first, False, current_password=CURRENT)).status_code == 200
        for headers in (
            {},
            {"X-Tapo-Request": "1", "Origin": "https://evil.invalid"},
            {"X-Tapo-Request": "1", "Sec-Fetch-Site": "cross-site"},
            {**HEADERS, "Host": "evil.invalid"},
        ):
            response = await second.post("/api/login", json={}, headers=headers)
            assert response.status_code in (400, 403)
        assert (await login(second)).status_code == 200
        assert (await second.get("/api/overview")).status_code == 403
        assert (
            await second.get("/api/overview", headers={**HEADERS, "Sec-Fetch-Site": "same-site"})
        ).status_code == 403

        async def profile(*_, **__):
            return {"fixture": True}

        monkeypatch.setattr(app.state.cameras, "profile", profile)
        key = "a" * 32
        side_effecting = [
            "/api/cameras/1/profile",
            "/api/archive/1/dates?first=2027-01-01&last=2027-01-01",
            "/api/archive/1/clips?day=2027-01-01",
            f"/api/viewing/assets/{key}",
            "/api/ontapo/releases?refresh=true",
            "/api/ontapo/notes?version=0.1.0",
        ]
        for path in side_effecting:
            response = await second.get(path)
            assert response.status_code == 403, path
            response = await second.get(path, headers={**HEADERS, "Origin": "https://evil.invalid"})
            assert response.status_code == 403, path
        assert (await second.get(side_effecting[0], headers=HEADERS)).json() == {"fixture": True}
        assert (
            await second.get("/api/overview", headers={**HEADERS, "Host": "evil.invalid"})
        ).status_code == 400
        assert (
            await second.get("/api/overview", headers={**HEADERS, "Sec-Fetch-Site": "cross-site"})
        ).status_code == 403

        # A native media element/download cannot set the JSON custom request
        # header, but it must have a valid cookie and no foreign origin.
        path = tmp_path / "asset-fixture"
        path.mkdir()
        (path / "fixture.jpg").write_bytes(b"synthetic-image")
        viewing = app.state.viewing
        monkeypatch.setattr(viewing, "valid", lambda _: True)
        task = asyncio.create_task(asyncio.sleep(0))
        viewing.assets[key] = Asset(
            key,
            1,
            0,
            ("snapshot",),
            path,
            time.monotonic() + 120,
            task=task,
            status="ready",
            file="fixture.jpg",
        )
        media = f"/api/viewing/assets/{key}/file"
        assert (await second.get(media)).content == b"synthetic-image"
        assert (await second.get(media, headers={"Origin": "https://evil.invalid"})).status_code == 403
        assert (await second.get(media, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        assert (await second.get(media, headers={"Sec-Fetch-Site": "same-site"})).status_code == 403
        second.cookies.clear()
        assert (await second.get(media)).status_code == 401
        assert (await access(first, True, current_password=CURRENT)).status_code == 200
        for effect in side_effecting:
            assert (await first.get(effect)).status_code == 403, effect
        assert (await first.get(side_effecting[0], headers=HEADERS)).json() == {"fixture": True}


async def test_cli_reset_is_not_overwritten_by_concurrent_web_disable(tmp_path, monkeypatch):
    store_admin(secrets_for(tmp_path), CURRENT)
    async with running(tmp_path) as (_, first, second):
        assert (await login(first, CURRENT)).status_code == 200
        started = threading.Event()
        release = threading.Event()

        def deliberately_slow_digest(passphrase, salt):
            if passphrase == CURRENT:
                started.set()
                if not release.wait(5):
                    raise RuntimeError("fixture failed to release blocked verifier")
            return password_digest(passphrase, salt)

        monkeypatch.setattr(security, "password_digest", deliberately_slow_digest)
        toggle = asyncio.create_task(access(first, False, current_password=CURRENT))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            # If the web transaction holds a lock, the actual CLI waits. If
            # instead it uses compare-and-swap, its stale update must fail.
            reset = asyncio.create_task(
                asyncio.to_thread(
                    subprocess.run,
                    [
                        sys.executable,
                        "-m",
                        "tapo_bridge",
                        "--state",
                        str(tmp_path),
                        "admin",
                        "--generate",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
            )
            # Give an incorrectly unlocked CLI ample opportunity to finish
            # the competing operation before the stale web verifier resumes.
            await asyncio.wait({reset}, timeout=1.5)
            release.set()
            result, proc = await asyncio.gather(toggle, reset)
            assert result.status_code in (200, 401, 403, 409)
            assert proc.returncode == 0
            generated = proc.stdout.strip()
            assert len(generated) >= 14
            await auth(second, True, False)
            assert (await login(second, generated)).status_code == 200
        finally:
            release.set()
            await asyncio.gather(toggle, return_exceptions=True)


async def test_rotate_retained_password_while_open_does_not_change_mode(tmp_path):
    store_admin(secrets_for(tmp_path), CURRENT)
    async with running(tmp_path) as (app, first, second):
        assert (await login(first, CURRENT)).status_code == 200
        assert (await access(first, False, current_password=CURRENT)).status_code == 200
        assert (await login(second)).status_code == 200
        assert (await password(first, CURRENT, NEW)).status_code == 200
        await auth(first, False, True)
        await overview(second, 401)
        assert (await login(second)).status_code == 200
        assert (await access(second, True, current_password=CURRENT)).status_code == 403
        app.state.admin.next_login = 0
        assert (await access(second, True, current_password=NEW)).status_code == 200
        await overview(first, 401)
