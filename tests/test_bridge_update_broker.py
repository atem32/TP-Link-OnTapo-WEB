"""Offline regression checks for the constrained privileged Bridge updater."""

import hashlib
import importlib.util
import json
import os
from pathlib import Path

import pytest

MODULE = Path(__file__).parents[1] / "deploy/bridge_update.py"
spec = importlib.util.spec_from_file_location("bridge_update_broker_fixture", MODULE)
broker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(broker)
ROOT_ONLY = pytest.mark.skipif(os.geteuid() != 0, reason="Root ownership checks require UID 0")
TOKEN = "a" * 32


def as_request(value):
    return broker.request_object(json.dumps(value).encode() + b"\n")


@pytest.mark.parametrize(
    "value",
    [
        {"action": "check", "url": "https://evil.invalid"},
        {"action": "update", "version": "0.5.3", "confirmed": 1, "nonce": TOKEN},
        {"action": "update", "version": "v0.5.3", "confirmed": True, "nonce": TOKEN},
        {"action": "rollback", "version": "../../etc/passwd", "confirmed": True, "nonce": TOKEN},
        {"action": "update", "version": "0.5.3", "confirmed": True, "nonce": TOKEN, "sha256": TOKEN},
        {"action": "update", "version": "0.5.3", "confirmed": True, "nonce": TOKEN, "password": "no"},
        {"action": "update", "version": "0.5.3", "confirmed": True, "nonce": "x"},
        {"action": ["status"]},
    ],
)
def test_request_rejects_noncanonical_shape(value):
    with pytest.raises(broker.BrokerError):
        as_request(value)


def test_request_bound_and_duplicate_keys():
    for payload in (b'{"action":"status"}', b'{"action":"status","action":"check"}\n', b"x" * 4097):
        with pytest.raises(broker.BrokerError):
            broker.request_object(payload)
    assert as_request({"action": "status"}) == {"action": "status"}
    assert (
        as_request({"action": "update", "version": "0.5.3", "confirmed": True, "nonce": TOKEN})[
            "version"
        ]
        == "0.5.3"
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/x",
        "https://evil.invalid/x",
        "https://github.com:444/x",
        "https://github.com@evil.invalid/x",
        "https://a@github.com/x",
    ],
)
def test_url_allowlist(url):
    with pytest.raises(broker.BrokerError):
        broker.assert_url(url)
    assert broker.assert_url("https://release-assets.githubusercontent.com/assets/test") is None


def metadata_fixture(version, archive, manifest):
    assets = []
    for name, value in zip(broker.asset_names(version), (archive, manifest), strict=True):
        assets.append(
            {
                "name": name,
                "state": "uploaded",
                "size": len(value),
                "digest": "sha256:" + hashlib.sha256(value).hexdigest(),
                "browser_download_url": f"{broker.GITHUB}/v{version}/{name}",
            }
        )
    return {
        "draft": False,
        "prerelease": False,
        "tag_name": "v" + version,
        "html_url": f"https://github.com/{broker.REPO}/releases/tag/v{version}",
        "body": "Release notes",
        "assets": assets,
    }


def mock_download(monkeypatch, metadata, assets=None):
    if assets is None:
        assets = {}
    seen = []

    def download(url, output, maximum):
        broker.assert_url(url)
        seen.append(url)
        payload = (
            json.dumps(metadata).encode()
            if url.startswith(broker.API)
            else assets[url.rsplit("/", 1)[1]]
        )
        assert len(payload) <= maximum
        output.write(payload)
        return hashlib.sha256(payload).hexdigest()

    monkeypatch.setattr(broker, "download", download)
    return seen


@pytest.mark.parametrize(
    "change", ["prerelease", "draft", "tag", "duplicate", "url", "oversize", "digest"]
)
def test_official_release_metadata_is_strict(monkeypatch, change):
    version = "0.5.3"
    metadata = metadata_fixture(version, b"archive", b"manifest")
    if change in ("prerelease", "draft"):
        metadata[change] = True
    elif change == "tag":
        metadata["tag_name"] = "v0.5.4"
    elif change == "duplicate":
        metadata["assets"].append(metadata["assets"][0].copy())
    elif change == "url":
        metadata["assets"][0]["browser_download_url"] = "https://evil.invalid/archive"
    elif change == "oversize":
        metadata["assets"][0]["size"] = broker.MAX_ARCHIVE + 1
    else:
        metadata["assets"][0]["digest"] = "md5:bad"
    mock_download(monkeypatch, metadata)
    with pytest.raises(broker.BrokerError):
        broker.release_metadata(version)


def manifest_for(version, archive):
    return (
        hashlib.sha256(archive).hexdigest() + "  ./" + broker.asset_names(version)[0] + "\n"
    ).encode()


def test_download_verifies_manifest_and_github_digest(tmp_path, monkeypatch):
    version = "0.5.3"
    archive = b"synthetic release"
    checksum = manifest_for(version, archive)
    metadata = metadata_fixture(version, archive, checksum)
    names = broker.asset_names(version)
    seen = mock_download(monkeypatch, metadata, dict(zip(names, (archive, checksum), strict=True)))
    destination = tmp_path / "ok"
    destination.mkdir()
    path, digest = broker.stage_package(version, "github", destination)
    assert path.read_bytes() == archive and digest == hashlib.sha256(archive).hexdigest()
    assert seen == [
        f"{broker.API}/releases/tags/v{version}",
        f"{broker.GITHUB}/v{version}/SHA256SUMS",
        f"{broker.GITHUB}/v{version}/{names[0]}",
    ]
    metadata["assets"][0]["digest"] = "sha256:" + "0" * 64
    destination = tmp_path / "bad"
    destination.mkdir()
    with pytest.raises(broker.BrokerError, match="bridge_checksum_invalid"):
        broker.stage_package(version, "github", destination)


@pytest.mark.parametrize("repo", ["atem32/TP-Link-Ontapo-WEB", "ATEM32/tp-link-ontapo-web"])
def test_repository_case_change_preserves_verified_asset_download(tmp_path, monkeypatch, repo):
    version = "0.5.5"
    archive = b"synthetic release"
    checksum = manifest_for(version, archive)
    metadata = metadata_fixture(version, archive, checksum)
    metadata["html_url"] = metadata["html_url"].replace(broker.REPO, repo)
    for asset in metadata["assets"]:
        asset["browser_download_url"] = asset["browser_download_url"].replace(broker.REPO, repo)
    names = broker.asset_names(version)
    seen = mock_download(monkeypatch, metadata, dict(zip(names, (archive, checksum), strict=True)))
    monkeypatch.setattr(broker, "staged_versions", lambda: [])
    assert broker.select_available("0.5.4")[:2] == (version, "github")
    destination = tmp_path / "ok"
    destination.mkdir()
    path, digest = broker.stage_package(version, "github", destination)
    assert path.read_bytes() == archive and digest == hashlib.sha256(archive).hexdigest()
    assert seen == [
        f"{broker.API}/releases/latest",
        f"{broker.API}/releases/tags/v{version}",
        f"https://github.com/{repo}/releases/download/v{version}/SHA256SUMS",
        f"https://github.com/{repo}/releases/download/v{version}/{names[0]}",
    ]


@pytest.mark.parametrize("field", ["html_url", "browser_download_url"])
@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("https://", "http://"),
        ("github.com/", "github.com.evil.invalid/"),
        ("github.com/", "github.com:443/"),
        ("github.com/", "user@github.com/"),
        ("atem32/", "other/"),
        ("TP-Link-OnTapo-WEB/", "TP-Link-OnTapo-WEB-other/"),
        ("TP-Link-OnTapo-WEB/", "TP-LinK-OnTapo-WEB/"),
        ("TP-Link-OnTapo-WEB/", "TP-Link-OnTapo-WEB/../"),
        ("/releases/", "/RELEASES/"),
        ("/v0.5.5", "/V0.5.5"),
        ("/v0.5.5", "/v0.5.6"),
        ("/releases/", "/releases/?unused="),
        ("/releases/", "/releases/#unused"),
    ],
)
def test_repository_case_exception_does_not_relax_other_url_parts(monkeypatch, field, old, new):
    version = "0.5.5"
    metadata = metadata_fixture(version, b"archive", b"manifest")
    target = metadata if field == "html_url" else metadata["assets"][0]
    assert old in target[field]
    target[field] = target[field].replace(old, new, 1)
    mock_download(monkeypatch, metadata)
    with pytest.raises(broker.BrokerError, match="bridge_release_invalid"):
        broker.release_metadata(version)


def test_archive_filename_is_still_case_sensitive(monkeypatch):
    metadata = metadata_fixture("0.5.5", b"archive", b"manifest")
    asset = metadata["assets"][0]
    asset["browser_download_url"] = asset["browser_download_url"].replace(".tar.gz", ".TAR.GZ")
    mock_download(monkeypatch, metadata)
    with pytest.raises(broker.BrokerError, match="bridge_release_invalid"):
        broker.release_metadata("0.5.5")


@pytest.fixture
def local(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr(broker, "STATE", state)
    broker.prepare_state()
    return state


@ROOT_ONLY
def test_stage_requires_root_owned_private_files_and_no_symlinks(local, tmp_path):
    version = "0.5.3"
    stage = local / "staged" / version
    stage.mkdir(mode=0o700)
    name, manifest = broker.asset_names(version)
    archive = b"fixture"
    (stage / name).write_bytes(archive)
    (stage / manifest).write_bytes(manifest_for(version, archive))
    for file in stage.iterdir():
        file.chmod(0o600)
    assert broker.staged_versions() == [version]
    destination = tmp_path / "destination"
    destination.mkdir()
    assert broker.stage_package(version, "staged", destination)[0].read_bytes() == archive
    (stage / name).chmod(0o660)
    assert broker.staged_versions() == []
    (stage / name).unlink()
    (stage / name).symlink_to(tmp_path / "outside")
    (tmp_path / "outside").write_bytes(archive)
    (tmp_path / "outside").chmod(0o600)
    destination = tmp_path / "bad"
    destination.mkdir()
    with pytest.raises((broker.BrokerError, OSError)):
        broker.stage_package(version, "staged", destination)


@ROOT_ONLY
def test_one_use_nonce_target_and_version_guard(local):
    nonce = broker.challenge("0.5.2", "0.5.1", "0.5.3", "staged")
    request = as_request({"action": "update", "version": "0.5.3", "confirmed": True, "nonce": nonce})
    assert broker.consume(request, "0.5.2", "0.5.1")["source"] == "staged"
    with pytest.raises(broker.BrokerError, match="bridge_confirmation_expired"):
        broker.consume(request, "0.5.2", "0.5.1")
    nonce = broker.challenge("0.5.2", "0.5.1", "0.5.3", "staged")
    request["nonce"] = nonce
    with pytest.raises(broker.BrokerError, match="bridge_confirmation_expired"):
        broker.consume(request, "0.5.3", "0.5.2")
    nonce = broker.challenge("0.5.2", "0.5.1", "0.5.3", "staged")
    request.update(nonce=nonce, version="0.5.4")
    with pytest.raises(broker.BrokerError, match="bridge_confirmation_expired"):
        broker.consume(request, "0.5.2", "0.5.1")


@ROOT_ONLY
def test_status_is_passive_and_reports_interrupted(local, monkeypatch):
    monkeypatch.setattr(broker, "versions", lambda: ("0.5.2", "0.5.1"))
    monkeypatch.setattr(broker, "release_metadata", lambda: pytest.fail("status must not use network"))
    broker.state_write("status.json", broker.answer(state="running", current="0.5.2"))
    values = []
    broker.dispatch({"action": "status"}, values.append)
    assert values[0]["state"] == "interrupted" and values[0]["previous"] == "0.5.1"
    assert values[0]["nonce"]


@ROOT_ONLY
def test_installer_response_precedes_execution_and_state_is_persisted(local, tmp_path, monkeypatch):
    target = tmp_path / "release.fixture"
    (target / "deploy").mkdir(parents=True)
    installer = target / "deploy/install.sh"
    installer.write_text("#!/bin/sh\n")
    installer.chmod(0o755)
    current = ["0.5.2", "0.5.1"]
    monkeypatch.setattr(broker, "release", lambda _: (target, current[0]))
    monkeypatch.setattr(broker, "versions", lambda: tuple(current))
    values = []

    def execute(command, environment):
        assert values and values[0]["state"] == "running"
        assert command == ["/bin/bash", str(installer), "--rollback"]
        assert environment["TAPO_EXPECT_CURRENT"] == "0.5.2"
        assert environment["TAPO_EXPECT_TARGET"] == "0.5.1"
        assert environment["TAPO_DEPLOY_INHERITED_LOCK"] == "1"
        current[:] = ["0.5.1", "0.5.2"]
        return broker.subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(broker, "run_installer", execute)
    request = {"action": "rollback", "version": "0.5.1"}
    item = {"available": None, "source": None}
    broker.launch(request, *current, item, values.append)
    assert len(values) == 1
    status = broker.state_read("status.json", {})
    assert status["state"] == "success" and status["current"] == "0.5.1"


@ROOT_ONLY
def test_stage_rejects_hardlink_and_nonce_expiry(local, tmp_path):
    version = "0.5.3"
    stage = local / "staged" / version
    stage.mkdir(mode=0o700)
    name, manifest = broker.asset_names(version)
    outside = tmp_path / "outside"
    outside.write_bytes(b"fixture")
    outside.chmod(0o600)
    os.link(outside, stage / name)
    (stage / manifest).write_bytes(manifest_for(version, b"fixture"))
    (stage / manifest).chmod(0o600)
    assert broker.staged_versions() == []
    nonce = broker.challenge("0.5.2", "0.5.1", "0.5.3", "staged")
    records = broker.state_read("challenges.json", {})
    records[nonce]["expires"] = 0
    broker.state_write("challenges.json", records, mode=0o600)
    request = as_request({"action": "update", "version": version, "confirmed": True, "nonce": nonce})
    with pytest.raises(broker.BrokerError, match="bridge_confirmation_expired"):
        broker.consume(request, "0.5.2", "0.5.1")


def test_metadata_cannot_redirect_even_to_an_allowed_artifact_host():
    from urllib.request import Request

    url = broker.API + "/releases/latest"
    with pytest.raises(broker.BrokerError, match="bridge_download_untrusted"):
        broker.Redirects(metadata=True).redirect_request(
            Request(url), None, 302, "redirect", {}, "https://objects.githubusercontent.com/fixture"
        )


@ROOT_ONLY
def test_check_selects_staged_fallback_and_persists_nonce(local, monkeypatch):
    stage = local / "staged/0.5.3"
    stage.mkdir(mode=0o700)
    archive, manifest = broker.asset_names("0.5.3")
    (stage / archive).write_bytes(b"fixture")
    (stage / manifest).write_bytes(manifest_for("0.5.3", b"fixture"))
    for item in stage.iterdir():
        item.chmod(0o600)

    def offline(*_):
        pytest.fail("A newer root-stage must take precedence, without any GitHub network request")

    monkeypatch.setattr(broker, "release_metadata", offline)
    monkeypatch.setattr(broker, "versions", lambda: ("0.5.2", "0.5.1"))
    values = []
    broker.dispatch({"action": "check"}, values.append)
    result = values[-1]
    assert result["available"] == "0.5.3" and result["source"] == "staged"
    assert result["helper"] is True and result["nonce"]
    assert broker.state_read("status.json", {})["nonce"] is None


@ROOT_ONLY
def test_actual_inherited_lock_descriptor_and_bounded_log(local, tmp_path):
    import subprocess
    import sys

    # A clean subprocess ensures inherited descriptor 9 is not occupied by
    # pytest internals. This is a local synthetic runner, not an installer.
    code = """
import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('fixture', sys.argv[1])
broker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(broker)
broker.STATE = Path(sys.argv[2])
broker.MAX_LOG = 64
lock = Path(sys.argv[3])
with broker.locked(lock, inherited=True):
    broker.run_installer(['/bin/bash', '-c', 'flock -n 9 && printf "%01024d" 0'],
                         {'PATH':'/usr/bin:/bin'})
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(MODULE), str(local), str(tmp_path / "lock")],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    log = local / "installer.log"
    assert log.stat().st_mode & 0o777 == 0o600
    assert len(log.read_bytes()) <= 100
    assert b"Output truncated" in log.read_bytes()
