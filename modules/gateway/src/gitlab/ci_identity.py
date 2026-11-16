"""Verify a native GitLab job identity against this deployment's GitLab keys.

The job's immutable project ID selects Product context. Request bodies, project
paths and token-supplied key URLs never select an issuer or an ADP Product.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
import jwt
from fastapi import HTTPException

from src.gitlab.config import host

AUDIENCE = "adp-gitlab-ci"
MAX_TOKEN_BYTES = 32768
MAX_JOB_SECONDS = 86400


def refused():
    return HTTPException(403, detail={"code": "gitlab_ci_identity_refused"})


def numeric(value):
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or not 1 <= len(value) <= 20 or int(value) < 1:
        raise ValueError("invalid native identifier")
    return value


def boolean(value):
    if type(value) is bool:
        return value
    if value in ("true", "false"):
        return value == "true"
    raise ValueError("invalid native boolean")


@dataclass(frozen=True)
class CiIdentity:
    instance: str
    project_id: int
    repository: str
    namespace_id: int
    source_project_id: int
    job_id: int
    pipeline_id: int
    user_id: int
    sha: str
    ref: str
    ref_type: str
    protected: bool
    environment: str | None
    environment_protected: bool
    environment_action: str | None
    pipeline_source: str
    expires_at: datetime
    token_id: str

    @property
    def run_id(self):
        # Namespaces both the issuer and job ID when used by callers. This ID is
        # attribution, never sufficient credential authority without validation.
        import hashlib

        return "gitlab-ci-" + hashlib.sha256(f"{self.instance}\n{self.project_id}\n{self.job_id}".encode()).hexdigest()[:40]


def claims_identity(claims, instance):
    import re

    for key in ("iat", "nbf", "exp"):
        if type(claims.get(key)) is not int:
            raise ValueError("invalid timestamp")
    if not 0 < claims["exp"] - claims["iat"] <= MAX_JOB_SECONDS:
        raise ValueError("invalid lifetime")
    path = claims["job_project_path"]
    if not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", path):
        raise ValueError("invalid repository")
    if any(part in (".", "..") for part in path.split("/")):
        raise ValueError("invalid repository")
    if claims["ref_type"] not in ("branch", "tag"):
        raise ValueError("invalid ref type")
    for key in ("ref", "pipeline_source", "jti", "sub"):
        if not isinstance(claims[key], str) or not 0 < len(claims[key]) <= 1024 or any(ord(c) < 32 for c in claims[key]):
            raise ValueError("invalid native identity")
    if not isinstance(claims["sha"], str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", claims["sha"]):
        raise ValueError("invalid revision")
    environment = claims.get("environment")
    if environment is not None and (not isinstance(environment, str) or not 0 < len(environment) <= 255 or any(ord(c) < 32 for c in environment)):
        raise ValueError("invalid environment")
    action = claims.get("environment_action")
    if environment is None and (action is not None or "environment_protected" in claims):
        raise ValueError("environment identity missing")
    if action is not None and action not in ("start", "prepare", "stop", "verify", "access"):
        raise ValueError("invalid environment action")
    return CiIdentity(
        instance=instance,
        project_id=int(numeric(claims["job_project_id"])),
        repository=path,
        namespace_id=int(numeric(claims["job_namespace_id"])),
        source_project_id=int(numeric(claims.get("source_project_id", claims["project_id"]))),
        job_id=int(numeric(claims["job_id"])),
        pipeline_id=int(numeric(claims["pipeline_id"])),
        user_id=int(numeric(claims["user_id"])),
        sha=claims["sha"],
        ref=claims["ref"],
        ref_type=claims["ref_type"],
        protected=boolean(claims["ref_protected"]),
        environment=environment,
        environment_protected=boolean(claims.get("environment_protected", False)),
        environment_action=action,
        pipeline_source=claims["pipeline_source"],
        expires_at=datetime.fromtimestamp(claims["exp"], UTC),
        token_id=claims["jti"],
    )


async def job_identity(token: str, *, instance: str, client=None) -> CiIdentity:
    """`instance` must come from deployment discovery, never JWT/body input."""
    try:
        instance = host(instance)
        if not isinstance(token, str) or not 0 < len(token) <= MAX_TOKEN_BYTES:
            raise ValueError("invalid token")
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str) or not 0 < len(header["kid"]) <= 255:
            raise ValueError("invalid signing key")
        if any(key in header for key in ("jku", "jwk", "x5u", "crit")):
            raise ValueError("token cannot select verification material")

        async def keys(http):
            async with http.stream("GET", instance + "/oauth/discovery/keys") as response:
                response.raise_for_status()
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 65536:
                        raise ValueError("oversized key document")
            import json

            return json.loads(data)["keys"]

        if client is None:
            async with httpx.AsyncClient(timeout=5, follow_redirects=False, trust_env=False) as http:
                available = await keys(http)
        else:
            available = await keys(client)
        selected = [key for key in available if key.get("kid") == header["kid"] and key.get("kty") == "RSA" and key.get("use", "sig") == "sig"]
        if len(selected) != 1 or selected[0].get("alg", "RS256") != "RS256":
            raise ValueError("ambiguous signing key")
        claims = jwt.decode(
            token,
            jwt.PyJWK.from_dict(selected[0], algorithm="RS256").key,
            algorithms=["RS256"],
            audience=AUDIENCE,
            issuer=instance,
            options={
                "require": [
                    "iss",
                    "aud",
                    "exp",
                    "iat",
                    "nbf",
                    "jti",
                    "sub",
                    "job_project_id",
                    "job_project_path",
                    "job_namespace_id",
                    "project_id",
                    "job_id",
                    "pipeline_id",
                    "user_id",
                    "sha",
                    "ref",
                    "ref_type",
                    "ref_protected",
                    "pipeline_source",
                ]
            },
        )
        return claims_identity(claims, instance)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, jwt.PyJWTError, httpx.HTTPError):
        raise refused() from None
