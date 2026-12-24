"""Fresh LAN, private loopback and explicit proxy installations."""

import os
import socket
import sys
import time
from contextlib import closing
from subprocess import DEVNULL, Popen

import httpx
import pytest
from starlette.datastructures import Headers

from tapo_bridge import __main__ as cli
from tapo_bridge.app import create_app
from tapo_bridge.config import private_dir
from tapo_bridge.listener import accept_host, authority_host, parse_public_origin
from tapo_bridge.security import SecretFiles, store_admin


@pytest.mark.parametrize(
    ("header", "local", "ok"),
    [
        ("192.0.2.11:8080", "192.0.2.11", True),
        ("[2001:db8::11]:8080", "2001:db8::11", True),
        ("other.example", "192.0.2.11", False),
        ("192.0.2.12", "192.0.2.11", False),
        ("0.0.0.0", "0.0.0.0", False),
    ],
)
def test_wildcard_uses_only_actual_local_destination(header, local, ok):
    headers = Headers({"host": header, "x-forwarded-host": local})
    assert accept_host(headers, {"localhost"}, (local, 8080), wildcard_listener=True) is ok
    assert not accept_host(headers, {"localhost"}, (local, 8080))


@pytest.mark.parametrize(
    "value", ["", "name.invalid:65536", "127.0.0.1:", "name.invalid/path", "[bad]:80"]
)
def test_invalid_authority_rejected(value):
    assert authority_host(value) is None


def test_explicit_proxy_and_unambiguous_host_only():
    assert accept_host(Headers({"host": "Tapo.Example:443"}), {"tapo.example"}, ("127.0.0.1", 8080))
    assert not accept_host(Headers(raw=[(b"host", b"one"), (b"host", b"two")]), {"one"}, None)


async def test_lan_login_csrf_auth_and_maintenance(tmp_path):
    password = "disposable test password"
    store_admin(SecretFiles(private_dir(tmp_path / "secrets")), password)
    app = create_app(tmp_path, start_workers=False, allowed_hosts={"localhost"}, wildcard_listener=True)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://192.0.2.11:8080"
        ) as client:
            assert (await client.get("/")).status_code == 200
            assert (await client.get("/api/overview")).status_code == 401
            headers = {"X-Tapo-Request": "1", "Origin": "http://192.0.2.11:8080"}
            response = await client.post("/api/login", json={"password": password}, headers=headers)
            assert response.status_code == 200 and "HttpOnly" in response.headers["Set-Cookie"]
            assert (await client.get("/api/overview")).status_code == 200
            assert (
                await client.post("/api/logout", headers={**headers, "Origin": "http://other.test"})
            ).status_code == 403
            (tmp_path / ".maintenance").touch()
            assert (await client.get("/api/overview")).status_code == 503
            assert (await client.get("/healthz")).status_code == 200


@pytest.mark.parametrize("non_loopback", [False, True])
def test_wildcard_cli_accepts_a_real_socket_address(tmp_path, non_loopback):
    # The ordinary test works with loopback only. The CI container also
    # verifies its actual local (non-loopback) destination, without talking
    # to any other host. Private test state, no credentials or provider work.
    (tmp_path / ".maintenance").touch()
    target = "127.0.0.2"
    with closing(socket.socket()) as sock:
        if non_loopback:
            try:
                local = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
            except OSError:
                local = []
            for address in dict.fromkeys(item[4][0] for item in local):
                if address.startswith("127.") or address == "0.0.0.0":
                    continue
                try:
                    sock.bind((address, 0))
                except OSError:
                    continue
                target = address
                break
            else:
                if os.environ.get("GITHUB_ACTIONS") == "true":
                    pytest.fail("No bindable non-loopback IPv4 address in the integration runner")
                pytest.skip("No bindable non-loopback IPv4 address in this test environment")
        else:
            sock.bind((target, 0))
        port = sock.getsockname()[1]
    env = {**os.environ, "TAPO_BIND": "0.0.0.0", "TAPO_PORT": str(port)}
    for name in ("TAPO_PUBLIC_ORIGIN", "TAPO_ALLOWED_HOSTS"):
        env.pop(name, None)
    with Popen(
        [sys.executable, "-m", "tapo_bridge", "--state", str(tmp_path), "serve"],
        env=env,
        stdout=DEVNULL,
        stderr=DEVNULL,
    ) as process:
        try:
            with httpx.Client(base_url=f"http://{target}:{port}", trust_env=False, timeout=1) as client:
                deadline = time.monotonic() + 10
                while True:
                    try:
                        response = client.get("/healthz")
                        break
                    except httpx.ConnectError:
                        assert process.poll() is None and time.monotonic() < deadline
                        time.sleep(0.03)
                assert response.status_code == 200
                assert client.get("/healthz", headers={"Host": "undeclared.example"}).status_code == 400
        finally:
            process.terminate()
            process.wait(10)


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        ("HTTPS://Bridge.Example.Test:443/", ("https://bridge.example.test", "bridge.example.test")),
        ("http://[2001:0db8::11]:80", ("http://[2001:db8::11]", "2001:db8::11")),
        ("https://[::1]:8043", ("https://[::1]:8043", "::1")),
    ],
)
def test_public_origin_serialization(configured, expected):
    assert parse_public_origin(configured) == expected


@pytest.mark.parametrize(
    "configured",
    [
        "https://good.test/path",
        "https://good.test/?",
        "https://good.test#fragment",
        "https://user@good.test",
        "https://good.test//",
        "https://good.test:65536",
    ],
)
def test_public_origin_rejects_non_origins(configured):
    with pytest.raises(ValueError):
        parse_public_origin(configured)


async def test_cli_proxy_origin_accepts_browser_login(tmp_path, monkeypatch):
    password = "disposable proxy test password"
    store_admin(SecretFiles(private_dir(tmp_path / "secrets")), password)
    monkeypatch.setenv("TAPO_PUBLIC_ORIGIN", "https://Bridge.Review.Test:443")
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(cli.os, "umask", lambda mode: 0o077)
    monkeypatch.setattr(sys, "argv", ["tapo-bridge", "--state", str(tmp_path), "serve"])
    monkeypatch.setattr(cli, "create_app", lambda *a, **kw: create_app(*a, start_workers=False, **kw))
    startup = {}
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kwargs: startup.update(app=app))
    cli.main()
    app = startup["app"]
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://bridge.review.test"
        ) as client:
            headers = {"X-Tapo-Request": "1", "Origin": "https://bridge.review.test"}
            response = await client.post("/api/login", json={"password": password}, headers=headers)
            assert response.status_code == 200
            cookie = response.headers["Set-Cookie"].lower()
            assert all(flag in cookie for flag in ("secure", "httponly", "samesite=strict"))
            assert (await client.get("/api/overview")).status_code == 200
            headers["Origin"] = "https://elsewhere.test"
            assert (await client.post("/api/logout", headers=headers)).status_code == 403
