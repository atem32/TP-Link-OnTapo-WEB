import asyncio
import json
import re
import sys
import time
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Literal

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import (
    InvalidSdistFilename,
    InvalidWheelFilename,
    parse_sdist_filename,
    parse_wheel_filename,
)
from packaging.version import InvalidVersion, Version
from pydantic import Field

from . import ontapo_index as index
from .config import Input
from .errors import BridgeError
from .ontapo_compat import requirement

SOCKET = Path("/run/tapo-ontapo-update.sock")
AUDIT = Path("/var/lib/tapo-ontapo")
CATALOG_TTL = 900
AUTO_INTERVAL = 86400


class UpdatePolicy(Input):
    mode: Literal["manual", "patch", "stable"] = "manual"
    prereleases: bool = False


class InstallLibrary(Input):
    version: str = Field(max_length=64)
    confirmed: Literal[True]


def allows_python(specifier):
    try:
        return not specifier or ".".join(map(str, sys.version_info[:3])) in SpecifierSet(specifier)
    except (InvalidSpecifier, TypeError):
        return False


def listing(data, include_pre):
    versions = set()
    wheels = {}
    for value in data.get("versions", []):
        try:
            if index.canonical_version(value):
                versions.add(Version(value))
        except InvalidVersion:
            continue
    for item in data.get("files", []):
        if not isinstance(item, dict):
            continue
        name = item.get("filename", "")
        try:
            if name.endswith(".whl"):
                project, parsed, _, _ = parse_wheel_filename(name)
            else:
                project, parsed = parse_sdist_filename(name)
        except (InvalidSdistFilename, InvalidWheelFilename, AttributeError):
            continue
        if project != "ontapo" or not index.canonical_version(str(parsed)):
            continue
        versions.add(parsed)
        if index.wheel_filename(str(parsed), name):
            reason = None
            if item.get("yanked", False) is not False:
                reason = "ontapo_yanked"
            elif not allows_python(item.get("requires-python")):
                reason = "ontapo_python_incompatible"
            wheels[parsed] = reason
    return [
        {
            "version": str(item),
            "prerelease": item.is_prerelease,
            "eligible": item in wheels and wheels[item] is None,
            "reason": wheels.get(item, "ontapo_wheel_unavailable"),
        }
        for item in sorted(versions, reverse=True)
        if include_pre or not item.is_prerelease
    ]


def newest(rows, installed, mode):
    if mode == "manual":
        return None
    current = Version(installed)
    for row in rows:
        candidate = Version(row["version"])
        if not row["eligible"] or row["prerelease"] or candidate <= current:
            continue
        if mode == "patch" and (candidate.epoch, candidate.major, candidate.minor) != (
            current.epoch,
            current.major,
            current.minor,
        ):
            continue
        return row["version"]
    return None


def release_notes(text, installed, selected):
    if not text:
        return None
    headings = list(re.finditer(r"(?m)^#{1,4}\s+\[?v?(\d+(?:\.\d+)+(?:a\d+|b\d+|rc\d+)?)\b.*$", text))
    low, high = sorted((Version(installed), Version(selected)))
    notes = []
    for position, heading in enumerate(headings):
        candidate = Version(heading.group(1))
        if (low < candidate <= high) or (low == high == candidate):
            end = headings[position + 1].start() if position + 1 < len(headings) else len(text)
            notes.append(text[heading.start() : end].rstrip())
    return "\n\n".join(notes)[:18_000] or None


def dependency_conflicts(requirements):
    conflicts = []
    if requirements is not None and not isinstance(requirements, list):
        return ["metadata"]
    for value in requirements or []:
        try:
            requirement = Requirement(value)
            if requirement.marker and not requirement.marker.evaluate({"extra": ""}):
                continue
            if requirement.url or version(requirement.name) not in requirement.specifier:
                conflicts.append(requirement.name)
        except PackageNotFoundError:
            conflicts.append(requirement.name)
        except (InvalidRequirement, TypeError):
            conflicts.append("metadata")
    return conflicts


class OntapoManager:
    def __init__(self, db, socket_path=SOCKET, audit=AUDIT):
        self.db = db
        self.socket = socket_path
        self.audit = audit
        self.installed = version("ontapo")
        self.bridge = version("tapo-cloud-bridge")
        self.payload = None
        self.checked = 0
        self.lock = asyncio.Lock()

    def policy(self):
        return UpdatePolicy.model_validate(self.db.get("ontapo_policy", {}))

    def set_policy(self, policy):
        previous = self.policy()
        self.db.put("ontapo_policy", policy.model_dump())
        if policy.mode != previous.mode:
            self.db.put("ontapo_automatic_check", 0)

    def stored(self, name, default):
        try:
            with (self.audit / f"{name}.json").open("rb") as handle:
                data = handle.read(index.MAX_METADATA + 1)
            if len(data) > index.MAX_METADATA:
                return default
            parsed = json.loads(data)
            if name == "history":
                return (
                    [item for item in parsed if isinstance(item, dict)]
                    if isinstance(parsed, list)
                    else default
                )
            return parsed if isinstance(parsed, dict) else default
        except (OSError, ValueError):
            return default

    def summary(self):
        status = self.stored("status", None)
        return {
            "installed": self.installed,
            "bridge": self.bridge,
            "mode": self.policy().mode,
            "prereleases": self.policy().prereleases,
            "helper": self.socket.is_socket(),
            "selected": self.stored("selection", {}).get("version"),
            "job": status,
            "history": self.stored("history", []),
            "checked": self.checked or None,
        }

    async def versions(self, *, force=False):
        async with self.lock:
            now = int(time.time())
            freshness = 20 if force else CATALOG_TTL
            if self.payload is None or now - self.checked >= freshness:
                try:
                    self.payload = await asyncio.to_thread(index.catalog)
                except index.IndexErrorCode as exc:
                    raise BridgeError(str(exc)) from None
                self.checked = now
            rows = listing(self.payload, self.policy().prereleases)
            contract = requirement()
            for row in rows:
                if Version(row["version"]) not in contract:
                    row.update(eligible=False, reason="ontapo_incompatible")
        available = next(
            (
                row["version"]
                for row in rows
                if row["eligible"] and Version(row["version"]) > Version(self.installed)
            ),
            None,
        )
        return {"releases": rows, "available": available, "checked": self.checked}

    async def notes(self, selected):
        if not index.canonical_version(selected):
            raise BridgeError("ontapo_invalid_version")
        try:
            payload = await asyncio.to_thread(index.release, selected)
        except index.IndexErrorCode as exc:
            raise BridgeError(str(exc)) from None
        older, newer = sorted((selected, self.installed), key=Version)
        try:
            text = await asyncio.to_thread(index.upstream_notes, newer)
        except index.IndexErrorCode:
            text = None
        notes = release_notes(text, self.installed, selected)
        conflicts = dependency_conflicts(payload["info"].get("requires_dist"))
        try:
            index.artifact(selected, payload)
            eligible = (
                allows_python(payload["info"].get("requires_python"))
                and not conflicts
                and Version(selected) in requirement()
            )
        except index.IndexErrorCode:
            eligible = False
        return {
            "version": selected,
            "eligible": eligible,
            "conflicts": conflicts,
            "notes": notes,
            "description": None if notes else str(payload["info"].get("description") or "")[:12_000],
            "pypi": f"https://pypi.org/project/ontapo/{selected}/",
            "compare": f"{index.UPSTREAM}/compare/v{older}...v{newer}" if older != newer else None,
        }

    async def enqueue(self, selected, requested="manual"):
        if not self.socket.is_socket():
            raise BridgeError("ontapo_helper_unavailable")
        if not index.canonical_version(selected):
            raise BridgeError("ontapo_invalid_version")
        rows = (await self.versions())["releases"]
        candidate = next((row for row in rows if row["version"] == selected), None)
        if not candidate or not candidate["eligible"]:
            raise BridgeError(candidate["reason"] if candidate else "ontapo_release_missing")
        try:
            async with asyncio.timeout(6):
                reader, writer = await asyncio.open_unix_connection(self.socket, limit=2048)
                try:
                    writer.write(
                        json.dumps({"version": selected, "requested": requested}).encode() + b"\n"
                    )
                    await writer.drain()
                    reply = json.loads(await reader.readline())
                finally:
                    writer.close()
                    await writer.wait_closed()
        except (OSError, ValueError, TimeoutError):
            raise BridgeError("ontapo_helper_unavailable") from None
        if not isinstance(reply, dict):
            raise BridgeError("ontapo_helper_unavailable")
        if "error" in reply:
            code = reply["error"]
            allowed = {
                "ontapo_update_busy",
                "ontapo_invalid_request",
                "ontapo_installation_unsupported",
                "ontapo_helper_unavailable",
            }
            raise BridgeError(code if code in allowed else "ontapo_helper_unavailable")
        return reply

    async def automatic(self, maintenance):
        while True:
            await asyncio.sleep(60)
            policy = self.policy()
            now = int(time.time())
            if policy.mode == "manual" or maintenance.exists() or not self.socket.is_socket():
                continue
            if now - self.db.get("ontapo_automatic_check", 0) < AUTO_INTERVAL:
                continue
            self.db.put("ontapo_automatic_check", now)
            try:
                available = await self.versions()
                candidate = newest(available["releases"], self.installed, policy.mode)
                history = self.stored("history", [])
                previously_failed = any(
                    item.get("to") == candidate
                    and item.get("bridge") == self.bridge
                    and item.get("state") in {"failed", "rolled_back"}
                    and item.get("reason") != "ontapo_queue_busy"
                    for item in history
                )
                if candidate and not previously_failed:
                    await self.enqueue(candidate, policy.mode)
            except BridgeError as exc:
                self.db.event("WARNING", exc.code)
