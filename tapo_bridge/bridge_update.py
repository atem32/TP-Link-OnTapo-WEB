"""Client for the narrow root-owned Bridge release updater socket."""

import asyncio
import json
from contextlib import suppress
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, StrictBool

from .config import Input
from .errors import BridgeError

SOCKET = Path("/run/tapo-bridge-update.sock")
MAX_REPLY = 131_072
ReleaseVersion = Annotated[
    str, Field(pattern=r"^(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})$")
]


class BridgeUpdateAction(Input):
    action: Literal["update", "rollback"]
    version: ReleaseVersion
    confirmed: StrictBool
    nonce: str = Field(pattern=r"^[a-f0-9]{32}$")


class BridgeUpdateManager:
    def __init__(self, socket_path=SOCKET):
        self.socket = socket_path
        self.installed = version("tapo-cloud-bridge")

    def unavailable(self):
        return {
            "current": self.installed,
            "previous": None,
            "available": None,
            "source": "unavailable",
            "helper": False,
            "state": "unavailable",
            "error": "bridge_helper_unavailable",
            "nonce": None,
            "notes": None,
        }

    async def request(self, operation):
        if not self.socket.is_socket():
            if operation == {"action": "status"}:
                return self.unavailable()
            raise BridgeError("bridge_helper_unavailable")
        try:
            async with asyncio.timeout(45):
                reader, writer = await asyncio.open_unix_connection(self.socket, limit=MAX_REPLY)
                try:
                    writer.write(json.dumps(operation, separators=(",", ":")).encode() + b"\n")
                    await writer.drain()
                    line = await reader.readline()
                    reply = json.loads(line)
                finally:
                    writer.close()
                    with suppress(OSError):
                        await writer.wait_closed()
        except (OSError, ValueError, TimeoutError):
            if operation == {"action": "status"}:
                return self.unavailable()
            raise BridgeError("bridge_helper_unavailable") from None
        if not isinstance(reply, dict) or reply.get("state") not in {
            "idle",
            "running",
            "success",
            "failed",
            "interrupted",
            "unavailable",
        }:
            raise BridgeError("bridge_helper_unavailable")
        if operation["action"] in {"update", "rollback"} and reply["state"] != "running":
            code = reply.get("error")
            # No process output or untrusted provider error text reaches the UI.
            if (
                not isinstance(code, str)
                or not code.startswith("bridge_")
                or not code.replace("_", "").isalnum()
                or len(code) > 80
            ):
                code = "bridge_helper_unavailable"
            raise BridgeError(code)
        return reply
