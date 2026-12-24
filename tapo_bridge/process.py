import asyncio
import signal
from contextlib import suppress

from .errors import BridgeError


async def run_process(*args, deadline, data=None, capture=False, error="media_failed"):
    process = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE if capture else asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(data), deadline)
    except (TimeoutError, asyncio.CancelledError) as exc:
        with suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise BridgeError("operation_timeout") from None
    if process.returncode:
        # SIGXFSZ is the kernel's hard file-size limit.
        raise BridgeError(
            "disk_limit" if process.returncode in {-signal.SIGXFSZ, 128 + signal.SIGXFSZ} else error
        )
    return output
