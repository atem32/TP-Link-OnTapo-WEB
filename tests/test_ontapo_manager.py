import asyncio
import json

import httpx
import pytest

from tapo_bridge.app import create_app
from tapo_bridge.config import private_dir
from tapo_bridge.ontapo_index import IndexErrorCode, artifact, wheel_filename
from tapo_bridge.ontapo_manager import OntapoManager, UpdatePolicy, listing, newest, release_notes
from tapo_bridge.security import SecretFiles, store_admin

ADMIN = "ontapo manager test admin password"
HEADERS = {"X-Tapo-Request": "1"}


def file(version, *, yanked=False, python=">=3.11"):
    return {
        "filename": f"ontapo-{version}-py3-none-any.whl",
        "yanked": yanked,
        "requires-python": python,
    }


CATALOG = {
    "versions": ["0.0.9", "0.1.0", "0.1.1", "0.2.0", "0.2.1", "0.3.0", "1.0.0rc1"],
    "files": [
        file("0.0.9"),
        file("0.1.0"),
        file("0.1.1"),
        file("0.2.0"),
        file("0.2.1", yanked="withdrawn"),
        file("0.3.0", python=">=3.14"),
        file("1.0.0rc1"),
    ],
}


def metadata(selected):
    filename = f"ontapo-{selected}-py3-none-any.whl"
    return {
        "info": {
            "name": "ontapo",
            "version": selected,
            "requires_python": ">=3.11",
            "requires_dist": ["httpx>=0.27"],
            "description": "PyPI description",
        },
        "urls": [
            {
                "filename": filename,
                "url": f"https://files.pythonhosted.org/packages/{filename}",
                "digests": {"sha256": "1" * 64},
                "yanked": False,
            }
        ],
    }


def test_catalog_modes_and_version_order():
    stable = listing(CATALOG, False)
    shown = listing(CATALOG, True)
    assert shown[0]["version"] == "1.0.0rc1"
    assert all(not row["prerelease"] for row in stable)
    assert newest(shown, "0.1.0", "manual") is None
    assert newest(shown, "0.1.0", "patch") == "0.1.1"
    assert newest(shown, "0.1.0", "stable") == "0.2.0"
    assert newest(shown, "0.2.0", "stable") is None
    assert {row["version"]: row["reason"] for row in shown}["0.2.1"] == "ontapo_yanked"


def test_changes_for_upgrade_downgrade_and_reinstall():
    notes = "# Changelog\n\n## [v0.2.0]\nIntroduced B\n\n## 0.1.1\nFixed A\n\n## 0.1.0\nInitial"
    assert release_notes(notes, "0.1.0", "0.2.0") == "## [v0.2.0]\nIntroduced B\n\n## 0.1.1\nFixed A"
    assert release_notes(notes, "0.2.0", "0.1.0") == release_notes(notes, "0.1.0", "0.2.0")
    assert release_notes(notes, "0.1.0", "0.1.0") == "## 0.1.0\nInitial"


def test_only_verified_ontapo_wheels_are_eligible():
    official = metadata("0.1.1")
    assert artifact("0.1.1", official)[0] == "ontapo-0.1.1-py3-none-any.whl"
    assert not wheel_filename("0.1.1", "ontapo-0.1.1.tar.gz")
    for field, value, reason in [
        ("yanked", True, "ontapo_wheel_unavailable"),
        ("digests", {"sha256": "malformed"}, "ontapo_untrusted_artifact"),
        (
            "url",
            "https://files.pythonhosted.org/packages/other-0.1.1-py3-none-any.whl",
            "ontapo_untrusted_artifact",
        ),
    ]:
        invalid = metadata("0.1.1")
        invalid["urls"][0][field] = value
        with pytest.raises(IndexErrorCode, match=reason):
            artifact("0.1.1", invalid)


async def test_settings_api_preview_auth_confirmation_history_and_socket(tmp_path, monkeypatch):
    monkeypatch.setattr("tapo_bridge.ontapo_index.catalog", lambda: CATALOG)
    monkeypatch.setattr("tapo_bridge.ontapo_index.release", metadata)
    monkeypatch.setattr("tapo_bridge.ontapo_index.upstream_notes", lambda _: "## 0.1.1\nA known fix")
    vault = SecretFiles(private_dir(tmp_path / "secrets"))
    store_admin(vault, ADMIN)
    socket_path = tmp_path / "updates.sock"
    audit = private_dir(tmp_path / "audit")
    audit.joinpath("history.json").write_text(
        json.dumps([{"from": "0.1.0", "to": "0.1.1", "state": "rolled_back"}])
    )
    requests = []

    async def accept(reader, writer):
        requests.append(json.loads(await reader.readline()))
        writer.write(b'{"id":"fixture","state":"staging"}\n')
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_unix_server(accept, str(socket_path))
    async with server:
        app = create_app(tmp_path, start_workers=False)
        async with app.router.lifespan_context(app):
            app.state.ontapo.socket = socket_path
            app.state.ontapo.audit = audit
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                assert (await client.get("/api/ontapo")).status_code == 401
                assert (
                    await client.post("/api/login", json={"password": ADMIN}, headers=HEADERS)
                ).is_success
                summary = (await client.get("/api/ontapo")).json()
                assert summary["installed"] == "0.1.0" and summary["mode"] == "manual"
                assert summary["history"][0]["state"] == "rolled_back"
                assert summary["helper"]
                result = (await client.get("/api/ontapo/releases", headers=HEADERS)).json()
                assert result["available"] == "0.2.0"
                assert result["releases"][-1]["eligible"] is False
                notes = (await client.get("/api/ontapo/notes?version=0.1.1", headers=HEADERS)).json()
                assert "A known fix" in notes["notes"] and notes["eligible"]
                assert notes["compare"].endswith("v0.1.0...v0.1.1")
                assert (
                    await client.post("/api/ontapo/install", json={"version": "0.1.1"}, headers=HEADERS)
                ).status_code == 422
                preview = {"version": "1.0.0rc1", "confirmed": True}
                assert (
                    await client.post("/api/ontapo/install", json=preview, headers=HEADERS)
                ).status_code == 400
                assert requests == []
                assert (
                    await client.put(
                        "/api/ontapo/policy",
                        json={"mode": "patch", "prereleases": True},
                        headers=HEADERS,
                    )
                ).is_success
                assert (
                    await client.post("/api/ontapo/install", json=preview, headers=HEADERS)
                ).status_code == 202
                assert requests == [{"version": "1.0.0rc1", "requested": "manual"}]
                response = await client.post(
                    "/api/ontapo/install", json={"version": "0.1.0", "confirmed": True}, headers=HEADERS
                )
                assert response.status_code == 202


def test_switch_invalidates_profiles_and_preserves_delivery(storage, monkeypatch, tmp_path):
    db, vault = storage
    db.put("settings", {"poll_seconds": 55})
    vault.write("tapo", {"token": "test-auth-retained"})
    db.record_ontapo_environment("0.1.0")
    db.conn.execute(
        "INSERT INTO cameras(id,device_id,host,name,model) VALUES (1,'test','test','Test','Test')"
    )
    db.conn.execute("INSERT INTO camera_features VALUES (1,1,1,'fw','{}')")
    db.conn.execute("INSERT INTO delivered VALUES (1,123)")
    db.conn.commit()
    monkeypatch.setattr("tapo_bridge.db.sys.prefix", str(tmp_path / "new-environment"))
    db.record_ontapo_environment("0.1.1")
    assert db.get("ontapo_resurvey") is True
    assert not db.all("SELECT * FROM camera_features")
    assert db.one("SELECT start FROM delivered")["start"] == 123
    assert db.settings().poll_seconds == 55 and vault.read("tapo")["token"] == "test-auth-retained"
    assert OntapoManager(db).policy() == UpdatePolicy()


def test_hash_mismatch_never_reaches_staging(tmp_path, monkeypatch):
    from io import BytesIO

    from tapo_bridge import ontapo_index

    monkeypatch.setattr(ontapo_index, "release", metadata)
    monkeypatch.setattr(
        ontapo_index, "open_official", lambda *args, **kwargs: BytesIO(b"wrong wheel bytes")
    )
    with pytest.raises(IndexErrorCode, match="ontapo_hash_mismatch"):
        ontapo_index.download_wheel("0.1.0", tmp_path)


def test_unapproved_hosts_and_redirects_are_not_used():
    from tapo_bridge import ontapo_index

    with pytest.raises(IndexErrorCode, match="ontapo_untrusted_artifact"):
        ontapo_index.open_official("https://other.invalid/file.whl", "files.pythonhosted.org")
    assert ontapo_index.NoRedirect().redirect_request(None, None, None, None, None, None) is None


def test_incomplete_index_data_is_a_recoverable_provider_error(monkeypatch, tmp_path, storage):
    from tapo_bridge import ontapo_index

    monkeypatch.setattr(ontapo_index, "read_official", lambda *a, **k: b'{"files":null}')
    with pytest.raises(IndexErrorCode, match="ontapo_index_unavailable"):
        ontapo_index.catalog()
    with pytest.raises(IndexErrorCode, match="ontapo_index_unavailable"):
        ontapo_index.release("0.1.0")
    db, _ = storage
    manager = OntapoManager(db, audit=tmp_path)
    (tmp_path / "selection.json").write_text("null")
    (tmp_path / "history.json").write_text('[null, {"state":"failed"}]')
    assert manager.summary()["selected"] is None
    assert manager.summary()["history"] == [{"state": "failed"}]
