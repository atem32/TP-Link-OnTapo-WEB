import importlib.util
from pathlib import Path

import pytest


@pytest.fixture
def broker(tmp_path, monkeypatch):
    location = Path(__file__).parents[1] / "deploy/ontapo_update.py"
    # The installed layout puts the shared stdlib-only PyPI adapter beside the controller.
    source = tmp_path / "helper"
    source.mkdir()
    module_path = source / location.name
    module_path.write_bytes(location.read_bytes())
    adapter = location.parents[1] / "tapo_bridge/ontapo_index.py"
    (source / "ontapo_index.py").write_bytes(adapter.read_bytes())
    spec = importlib.util.spec_from_file_location("broker_fixture", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    app = tmp_path / "opt"
    release = app / "releases/release.test"
    env = release / "environments/base"
    env.mkdir(parents=True)
    (release / "venv").symlink_to("environments/base")
    (app / "current").symlink_to(release)
    state = tmp_path / "state"
    state.mkdir()
    app_state = tmp_path / "database"
    app_state.mkdir()
    monkeypatch.setattr(module, "APP_ROOT", app)
    monkeypatch.setattr(module, "APP_STATE", app_state)
    monkeypatch.setattr(module, "STATE", state)
    monkeypatch.setattr(module, "trusted_release", lambda value: Path(value).resolve())
    monkeypatch.setattr(module, "drain", lambda: None)
    monkeypatch.setattr(module, "installed", lambda path, name: "0.1.0" if name == "ontapo" else "0.3.0")

    def create_stage(release, source, target, version):
        assert source == env
        assert target != source
        target.mkdir()

    monkeypatch.setattr(module, "stage_environment", create_stage)
    return module, release, state


@pytest.mark.skipif(__import__("os").geteuid() != 0, reason="Controller ownership guards require UID 0")
@pytest.mark.parametrize("good", [True, False])
def test_transaction_switch_and_health_rollback(broker, monkeypatch, good):
    module, release, state = broker
    actions = []
    monkeypatch.setattr(module, "systemctl", lambda *args, **kwargs: actions.append(args) or True)
    monkeypatch.setattr(module, "healthy", lambda version: good or version == "0.1.0")
    job = module.job_for("0.1.1", "manual")
    module.write("transaction", job, 0o600)
    if good:
        module.activate(job)
        assert module.read("selection") == {"version": "0.1.1"}
        assert (release / "venv").resolve().name == job["new_env"]
        assert module.read("history")[0]["state"] == "succeeded"
    else:
        with pytest.raises(module.UpdateError, match="ontapo_health_failed"):
            module.activate(job)
        module.restore(live=True, reason="ontapo_health_failed")
        assert module.read("selection") is None
        assert (release / "venv").resolve().name == "base"
        assert module.read("history")[0]["state"] == "rolled_back"
        assert actions[-1] == ("restart", module.UNIT)
    assert not (module.APP_STATE / ".maintenance").exists()
    assert not (state / "transaction.json").exists()


@pytest.mark.skipif(__import__("os").geteuid() != 0, reason="Controller ownership guards require UID 0")
def test_recovery_after_interruption_keeps_selected_version(broker, monkeypatch):
    module, release, _ = broker
    job = module.job_for("0.1.1", "patch")
    job["phase"] = "switching"
    module.write("transaction", job, 0o600)
    module.write("selection", {"version": "0.1.0"})
    (module.APP_STATE / ".maintenance").touch()
    (release / "environments" / job["new_env"]).mkdir()
    module.switch(release, job["new_env"])
    monkeypatch.setattr(
        module, "systemctl", lambda *args: pytest.fail("boot recovery must not start a systemd unit")
    )
    module.restore(live=False)
    assert module.read("selection") == {"version": "0.1.0"}
    assert module.read("history")[0]["reason"] == "ontapo_interrupted"
    assert not (release / "environments" / job["new_env"]).exists()


@pytest.mark.skipif(__import__("os").geteuid() != 0, reason="Controller ownership guards require UID 0")
def test_application_release_preservation_is_transactional(broker, monkeypatch):
    module, release, _ = broker
    previous = release / "environments/base"
    calls = []

    def incompatible(target_release, source, target, version):
        calls.append((target_release, source, version))
        target.mkdir()
        raise module.UpdateError("ontapo_compatibility_failed")

    monkeypatch.setattr(module, "stage_environment", incompatible)
    with pytest.raises(module.UpdateError, match="ontapo_compatibility_failed"):
        module.preserve(release, "0.1.1")
    assert calls == [(release, previous, "0.1.1")]
    assert (release / "venv").resolve() == previous
    assert list((release / "environments").iterdir()) == [previous]

    def compatible(target_release, source, target, version):
        assert (target_release, source, version) == (release, previous, "0.1.1")
        target.mkdir()

    monkeypatch.setattr(module, "stage_environment", compatible)
    module.preserve(release, "0.1.1")
    assert (release / "venv").resolve() != previous
    assert previous.is_dir()


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("# not configured", "http://127.0.0.1:8080/healthz"),
        ('TAPO_BIND = "0.0.0.0"\nTAPO_PORT=8080\nTAPO_PORT = "18081"', "http://127.0.0.1:18081/healthz"),
        ("TAPO_BIND='::'\nTAPO_PORT='8091'", "http://[::1]:8091/healthz"),
        ('TAPO_BIND="2001:db8::4"\nTAPO_PORT="8010"', "http://[2001:db8::4]:8010/healthz"),
    ],
)
def test_controller_uses_configured_listener_for_health(broker, tmp_path, content, expected):
    module, _, _ = broker
    env = tmp_path / "bridge.env"
    env.write_text(content)
    assert module.health_endpoint(env) == expected
