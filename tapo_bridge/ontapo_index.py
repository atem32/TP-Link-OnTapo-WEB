"""Bounded access to the official package index and upstream release notes.

This module also runs in the system Python used by the deployment helper.
"""

import hashlib
import json
import re
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

VERSION = re.compile(
    r"(?:[0-9]+!)?[0-9]+(?:\.[0-9]+)*(?:(?:a|b|rc)[0-9]+)?(?:\.post[0-9]+)?(?:\.dev[0-9]+)?", re.ASCII
)
DIGEST = re.compile(r"[0-9a-f]{64}")
PACKAGE = "https://pypi.org/pypi/ontapo"
INDEX = "https://pypi.org/simple/ontapo/"
UPSTREAM = "https://github.com/noriellecruz/ontapo"
CHANGELOG = "https://raw.githubusercontent.com/noriellecruz/ontapo"
MAX_METADATA = 2 * 1024 * 1024
MAX_WHEEL = 20 * 1024 * 1024


class IndexErrorCode(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def canonical_version(value):
    return isinstance(value, str) and len(value) <= 64 and bool(VERSION.fullmatch(value))


def open_official(url, host, *, accept="application/json"):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != host or parsed.query or parsed.fragment:
        raise IndexErrorCode("ontapo_untrusted_artifact")
    request = Request(url, headers={"Accept": accept, "User-Agent": "Tapo-Cloud-Bridge/ontapo-updater"})
    return build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=12)


def read_official(url, host, *, accept="application/json", missing=False):
    try:
        with open_official(url, host, accept=accept) as response:
            payload = response.read(MAX_METADATA + 1)
    except HTTPError as exc:
        if exc.code == 404 and missing:
            return None
        raise IndexErrorCode(
            "ontapo_release_missing" if exc.code == 404 else "ontapo_index_unavailable"
        ) from None
    except (OSError, URLError):
        raise IndexErrorCode("ontapo_index_unavailable") from None
    if len(payload) > MAX_METADATA:
        raise IndexErrorCode("ontapo_index_unavailable")
    return payload


def mapping(payload):
    try:
        value = json.loads(payload)
    except (ValueError, UnicodeError):
        raise IndexErrorCode("ontapo_index_unavailable") from None
    if not isinstance(value, dict):
        raise IndexErrorCode("ontapo_index_unavailable")
    return value


def catalog():
    data = mapping(read_official(INDEX, "pypi.org", accept="application/vnd.pypi.simple.v1+json"))
    if not isinstance(data.get("files"), list) or not isinstance(data.get("versions", []), list):
        raise IndexErrorCode("ontapo_index_unavailable")
    return data


def release(version):
    if not canonical_version(version):
        raise IndexErrorCode("ontapo_invalid_version")
    data = mapping(read_official(f"{PACKAGE}/{quote(version, safe='')}/json", "pypi.org"))
    if not isinstance(data.get("info"), dict) or not isinstance(data.get("urls"), list):
        raise IndexErrorCode("ontapo_index_unavailable")
    return data


def wheel_filename(version, filename):
    # The upstream package publishes a pure Python wheel. Match its distribution,
    # normalized version and tags. Executable source builds are outside this path.
    normalized = version.replace("-", "_").replace("!", "_")
    return filename == f"ontapo-{normalized}-py3-none-any.whl"


def artifact(version, metadata):
    info, urls = metadata.get("info", {}), metadata.get("urls", [])
    if not isinstance(info, dict) or not isinstance(urls, list):
        raise IndexErrorCode("ontapo_index_unavailable")
    if str(info.get("name", "")).lower() != "ontapo" or info.get("version") != version:
        raise IndexErrorCode("ontapo_release_missing")
    for item in urls:
        if not isinstance(item, dict):
            continue
        filename = item.get("filename")
        digests = item.get("digests")
        digest = digests.get("sha256") if isinstance(digests, dict) else None
        if item.get("yanked") or not wheel_filename(version, filename):
            continue
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise IndexErrorCode("ontapo_untrusted_artifact")
        url = item.get("url", "")
        if not isinstance(url, str) or urlsplit(url).path.rsplit("/", 1)[-1] != filename:
            raise IndexErrorCode("ontapo_untrusted_artifact")
        return filename, url, digest
    raise IndexErrorCode("ontapo_wheel_unavailable")


def download_wheel(version, directory: Path):
    filename, url, expected = artifact(version, release(version))
    destination = directory / filename
    digest = hashlib.sha256()
    remaining = MAX_WHEEL
    try:
        with open_official(url, "files.pythonhosted.org", accept="application/octet-stream") as source:
            with destination.open("xb") as target:
                while data := source.read(64 * 1024):
                    remaining -= len(data)
                    if remaining < 0:
                        raise IndexErrorCode("ontapo_untrusted_artifact")
                    digest.update(data)
                    target.write(data)
    except (OSError, URLError):
        raise IndexErrorCode("ontapo_download_failed") from None
    if digest.hexdigest() != expected:
        raise IndexErrorCode("ontapo_hash_mismatch")
    return destination, expected


def upstream_notes(version):
    if not canonical_version(version):
        raise IndexErrorCode("ontapo_invalid_version")
    for tag in (f"v{version}", version):
        payload = read_official(
            f"{CHANGELOG}/{quote(tag, safe='')}/CHANGELOG.md",
            "raw.githubusercontent.com",
            accept="text/plain",
            missing=True,
        )
        if payload is not None:
            return payload.decode("utf-8", errors="replace")
    return None
