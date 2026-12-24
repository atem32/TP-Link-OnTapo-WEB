import asyncio
from pathlib import Path

import httpx

from .errors import BridgeError


class Telegram:
    def __init__(self, transport=None):
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(90, connect=15, pool=10),
            limits=httpx.Limits(max_connections=3, max_keepalive_connections=2),
            trust_env=False,
            transport=transport,
        )

    async def close(self):
        await self.client.aclose()

    async def request(self, token, method, fields, path: Path | None = None):
        try:
            async with asyncio.timeout(240):
                url = f"https://api.telegram.org/bot{token}/{method}"
                if path is None:
                    response = await self.client.post(url, data=fields)
                else:
                    with path.open("rb") as file:
                        response = await self.client.post(
                            url,
                            data=fields,
                            files={"video": (path.name, file, "video/mp4")},
                        )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            raise BridgeError("telegram_network") from None
        except (httpx.HTTPError, TimeoutError, OSError):
            raise BridgeError("delivery_uncertain", uncertain=True) from None

        if response.status_code == 413:
            raise BridgeError("telegram_oversize", permanent=True)
        try:
            payload = response.json()
            if isinstance(payload, dict) and payload.get("ok") is True:
                message_id = payload["result"]["message_id"]
                if type(message_id) is int and message_id > 0:
                    return message_id
        except (ValueError, KeyError, TypeError):
            payload = None
        if response.status_code == 429 or (
            isinstance(payload, dict) and payload.get("error_code") == 429
        ):
            parameters = payload.get("parameters") if isinstance(payload, dict) else None
            seconds = parameters.get("retry_after") if isinstance(parameters, dict) else None
            raise BridgeError(
                "telegram_rate_limit", retry_after=max(5, seconds) if type(seconds) is int else 30
            )
        if isinstance(payload, dict) and payload.get("ok") is False:
            code = payload.get("error_code", response.status_code)
            if code == 413:
                raise BridgeError("telegram_oversize", permanent=True)
            if code in {400, 401, 403, 404}:
                raise BridgeError("telegram_rejected", permanent=True)
            if isinstance(code, int) and code >= 500:
                raise BridgeError("telegram_unavailable")
        if response.status_code in {401, 403, 404}:
            raise BridgeError("telegram_rejected", permanent=True)
        raise BridgeError("delivery_uncertain", uncertain=True)

    @staticmethod
    def fields(chat, topic):
        fields = {"chat_id": str(chat)}
        if topic:
            fields["message_thread_id"] = str(topic)
        return fields

    async def test(self, token, chat, topic, text):
        return await self.request(token, "sendMessage", {**self.fields(chat, topic), "text": text})

    async def upload(self, token, chat, topic, path, caption):
        fields = {**self.fields(chat, topic), "caption": caption, "supports_streaming": "true"}
        return await self.request(token, "sendVideo", fields, path)
