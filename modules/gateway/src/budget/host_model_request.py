"""Read a Dev Box Messages output bound without changing downstream ASGI bytes.

Only registry-marked IAM hosts on the native Messages routes use this reader.
OpenAI passthrough, protected policy quotes and other callers keep their existing
admission paths. These are the enrolled host adapter's published request limits.
"""

import asyncio
import json

from starlette.requests import ClientDisconnect
from starlette.types import Receive

HOST_BODY_BYTES = 8 * 1024 * 1024
HOST_MAX_OUTPUT_TOKENS = 32_000


class HostModelRequestError(ValueError):
    def __init__(self, status_code: int, reason: str):
        self.status_code = status_code
        self.reason = reason
        super().__init__(reason)


async def read_host_model_request(receive: Receive) -> tuple[int, int, Receive]:
    frames, chunks, size = [], [], 0
    try:
        async with asyncio.timeout(10):
            while True:
                frame = await receive()
                if frame["type"] == "http.disconnect":
                    raise ClientDisconnect
                if frame["type"] != "http.request":
                    raise HostModelRequestError(400, "invalid_host_model_request")
                chunk = frame.get("body", b"")
                size += len(chunk)
                if size > HOST_BODY_BYTES:
                    raise HostModelRequestError(413, "host_model_request_too_large")
                frames.append(frame)
                chunks.append(chunk)
                if not frame.get("more_body", False):
                    break
    except TimeoutError:
        raise HostModelRequestError(408, "host_model_request_timeout") from None
    try:
        document = json.loads(b"".join(chunks))
    except (ValueError, UnicodeError, RecursionError):
        raise HostModelRequestError(400, "invalid_host_model_request") from None
    output = document.get("max_tokens") if isinstance(document, dict) else None
    if type(output) is not int or not 1 <= output <= HOST_MAX_OUTPUT_TOKENS:
        raise HostModelRequestError(400, "invalid_host_model_output_bound")
    remaining = iter(frames)

    async def replay():
        return next(remaining, None) or await receive()

    return size, output, replay
