"""Offline capability contract checked inside a candidate virtual environment."""

import asyncio
import inspect
import sys
from dataclasses import fields
from importlib.metadata import requires, version

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


def requirement():
    for value in requires("tapo-cloud-bridge") or ():
        dependency = Requirement(value)
        if canonicalize_name(dependency.name) == "ontapo":
            return dependency.specifier
    raise RuntimeError("no_ontapo_contract")


async def verify(expected):
    import ontapo
    from ontapo import Camera, Clip, Device, OnTapo, Orientation, Preset, SDCard
    from ontapo.tsdemux import extract_g711_audio

    import tapo_bridge.app

    from .cameras import BASE, READINGS
    from .cloud import Cloud

    if version("ontapo") != expected or expected not in requirement():
        raise ValueError("version_contract")
    for name in (
        "AuthError",
        "CloudError",
        "DeviceError",
        "MFARequired",
        "OnTapoError",
        "RelayError",
        "Unauthorized",
    ):
        if not issubclass(getattr(ontapo, name), Exception):
            raise TypeError("errors")
    # Bind the actual calls made by the adapter. This catches removed keyword
    # arguments even when an upstream release retains the method name.
    session_calls = {
        "login": (("fixture@example.test", "offline"), {}),
        "from_dict": (({},), {}),
    }
    for method, (args, kwargs) in session_calls.items():
        inspect.signature(getattr(OnTapo, method)).bind(*args, **kwargs)
    device_calls = {name: ((), {}) for name in (BASE | READINGS).values()}
    device_calls.update(
        {
            "search_day": (("20260101",), {"as_utc": True}),
            "recording_dates": (("20260101", "20260102"), {}),
            "download": ((Clip.from_unix(100, 110, 2), "fixture.ts"), {"retries": 0}),
            "live_preview": (("fixture.ts", 4), {"resolution": "VGA"}),
            "snapshot": (("fixture.jpg",), {"seconds": 4}),
            "move_motor": ((20, -20), {}),
            "pan": ((20,), {}),
            "tilt": ((20,), {}),
            "move_to_preset": (("1",), {}),
        }
    )
    for name, (args, kwargs) in device_calls.items():
        inspect.signature(getattr(Device, name)).bind(None, *args, **kwargs)
    for model, names in {
        Camera: {"device_id", "name", "model", "app_server"},
        Clip: {"start", "end", "video_type"},
        Orientation: {"flip_type", "rotate_type", "ldc"},
        Preset: {"id", "name"},
        SDCard: {
            "state",
            "total_bytes",
            "free_bytes",
            "recording_since",
            "write_protected",
            "read_only",
        },
    }.items():
        if not names <= {field.name for field in fields(model)}:
            raise TypeError("model_contract")
    for attribute in ("healthy", "present", "used_bytes", "percent_used"):
        getattr(SDCard("normal"), attribute)
    if len(extract_g711_audio(b"")) != 3:
        raise ValueError("audio_contract")
    async with OnTapo.from_dict(
        {"token": "offline-fixture", "refreshToken": "offline-refresh"}
    ) as session:
        for method, args, kwargs in [
            ("cameras", (), {}),
            ("refresh", (), {}),
            ("send_mfa_code", (2,), {}),
            ("submit_mfa", ("123456", 2), {}),
            ("device", ("fixture",), {"name": "Fixture"}),
        ]:
            inspect.signature(getattr(session, method)).bind(*args, **kwargs)
        if session.to_dict()["refreshToken"] != "offline-refresh":
            raise ValueError("session_contract")
        if not isinstance(session.device("fixture", name="Fixture"), Device):
            raise TypeError("device_contract")
    if Cloud is None or not callable(tapo_bridge.app.create_app):
        raise TypeError("bridge_import")


if __name__ == "__main__":
    try:
        asyncio.run(verify(sys.argv[1]))
    except Exception:
        sys.exit(1)
