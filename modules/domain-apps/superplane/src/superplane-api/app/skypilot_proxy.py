"""Private authenticated transport for the pinned SkyPilot server on loopback.

Runs as a sidecar using the already pinned API image. It grants no operation or
spending authority. Only the governed controller holds its service credential.
"""

import argparse
import hmac
import json
import os
import re
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def token() -> str:
    value = os.environ.get("SKYPILOT_SERVICE_TOKEN", "")
    if len(value) < 32:
        raise RuntimeError("SKYPILOT_SERVICE_TOKEN must be configured")
    return value


def health_token() -> str:
    value = os.environ.get("SKYPILOT_HEALTH_TOKEN", "")
    if value and (
        not 48 <= len(value) <= 8192
        or any(not 33 <= ord(character) <= 126 for character in value)
        or hmac.compare_digest(value.encode(), token().encode())
    ):
        raise RuntimeError("SkyPilot health credential must be distinct and bounded")
    return value


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
async def forward(path: str, request: Request):
    supplied = request.headers.get("authorization", "")
    service_authorized = hmac.compare_digest(
        supplied.encode(), ("Bearer " + token()).encode()
    )
    reader = health_token()
    health_authorized = bool(reader) and hmac.compare_digest(
        supplied.encode(), ("Bearer " + reader).encode()
    )
    if not service_authorized and not health_authorized:
        raise HTTPException(401, "Service authentication required")
    if not service_authorized and (
        request.method != "GET" or path != "api/health" or request.url.query
    ):
        raise HTTPException(403, "Health-only credential cannot access this route")
    if (
        "\\" in path
        or b"%" in request.scope.get("raw_path", b"")
        or any(p in {".", ".."} for p in path.split("/"))
    ):
        raise HTTPException(404, "Not found")
    if path == "internal/provider-identity" and request.method == "GET":
        # Written by the backend after STS verifies its sole credential source.
        # The proxy has no AWS token and only a read-only view of this metadata.
        try:
            raw = Path("/provider-identity/identity.json").read_bytes()
            if len(raw) > 8192:
                raise ValueError("invalid provider identity")
            identity = json.loads(raw)
            if identity.get("configured") is not True:
                raise ValueError("provider unconfigured")
            async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
                health = await client.get("http://127.0.0.1:46580/api/health")
                if health.status_code != 200:
                    raise ValueError("backend unavailable")
        except Exception:
            raise HTTPException(503, "Provider identity unavailable") from None
        return identity
    if (request.method, path) not in {
        ("POST", "internal/aws-hybrid/identity"),
        ("POST", "internal/aws-hybrid/placement"),
        ("POST", "internal/aws-hybrid/inventory"),
        ("POST", "internal/aws-hybrid/hybrid-action"),
        ("POST", "internal/aws-hybrid/hybrid-action-status"),
        ("GET", "internal/nebius/identity"),
        ("POST", "internal/nebius/inventory"),
        ("POST", "internal/nebius/hybrid-action"),
        ("POST", "internal/nebius/hybrid-action-status"),
        ("GET", "api/health"),
        ("GET", "api/status"),
        ("GET", "api/get"),
        ("POST", "launch"),
        ("POST", "down"),
        ("POST", "status"),
    }:
        # In particular, never admit per-user credential uploads or server config
        # updates which could invalidate the attested credential source.
        raise HTTPException(404, "Not found")
    internal_provider_route = path.startswith(
        ("internal/nebius/", "internal/aws-hybrid/")
    )
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 2 * 1024 * 1024:
            raise HTTPException(413, "Request too large")
    if internal_provider_route and request.url.query:
        raise HTTPException(404, "Not found")
    if request.method == "POST" and not internal_provider_route:
        try:
            data = json.loads(body)
            if not isinstance(data, dict) or set(data.get("env_vars", {})) - {
                "SKYPILOT_USER_ID",
                "SKYPILOT_USER",
            }:
                raise ValueError("credential environment refused")
            overrides = data.get("override_skypilot_config", {})
            if not isinstance(overrides, dict):
                raise ValueError("server config override refused")
            if "nebius" in overrides:
                nebius = overrides["nebius"]
                if (
                    path != "launch"
                    or set(overrides) != {"nebius"}
                    or not isinstance(nebius, dict)
                    or set(nebius)
                    != {"tenant_id", "project_id", "use_static_ip_address"}
                    or nebius["use_static_ip_address"] is not False
                    or not all(
                        isinstance(nebius[key], str)
                        and re.fullmatch(prefix + r"-[a-zA-Z0-9]{8,64}", nebius[key])
                        for key, prefix in (
                            ("tenant_id", "tenant"),
                            ("project_id", "project"),
                        )
                    )
                ):
                    raise ValueError("Nebius launch configuration refused")
                # Installed backend identity and the precreate guard still bind
                # these public IDs to the approved operation before effects.
            elif set(overrides) - {"aws"} or set(overrides.get("aws", {})) - {
                "remote_identity",
                "vpc_name",
                "security_group_name",
                "disk_encrypted",
            }:
                raise ValueError("server config override refused")
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(403, "Provider request configuration refused") from None
    client = httpx.AsyncClient(
        timeout=20 if internal_provider_route else 120,
        follow_redirects=False,
        trust_env=False,
    )
    try:
        upstream = await client.send(
            client.build_request(
                request.method,
                "http://127.0.0.1:46580/" + path,
                params=request.query_params.multi_items(),
                headers={
                    "content-type": request.headers.get(
                        "content-type", "application/json"
                    )
                },
                content=bytes(body),
            ),
            stream=True,
        )
        if 300 <= upstream.status_code < 400:
            await upstream.aclose()
            await client.aclose()
            raise HTTPException(502, "Unexpected SkyPilot redirect")
    except httpx.HTTPError:
        await client.aclose()
        raise HTTPException(503, "SkyPilot unavailable") from None

    async def chunks():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        chunks(),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type", "application/json"),
        headers={"X-Skypilot-Request-ID": upstream.headers["X-Skypilot-Request-ID"]}
        if "X-Skypilot-Request-ID" in upstream.headers
        else {},
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        try:
            response = httpx.get(
                "http://127.0.0.1:46581/api/health",
                headers={"Authorization": "Bearer " + token()},
                timeout=10,
                follow_redirects=False,
            )
            return 0 if response.status_code == 200 else 2
        except Exception:
            return 2
    token()
    health_token()
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=46581, access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
