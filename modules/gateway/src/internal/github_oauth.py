"""Owner-bound GitHub account observation; provider tokens stay inside the broker."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
from fastapi import HTTPException
from sqlalchemy import select

from src.shared.config import get_settings
from src.shared.identity.oauth_providers import GITHUB_REPOSITORY_SCOPES
from src.shared.models.base import new_uuid
from src.shared.models.vault import OAuthConnectionBinding, UserCredential

GITHUB_USER_URL = "https://api.github.com/user"
MAX_RESPONSE = 65536
# The two consent snapshots an owned GitHub connection may carry: profile only (the
# original tools connection) or profile plus repository access (#8555). Anything else
# is an unreviewed grant and disqualifies the connection.
GITHUB_SCOPE_SNAPSHOTS = ({"oauth_scopes": ["read:user"]}, {"oauth_scopes": list(GITHUB_REPOSITORY_SCOPES)})


def grants_repository_access(credential, binding) -> bool:
    """True when the owner asked for repository access AND GitHub granted it (#8555).

    Both sides are required: the consent snapshot says what the owner approved; the
    observed scopes say what the provider actually issued. A snapshot without the
    grant (the owner unticked `repo` on GitHub's screen) must not read as access.
    """
    requested = credential.scopes.get("oauth_scopes") if isinstance(credential.scopes, dict) else None
    observed = binding.observed_scopes if isinstance(binding.observed_scopes, list) else []
    return requested == list(GITHUB_REPOSITORY_SCOPES) and {"repo", "workflow"} <= set(observed)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def credential_digest(credential):
    authority = {
        field: getattr(credential, field)
        for field in (
            "id",
            "org_id",
            "user_id",
            "team_id",
            "domain_app_id",
            "service",
            "provider",
            "credential_type",
            "secret_arn",
            "scopes",
            "agent_consent",
        )
    }
    expiry = credential.expires_at
    authority["expires_at"] = expiry.replace(tzinfo=UTC).isoformat() if expiry else None
    return hashlib.sha256(canonical(authority)).hexdigest()


def observed_scopes(header):
    if not isinstance(header, str) or not 0 < len(header) <= 4096:
        raise ValueError("GitHub scope evidence unavailable")
    scopes = [scope.strip() for scope in header.split(",")]
    if (
        len(scopes) > 64
        or len(set(scopes)) != len(scopes)
        or any(not re.fullmatch(r"[a-z][a-z0-9:_-]{0,127}", scope) for scope in scopes)
        or not {"read:user", "user"}.intersection(scopes)
    ):
        raise ValueError("GitHub profile scope unavailable")
    return sorted(scopes)


@dataclass(frozen=True)
class GithubObservation:
    account_id: str
    scopes: tuple[str, ...]
    profile: dict


async def observe_github_user(token: str) -> GithubObservation:
    if not isinstance(token, str) or not token or len(token) > 16384 or any(char.isspace() for char in token):
        raise HTTPException(502, "GitHub identity unavailable")
    try:
        from src.internal.credential_routes import _validate_proxy_url

        destination = await asyncio.to_thread(_validate_proxy_url, GITHUB_USER_URL, get_settings())
        async with httpx.AsyncClient(timeout=httpx.Timeout(10, connect=3), trust_env=False, follow_redirects=False) as client:
            async with client.stream(
                "GET",
                destination,
                extensions={"sni_hostname": "api.github.com"},
                headers={
                    "Authorization": "Bearer " + token,
                    "Host": "api.github.com",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            ) as response:
                if response.status_code != 200 or len(response.headers.get_list("x-oauth-scopes")) != 1:
                    raise ValueError("GitHub scope evidence unavailable")
                scopes = observed_scopes(response.headers["x-oauth-scopes"])
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    if len(raw) > MAX_RESPONSE:
                        raise ValueError("GitHub response too large")
        if token.encode() in raw:
            raise ValueError("GitHub echoed the access token")
        body = json.loads(raw)
        if (
            not isinstance(body, dict)
            or type(body.get("id")) is not int
            or not 0 < body["id"] < 2**63
            or body.get("type") != "User"
            or not isinstance(body.get("login"), str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", body["login"])
        ):
            raise ValueError("GitHub account evidence unavailable")
        profile = {"id": body["id"], "login": body["login"], "html_url": "https://github.com/" + body["login"]}
        return GithubObservation(str(body["id"]), tuple(scopes), profile)
    except (httpx.HTTPError, HTTPException, ValueError, KeyError, TypeError, UnicodeError):
        raise HTTPException(502, "GitHub identity unavailable") from None


def new_github_binding(credential, observation):
    return OAuthConnectionBinding(
        credential_id=credential.id,
        org_id=credential.org_id,
        user_id=credential.user_id,
        provider="github",
        revision=new_uuid(),
        credential_digest=credential_digest(credential),
        provider_account_id=observation.account_id,
        observed_scopes=list(observation.scopes),
        verified_at=datetime.now(UTC),
    )


def binding_claim(binding):
    return {
        "connection_id": binding.credential_id,
        "revision": binding.revision,
        "account_id": binding.provider_account_id,
        "scopes_sha256": hashlib.sha256(canonical(binding.observed_scopes)).hexdigest(),
        "credential_sha256": binding.credential_digest,
    }


async def selected_github_connection(db, *, user_id, tenant_id, expected=None):
    rows = (
        await db.execute(
            select(UserCredential, OAuthConnectionBinding)
            .join(OAuthConnectionBinding, OAuthConnectionBinding.credential_id == UserCredential.id)
            .where(
                UserCredential.user_id == user_id,
                UserCredential.org_id == tenant_id,
                UserCredential.service == "github",
                UserCredential.provider == "agentcore-identity",
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(rows) != 1:
        raise HTTPException(403, "GitHub connection unqualified")
    credential, binding = rows[0]
    workload = get_settings().oauth_workload_name
    try:
        scopes = observed_scopes(",".join(binding.observed_scopes)) if isinstance(binding.observed_scopes, list) else None
    except (ValueError, TypeError):
        raise HTTPException(403, "GitHub connection unqualified") from None
    if (
        credential.team_id is not None
        or credential.domain_app_id is not None
        or credential.credential_type != "oauth_token"
        or credential.agent_consent is not True
        or credential.scopes not in GITHUB_SCOPE_SNAPSHOTS
        or not workload.endswith("-oauth-user")
        or credential.secret_arn != f"agentcore-identity:{workload}:github"
        or credential.expires_at is not None
        and credential.expires_at.replace(tzinfo=UTC) <= datetime.now(UTC)
        or binding.user_id != user_id
        or binding.org_id != tenant_id
        or binding.provider != "github"
        or not re.fullmatch(r"[1-9][0-9]{0,18}", binding.provider_account_id)
        or not re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", binding.revision)
        or not isinstance(binding.observed_scopes, list)
        or binding.observed_scopes != scopes
        or binding.verified_at.replace(tzinfo=UTC) > datetime.now(UTC)
        or binding.credential_digest != credential_digest(credential)
    ):
        raise HTTPException(403, "GitHub connection unqualified")
    claim = binding_claim(binding)
    if expected is not None and claim != expected:
        raise HTTPException(403, "GitHub connection changed")
    return credential, binding, claim
