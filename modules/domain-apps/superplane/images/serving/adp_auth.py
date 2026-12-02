"""Authenticate every serving HTTP route with the workspace's mounted token."""

import hmac
import os
from pathlib import Path


def read_token():
    token = Path(os.environ["SUPERPLANE_AUTH_TOKEN_FILE"]).read_bytes().strip()
    if len(token) < 32:
        raise ValueError("serving authentication is not configured")
    return token


class TokenAuthentication:
    def __init__(self, app):
        self.app = app
        self.token = read_token()

    async def __call__(self, scope, receive, send):
        if scope["type"] not in {"http", "websocket"}:
            return await self.app(scope, receive, send)
        tokens = [
            value
            for key, value in scope.get("headers", [])
            if key.lower() == b"x-superplane-token"
        ]
        if len(tokens) != 1 or not hmac.compare_digest(tokens[0], self.token):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            await send(
                {
                    "type": "http.response.start",
                    "status": 401,
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await send(
                {"type": "http.response.body", "body": b'{"error":"unauthorized"}'}
            )
            return
        forwarded = dict(scope)
        forwarded["headers"] = [
            (k, v)
            for k, v in scope.get("headers", [])
            if k.lower() != b"x-superplane-token"
        ]
        if scope.get("path") == "/healthz":
            forwarded.update(path="/health", raw_path=b"/health")
        await self.app(forwarded, receive, send)
