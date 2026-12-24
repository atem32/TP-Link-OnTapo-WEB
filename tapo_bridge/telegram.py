import asyncio
import ipaddress
import json
import re
import secrets
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .config import routes
from .errors import BridgeError

PUBLIC = "https://api.telegram.org"
LOCAL_MAX = 2_000_000_000
CHUNK = 256 * 1024
MAX_REPLY = 256 * 1024


def local_address(raw):
    try:
        url = urlsplit(raw)
        host = url.hostname
        port = url.port
    except ValueError:
        raise BridgeError("telegram_invalid_server") from None
    if (
        not host
        or host == "api.telegram.org"
        or any(ord(char) < 33 or ord(char) > 126 for char in raw)
        or url.scheme not in {"http", "https"}
        or url.username is not None
        or url.path not in {"", "/"}
        or url.query
        or url.fragment
        or url.netloc.endswith(":")
        or port == 0
        or not re.fullmatch(r"[a-zA-Z0-9.:-]+", host)
    ):
        raise BridgeError("telegram_invalid_server")
    if url.scheme == "http":
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host == "localhost"
        if not loopback:
            raise BridgeError("telegram_server_https")
    address = f"[{host}]" if ":" in host else host
    return f"{url.scheme}://{address}{f':{port}' if port else ''}"


async def multipart(path, prefix, suffix):
    yield prefix
    with path.open("rb") as file:
        while chunk := await asyncio.to_thread(file.read, CHUNK):
            yield chunk
    yield suffix


class Telegram:
    def __init__(self, transport=None):
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(90, connect=15, pool=10),
            limits=httpx.Limits(max_connections=3, max_keepalive_connections=2),
            trust_env=False,
            follow_redirects=False,
            headers={"Accept-Encoding": "identity"},
            transport=transport,
        )

    async def close(self):
        await self.client.aclose()

    async def probe(self, base):
        try:
            async with asyncio.timeout(12):
                async with self.client.stream("HEAD", base + "/") as response:
                    if response.is_redirect or response.status_code >= 500:
                        raise BridgeError("telegram_server_unavailable")
                    return response.status_code
        except (httpx.HTTPError, TimeoutError):
            raise BridgeError("telegram_server_unavailable") from None

    async def request(self, token, method, fields, path: Path | None = None, *, base=PUBLIC):
        # The HTTP client never follows redirects carrying a bot token in the URL.
        # The local endpoint may stay quiet while TDLib uploads a large file.
        deadline = 240 if base == PUBLIC else 5400 if path is not None else 45
        try:
            async with asyncio.timeout(deadline):
                url = f"{base}/bot{token}/{method}"
                if path is None:
                    options = {"data": fields}
                else:
                    boundary = secrets.token_hex(18)
                    prefix = b"".join(
                        f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
                        for key, value in fields.items()
                    )
                    prefix += (
                        f'--{boundary}\r\nContent-Disposition: form-data; name="video"; '
                        'filename="recording.mp4"\r\nContent-Type: video/mp4\r\n\r\n'
                    ).encode()
                    suffix = f"\r\n--{boundary}--\r\n".encode()
                    options = {
                        "content": multipart(path, prefix, suffix),
                        "headers": {
                            "Content-Type": f"multipart/form-data; boundary={boundary}",
                            "Content-Length": str(len(prefix) + path.stat().st_size + len(suffix)),
                        },
                        "timeout": httpx.Timeout(
                            120 if base == PUBLIC else 5300, connect=15, write=90, pool=10
                        ),
                    }
                # A misbehaving Bot API endpoint must not allocate an unbounded
                # response body in the Bridge, particularly in a small LXC.
                async with self.client.stream("POST", url, **options) as response:
                    if response.is_redirect:
                        raise BridgeError("telegram_redirect", permanent=True)
                    if response.status_code == 413:
                        raise BridgeError("telegram_oversize", permanent=True)
                    body = bytearray()
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        raise BridgeError("delivery_uncertain", uncertain=True)
                    length = response.headers.get("content-length", "")
                    if length.isdigit() and (len(length) > 20 or int(length) > MAX_REPLY):
                        raise BridgeError("delivery_uncertain", uncertain=True)
                    # MockTransport may already have consumed small fixture
                    # responses; aiter_bytes handles those just like real replies.
                    async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                        if len(body) + len(chunk) > MAX_REPLY:
                            raise BridgeError("delivery_uncertain", uncertain=True)
                        body.extend(chunk)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise BridgeError("telegram_network") from None
        except (httpx.HTTPError, TimeoutError, OSError):
            raise BridgeError("delivery_uncertain", uncertain=True) from None

        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            payload = None
        if response.is_success and isinstance(payload, dict) and payload.get("ok") is True:
            result = payload.get("result")
            if method == "getMe" and isinstance(result, dict) and type(result.get("id")) is int:
                return {key: result[key] for key in ("id", "first_name", "username") if key in result}
            if method == "logOut" and result is True:
                return True
            if (
                isinstance(result, dict)
                and type(result.get("message_id")) is int
                and result["message_id"] > 0
            ):
                return result["message_id"]
        if response.status_code == 429 or (
            isinstance(payload, dict) and payload.get("error_code") == 429
        ):
            parameters = payload.get("parameters") if isinstance(payload, dict) else None
            seconds = parameters.get("retry_after") if isinstance(parameters, dict) else None
            raise BridgeError(
                "telegram_rate_limit",
                retry_after=min(7 * 86400, max(5, seconds)) if type(seconds) is int else 30,
            )
        if isinstance(payload, dict) and payload.get("ok") is False:
            code = payload.get("error_code", response.status_code)
            description = payload.get("description", "")
            description = description.lower() if isinstance(description, str) else ""
            if code == 413 or "file is too big" in description:
                raise BridgeError("telegram_oversize", permanent=True)
            if type(code) is int and code in {400, 401, 403, 404, 409}:
                if method in {"getMe", "logOut"} and code in {401, 404}:
                    raise BridgeError("telegram_token_rejected", permanent=True)
                if "thread" in description or "topic" in description:
                    raise BridgeError("telegram_topic_rejected", permanent=True)
                if "chat not found" in description:
                    raise BridgeError("telegram_chat_rejected", permanent=True)
                raise BridgeError("telegram_rejected", permanent=True)
            if isinstance(code, int) and code >= 500:
                raise BridgeError("telegram_unavailable")
        if response.status_code in {401, 403, 404}:
            raise BridgeError("telegram_rejected", permanent=True)
        raise BridgeError("delivery_uncertain", uncertain=True)

    @staticmethod
    def fields(chat, topic):
        try:
            targets = routes(str(chat), topic)
        except ValueError:
            raise BridgeError("telegram_invalid_chat_ids", permanent=True) from None
        if len(targets) != 1:
            raise BridgeError("telegram_invalid_chat_ids", permanent=True)
        chat, topic = targets[0]
        fields = {"chat_id": chat}
        if topic:
            fields["message_thread_id"] = str(topic)
        return fields

    async def test(self, token, chat, topic, text, *, base=PUBLIC):
        return await self.request(
            token, "sendMessage", {**self.fields(chat, topic), "text": text}, base=base
        )

    async def upload(self, token, chat, topic, path, caption, *, base=PUBLIC):
        fields = {**self.fields(chat, topic), "caption": caption, "supports_streaming": "true"}
        return await self.request(token, "sendVideo", fields, path, base=base)

    async def identify(self, token, base):
        return await self.request(token, "getMe", {}, base=base)

    async def logout(self, token, base):
        return await self.request(token, "logOut", {}, base=base)
