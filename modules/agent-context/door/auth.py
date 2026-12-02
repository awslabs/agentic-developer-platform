"""Verify request-bound gateway assertions; ignore caller-supplied ACL identity."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from starlette.requests import Request
from starlette.responses import JSONResponse

from .config import config

log = logging.getLogger(__name__)
IDENTITY_HEADERS = frozenset(
    {
        "x-github-login",
        "x-github-teams",
        "x-tenant-id",
        "x-owner-sub",
        "x-asset-owner-id",
        "x-product-id",
        "x-adp-run-service",
        "x-internal-api-key",
        "x-adp-door-identity",
        "x-adp-door-catalogue",
        "x-adp-l5-source",
    }
)
MAX_BODY = 1024 * 1024


def _decode(value: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("invalid encoding")
    return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)


def verify_identity(
    token: str, keys: dict, *, method: str, path: str, body: bytes, now=None
) -> dict:
    """Verify fixed protocol, pinned key, short expiry and exact request binding."""
    if not token or len(token) > 8192:
        raise ValueError("invalid assertion")
    version, encoded, signature = token.split(".")
    if version != "adpd1":
        raise ValueError("invalid version")
    payload = json.loads(_decode(encoded))
    strings = (
        "iss",
        "aud",
        "kid",
        "sub",
        "tenant_id",
        "github_login",
        "owner_sub",
        "method",
        "path",
        "body_sha256",
    )
    if not isinstance(payload, dict) or any(not isinstance(payload.get(k), str) for k in strings):
        raise ValueError("invalid claims")
    if payload["iss"] != "adp-gateway" or payload["aud"] != "adp-knowledge-door":
        raise ValueError("wrong issuer or audience")
    key = serialization.load_pem_public_key(keys[payload["kid"]].encode())
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("invalid key type")
    key.verify(_decode(signature), (version + "." + encoded).encode())
    now = time.time() if now is None else now
    if (
        type(payload.get("iat")) is not int
        or type(payload.get("exp")) is not int
        or not 0 < payload["exp"] - payload["iat"] <= 30
        or payload["iat"] > now + 5
        or payload["exp"] <= now
    ):
        raise ValueError("invalid validity window")
    if (
        not payload["sub"]
        or not payload["tenant_id"]
        or not (payload["github_login"] or payload["owner_sub"])
        or payload["method"] != method
        or payload["path"] != path
        or payload["body_sha256"] != hashlib.sha256(body).hexdigest()
    ):
        raise ValueError("invalid binding")
    if payload["github_login"] and not re.fullmatch(
        r"[a-z0-9][a-z0-9-]{0,38}", payload["github_login"]
    ):
        raise ValueError("invalid login")
    if payload["owner_sub"] and not re.fullmatch(
        r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", payload["owner_sub"]
    ):
        raise ValueError("invalid owner")
    # Asset ownership uses canonical users.id; memory keeps the login subject.
    # Older signed gateways omit this claim and retain their previous behavior.
    if "asset_owner_id" in payload and (
        not isinstance(payload["asset_owner_id"], str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@:-]{0,255}", payload["asset_owner_id"])
    ):
        raise ValueError("invalid asset owner")
    if "product_id" in payload and (
        not isinstance(payload["product_id"], str)
        or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", payload["product_id"])
    ):
        raise ValueError("invalid product")
    if "l5_source" in payload:
        source = payload["l5_source"]
        if (not isinstance(source, dict)
                or set(source) != {"record_key", "binding_generation", "configuration_revision", "contribution_hash"}
                or not isinstance(source["record_key"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", source["record_key"])
                or not isinstance(source["contribution_hash"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", source["contribution_hash"])
                or type(source["binding_generation"]) is not int or source["binding_generation"] <= 0
                or type(source["configuration_revision"]) is not int or source["configuration_revision"] <= 0
                or method != "GET" or body or not payload.get("product_id")
                or not path.startswith("/understanding/products/" + payload["product_id"] + "/l5/"
                                       + source["record_key"] + "/records/")):
            raise ValueError("invalid L5 read authority")
    return payload


def _is_public_path(path: str) -> bool:
    return path.rstrip("/") in {"/health", "/ready"}


def verify_catalogue(
    token: str, keys: dict, *, method: str, path: str, body: bytes, now=None
) -> None:
    """Metadata-only delegation cannot authorize calls, health detail or REST reads."""
    if not token or len(token) > 8192:
        raise ValueError("invalid assertion")
    version, encoded, signature = token.split(".")
    if version != "adpdm1":
        raise ValueError("invalid version")
    claims = json.loads(_decode(encoded))
    fields = {"iss", "aud", "kid", "method", "path", "body_sha256", "iat", "exp"}
    if not isinstance(claims, dict) or set(claims) != fields:
        raise ValueError("invalid metadata claims")
    if any(not isinstance(claims[k], str) for k in fields - {"iat", "exp"}):
        raise ValueError("invalid metadata claims")
    key = serialization.load_pem_public_key(keys[claims["kid"]].encode())
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError("invalid key type")
    key.verify(_decode(signature), (version + "." + encoded).encode())
    now = time.time() if now is None else now
    if (
        claims["iss"] != "adp-gateway"
        or claims["aud"] != "adp-knowledge-catalogue"
        or type(claims["iat"]) is not int
        or type(claims["exp"]) is not int
        or not 0 < claims["exp"] - claims["iat"] <= 30
        or claims["iat"] > now + 5
        or claims["exp"] <= now
        or method != "POST"
        or path != "/mcp/"
        or claims["method"] != method
        or claims["path"] != path
        or claims["body_sha256"] != hashlib.sha256(body).hexdigest()
    ):
        raise ValueError("invalid metadata binding")
    packet = json.loads(body)
    if (
        not isinstance(packet, dict)
        or set(packet) != {"jsonrpc", "id", "method", "params"}
        or packet["jsonrpc"] != "2.0"
        or packet["method"] != "tools/list"
        or packet["params"] != {}
        or type(packet["id"]) not in {str, int}
        or len(str(packet["id"])) > 256
    ):
        raise ValueError("invalid metadata operation")


async def check_request_auth(request: Request):
    if _is_public_path(request.url.path):
        return None
    try:
        keys = json.loads(config.door_verification_keys)
        if not isinstance(keys, dict) or not keys:
            raise ValueError("keys missing")
    except (ValueError, TypeError):
        return JSONResponse({"error": "not_configured"}, status_code=503)
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY:
            return JSONResponse({"error": "request_too_large"}, status_code=413)
        chunks.append(chunk)
    body = b"".join(chunks)
    request._body = body  # Starlette replays the bounded body to the mounted MCP app.
    try:
        if request.url.query:
            raise ValueError("unsigned query")
        metadata = request.headers.getlist("x-adp-door-catalogue")
        if metadata:
            if len(metadata) != 1 or request.headers.getlist("x-adp-door-identity"):
                raise ValueError("ambiguous metadata authority")
            verify_catalogue(
                metadata[0], keys, method=request.method, path=request.url.path, body=body
            )
            request.scope["headers"] = [
                (k, v)
                for k, v in request.scope["headers"]
                if k.decode().lower() not in IDENTITY_HEADERS
            ]
            if hasattr(request, "_headers"):
                del request._headers
            request.state.door_catalogue = True
            return None
        if len(request.headers.getlist("x-adp-door-identity")) != 1:
            raise ValueError("ambiguous identity authority")
        claims = verify_identity(
            request.headers.get("x-adp-door-identity", ""),
            keys,
            method=request.method,
            path=request.url.path,
            body=body,
        )
    except (ValueError, TypeError, KeyError, InvalidSignature):
        log.warning("Door rejected unverified request identity")
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    # REST and mounted MCP both read the same sanitized ASGI scope. Never merge
    # arbitrary identity headers with verified claims, even when a signature is valid.
    headers = [
        (k, v) for k, v in request.scope["headers"] if k.decode().lower() not in IDENTITY_HEADERS
    ]
    headers.extend(
        (k.encode(), v.encode())
        for k, v in {
            "x-github-login": claims["github_login"],
            "x-tenant-id": claims["tenant_id"],
            "x-owner-sub": claims["owner_sub"],
            "x-asset-owner-id": claims.get("asset_owner_id", claims["owner_sub"]),
            "x-product-id": claims.get("product_id", ""),
            "x-adp-run-service": "true",
            "x-adp-l5-source": json.dumps(claims["l5_source"], sort_keys=True) if "l5_source" in claims else "",
        }.items()
    )
    request.scope["headers"] = headers
    if hasattr(request, "_headers"):
        del request._headers
    request.state.door_principal = claims["sub"]
    log.info("Door authenticated principal=%s tenant=%s", claims["sub"], claims["tenant_id"])
    return None
