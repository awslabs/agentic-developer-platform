"""Web-based CLI login — device-authorization-style flow (no copy-paste).

`bg-cognito-auth.sh login --web` gives the CLI the `aws sso login` experience:

    CLI  ── POST /auth/cli/start ──────────► pending row (user_code + device_code)
    CLI  ── opens browser at /cli-auth?code=<user_code>
    SPA  ── POST /auth/cli/approve ────────► row approved (bound to the signed-in user)
    CLI  ── POST /auth/cli/token (poll) ───► tokens minted on the CLI app client

No credential is ever displayed to a human or passed through a clipboard —
this replaces the "Reveal refresh token and paste it" panel for browser users
(`import` remains the documented fallback for headless machines).

Why a separate Cognito app client: refresh-token validity is per-client. The
SPA client keeps its 30-day sessions; the CLI client is short-lived (default
24 h) with refresh-token rotation, so a stolen on-disk token dies on the next
background refresh.

How tokens are minted: the same mechanism the github-auth-broker uses on every
browser sign-in — AdminSetUserPassword with a fresh random password, then
AdminInitiateAuth (ADMIN_USER_PASSWORD_AUTH) — just aimed at the CLI client.
That reset is only safe for broker-provisioned users (username `GitHub_<id>`),
who never hold a real password; native-password users are refused here and
keep using `bg-cognito-auth.sh login`.

How tokens are REFRESHED is deliberately different: minting uses the admin API,
but renewal must go through the pool's OAuth2 token endpoint, because that is
the only Cognito mechanism compatible with refresh-token rotation. See
CliTokenMinter.refresh.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import string
import threading
import time
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import httpx
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from src.auth.client_source import login_source
from src.auth.cognito_jwt import CognitoTokenClaims, get_cognito_validator
from src.shared.config import get_settings
from src.shared.database import get_db
from src.shared.models.cli_auth import CliAuthRequest

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth/cli", tags=["authentication"])

# Request lifetime and the poll cadence handed to the CLI.
REQUEST_TTL_SECONDS = 600
POLL_INTERVAL_SECONDS = 3

# user_code alphabet: no 0/O/1/I so the code survives being read aloud or
# retyped. 8 chars over 31 symbols ≈ 8.5e11 — unguessable within the 10-minute
# window, and approval additionally requires an authenticated session.
_USER_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"

# Broker-provisioned usernames (github-auth-broker cognito_provisioner.py).
# The broker creates "GitHub_<id>", but the pool is case-INsensitive
# (username_configuration.case_sensitive = false), so Cognito stores and
# returns the username lowercased ("github_<id>") in token claims. The check
# must be case-insensitive or every real GitHub user is wrongly refused.
_GITHUB_USERNAME_PREFIX = "github_"


def _is_broker_provisioned(username: str) -> bool:
    return username.lower().startswith(_GITHUB_USERNAME_PREFIX)


# Refresh through the OAuth2 token endpoint is a single outbound HTTPS call to
# the Cognito hosted domain. Keep it well under the CLI's own patience so a
# hung endpoint surfaces as a retryable 502 rather than a client-side hang.
REFRESH_TIMEOUT_SECONDS = 10.0


class CliRefreshExpiredError(Exception):
    """The presented refresh token is dead — revoked, expired, or rotated away.

    Terminal: the CLI must run a fresh `login --web`. Retrying cannot succeed.
    """


class CliRefreshUnavailableError(Exception):
    """The token endpoint could not be reached or answered abnormally.

    Retryable: the token itself may well still be valid.
    """


# Best-effort per-pod flood guard for the unauthenticated /start endpoint.
# Not a security boundary (multi-pod, in-memory) — it bounds accidental loops
# and lazy abuse; the DB rows it protects expire in minutes anyway.
_START_RATE_LIMIT = 10  # requests
_START_RATE_WINDOW_SECONDS = 60
_start_times: OrderedDict[str, list[float]] = OrderedDict()
_start_lock = threading.Lock()


class StartResponse(BaseModel):
    user_code: str
    device_code: str
    verification_path: str
    expires_in: int
    interval: int


class ApproveRequest(BaseModel):
    user_code: str = Field(min_length=4, max_length=16)
    action: str = Field(pattern="^(approve|deny)$")


class TokenRequest(BaseModel):
    device_code: str = Field(min_length=16, max_length=256)


class RefreshRequest(BaseModel):
    # Cognito refresh tokens are long JWEs; the bound is a generous sanity cap,
    # not a security control (the token itself is the credential).
    refresh_token: str = Field(min_length=16, max_length=8192)


def _not_configured() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail={
            "error": "cli_login_not_configured",
            "message": "Web CLI login is not enabled on this deployment (no CLI app client).",
        },
    )


def _require_cli_client_configured() -> str:
    cli_client_id = get_settings().cognito_cli_client_id
    if not cli_client_id:
        raise _not_configured()
    return cli_client_id


def _require_cli_refresh_configured() -> str:
    """Refresh additionally needs the hosted domain — it POSTs to /oauth2/token.

    Split from `_require_cli_client_configured` because /start, /approve and
    /token only ever touch the cognito-idp API and must keep working on a
    deployment where `cognito_domain` happens to be unset.
    """
    cli_client_id = _require_cli_client_configured()
    if not get_settings().cognito_domain:
        raise _not_configured()
    return cli_client_id


def _cognito_token_endpoint(cognito_domain: str, region: str) -> str:
    """Build the pool's OAuth2 token endpoint from the configured domain.

    `cognito_domain` is either a hosted-UI domain PREFIX ("bedrockgw-dev-auth")
    or a custom-domain FQDN ("auth.example.com"). A prefix is a single DNS
    label, so a dot tells them apart — same rule as
    src/admin/agent_service.py, which builds the agent M2M token endpoint.
    Appending the regional suffix to an FQDN yields a host that does not exist.
    """
    base = f"https://{cognito_domain}" if "." in cognito_domain else f"https://{cognito_domain}.auth.{region}.amazoncognito.com"
    return f"{base}/oauth2/token"


def _oauth_error_code(response: httpx.Response) -> str:
    """Best-effort `error` field from an OAuth2 error response (RFC 6749 §5.2)."""
    try:
        body = response.json()
    except ValueError:
        return ""
    return body.get("error", "") if isinstance(body, dict) else ""


def _hash_device_code(device_code: str) -> str:
    return hashlib.sha256(device_code.encode("utf-8")).hexdigest()


def _new_user_code() -> str:
    chars = "".join(secrets.choice(_USER_CODE_ALPHABET) for _ in range(8))
    return f"{chars[:4]}-{chars[4:]}"


def _normalize_user_code(raw: str) -> str:
    cleaned = raw.strip().upper().replace("-", "")
    return f"{cleaned[:4]}-{cleaned[4:]}" if len(cleaned) == 8 else raw.strip().upper()


def _check_start_rate(client_ip: str) -> None:
    now = time.monotonic()
    with _start_lock:
        while _start_times and now - next(iter(_start_times.values()))[-1] >= _START_RATE_WINDOW_SECONDS:
            _start_times.popitem(last=False)
        if client_ip not in _start_times and len(_start_times) >= 10_000:
            raise HTTPException(429, "Too many CLI login attempts; wait a minute.")
        times = [t for t in _start_times.get(client_ip, []) if now - t < _START_RATE_WINDOW_SECONDS]
        if len(times) >= _START_RATE_LIMIT:
            raise HTTPException(
                status_code=429,
                detail={"error": "rate_limited", "message": "Too many CLI login attempts; wait a minute."},
            )
        times.append(now)
        _start_times[client_ip] = times
        _start_times.move_to_end(client_ip)


async def _get_cognito_claims(
    authorization: str = Header(None, alias="Authorization"),
) -> CognitoTokenClaims:
    """Validate the browser user's Cognito access token and return raw claims.

    The shared `get_current_user` dependency maps claims to a TokenContext
    that drops `username` — but approval must record the Cognito username
    (`GitHub_<id>`) because that is what token minting authenticates as.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail={"error": "missing_token", "message": "Authorization header required"})
    token = authorization.removeprefix("Bearer ").strip()
    try:
        validator = get_cognito_validator()
        claims = await run_in_threadpool(validator.validate_token, token)
        browser_client = get_settings().cognito_client_id
        # This route creates a new session. A token accepted by another API or
        # app client is not browser consent to issue CLI credentials.
        if not (
            browser_client
            and claims.token_use == "access"
            and claims.client_id == browser_client
            and claims.account_type in {None, "human"}
            and claims.username
            and claims.jti
            and claims.auth_time > 0
        ):
            raise HTTPException(status_code=401, detail={"error": "browser_session_required"})
        # Password accounts can deny a request but cannot approve one below.
        # Their hosted-UI tokens need not have Cognito's GetUser scope; only
        # broker accounts can use this route to mint a new session.
        if _is_broker_provisioned(claims.username):
            await run_in_threadpool(_check_browser_session, token, claims)
        return claims
    except HTTPException:
        raise
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in {"NotAuthorizedException", "UserNotFoundException"}:
            raise HTTPException(status_code=401, detail={"error": "browser_session_required"}) from None
        raise HTTPException(status_code=503, detail={"error": "browser_session_unavailable"}) from None
    except BotoCoreError:
        raise HTTPException(status_code=503, detail={"error": "browser_session_unavailable"}) from None
    except Exception:
        raise HTTPException(status_code=401, detail={"error": "invalid_token", "message": "Token validation failed"})


def _check_browser_session(token: str, claims: CognitoTokenClaims) -> None:
    """Reject revoked sessions without imposing a new browser re-login interval."""
    client = boto3.client(
        "cognito-idp",
        region_name=get_settings().aws_region,
        config=BotoConfig(connect_timeout=5, read_timeout=10, retries={"total_max_attempts": 1}),
    )
    user = client.get_user(AccessToken=token)
    attributes = {item["Name"]: item["Value"] for item in user.get("UserAttributes", [])}
    if attributes.get("sub") != claims.sub or user.get("Username", "").casefold() != claims.username.casefold() or claims.exp <= time.time():
        raise HTTPException(status_code=401, detail={"error": "browser_session_required"})


class CliTokenMinter:
    """Mints Cognito tokens on the CLI app client for a broker-provisioned user.

    Same recipe as github-auth-broker's cognito_provisioner: set a fresh random
    permanent password, then ADMIN_USER_PASSWORD_AUTH. Deliberately NOT
    reimplemented as a custom-auth Lambda trigger — reusing the broker's
    mechanism keeps one minting story per pool.
    """

    def __init__(self, http_client: httpx.AsyncClient | None = None) -> None:
        settings = get_settings()
        self._user_pool_id = settings.cognito_user_pool_id
        self._region = settings.aws_region
        self._cognito_domain = settings.cognito_domain
        self._client: Any = None
        # Injected in tests so refresh can be driven against a mock token
        # ENDPOINT (real HTTP contract) rather than a stubbed SDK client.
        self._http_client = http_client

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = boto3.client("cognito-idp", region_name=self._region)
        return self._client

    @property
    def token_endpoint(self) -> str:
        return _cognito_token_endpoint(self._cognito_domain, self._region)

    @staticmethod
    def _random_password() -> str:
        # One from each required class + 28 random, shuffled — always satisfies
        # the pool policy regardless of how the random draw lands.
        pools = [string.ascii_uppercase, string.ascii_lowercase, string.digits, "!@#$%^&*"]
        chars = [secrets.choice(pool) for pool in pools]
        alphabet = "".join(pools)
        chars += [secrets.choice(alphabet) for _ in range(28)]
        secrets.SystemRandom().shuffle(chars)
        return "".join(chars)

    def mint(self, username: str, cli_client_id: str) -> dict[str, Any]:
        """Returns AuthenticationResult keys: AccessToken, IdToken, RefreshToken, ExpiresIn."""
        if not _is_broker_provisioned(username):
            # Defense in depth — approve already refused these. A password
            # reset would lock a native-password user out of `login`.
            raise ValueError("CLI web login mints only for broker-provisioned (GitHub_*) users")
        password = self._random_password()
        self.client.admin_set_user_password(
            UserPoolId=self._user_pool_id,
            Username=username,
            Password=password,
            Permanent=True,
        )
        response = self.client.admin_initiate_auth(
            UserPoolId=self._user_pool_id,
            ClientId=cli_client_id,
            AuthFlow="ADMIN_USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": username, "PASSWORD": password},
        )
        return response["AuthenticationResult"]

    async def refresh(self, refresh_token: str, cli_client_id: str) -> dict[str, Any]:
        """Renew a CLI-client token set from a refresh token, server-side.

        The CLI app client has refresh-token ROTATION enabled, and the OAuth2
        token endpoint is the ONLY Cognito mechanism that supports it: both
        `AdminInitiateAuth` and `InitiateAuth` reject REFRESH_TOKEN_AUTH on a
        rotating client with `UnsupportedOperationException` ("This API does not
        support refresh token rotation"). An earlier version of this method used
        the admin API on the belief that it was the rotation-compatible path —
        it is not, and every refresh 502'd in production as a result (#4873).

        The token endpoint needs no AWS credentials at all; possession of the
        refresh token is the credential. The gateway still performs the call so
        the user's laptop needs nothing beyond its on-disk token, and the client
        is public (no secret), so no client_secret/SECRET_HASH is sent.

        Returns AuthenticationResult-shaped keys — AccessToken, IdToken,
        ExpiresIn, and (because rotation is enabled) a rotated RefreshToken —
        so the response mapping, and therefore the CLI wire contract, is
        unchanged from the admin-API era.

        Raises:
            CliRefreshExpiredError: the token is dead (400 invalid_grant). Terminal.
            CliRefreshUnavailableError: endpoint unreachable / 5xx / unusable body.
        """
        client = self._http_client or httpx.AsyncClient(timeout=REFRESH_TIMEOUT_SECONDS)
        try:
            response = await client.post(
                self.token_endpoint,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "grant_type": "refresh_token",
                    "client_id": cli_client_id,
                    "refresh_token": refresh_token,
                },
                timeout=REFRESH_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            # Timeout, DNS, connection reset — the token may still be good.
            raise CliRefreshUnavailableError(f"token endpoint unreachable: {type(exc).__name__}") from exc
        finally:
            if self._http_client is None:
                await client.aclose()

        if response.status_code == 400:
            # RFC 6749 §5.2: invalid_grant is the dead-token answer — revoked,
            # expired, or superseded by a rotation. Anything else in the 400 is
            # our own request being malformed, which a retry cannot fix either,
            # but it is a bug rather than an expired session, so keep the two
            # apart: only invalid_grant tells the user to sign in again.
            error = _oauth_error_code(response)
            if error == "invalid_grant":
                raise CliRefreshExpiredError("refresh token rejected: invalid_grant")
            raise CliRefreshUnavailableError(f"token endpoint rejected the request: {error or 'unknown_error'}")
        if response.status_code != 200:
            raise CliRefreshUnavailableError(f"token endpoint returned HTTP {response.status_code}")

        try:
            payload = response.json()
        except ValueError as exc:
            raise CliRefreshUnavailableError("token endpoint returned a non-JSON body") from exc
        access_token = payload.get("access_token")
        if not access_token:
            raise CliRefreshUnavailableError("token endpoint returned no access_token")

        result: dict[str, Any] = {
            "AccessToken": access_token,
            "IdToken": payload.get("id_token", ""),
            "ExpiresIn": payload.get("expires_in", 3600),
        }
        # Present whenever rotation is on. Absent means "keep using the old
        # one" — do NOT synthesize a value the endpoint did not return.
        if payload.get("refresh_token"):
            result["RefreshToken"] = payload["refresh_token"]
        return result

    async def revoke(self, refresh_token: str, cli_client_id: str) -> None:
        client = self._http_client or httpx.AsyncClient(timeout=REFRESH_TIMEOUT_SECONDS)
        try:
            response = await client.post(
                self.token_endpoint.removesuffix("/token") + "/revoke",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={"token": refresh_token, "client_id": cli_client_id, "token_type_hint": "refresh_token"},
                timeout=REFRESH_TIMEOUT_SECONDS,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise CliRefreshUnavailableError("CLI token revocation unavailable") from exc
        finally:
            if self._http_client is None:
                await client.aclose()
        if response.status_code != 200:
            raise CliRefreshUnavailableError(f"CLI token revocation failed (HTTP {response.status_code})")


def get_token_minter() -> CliTokenMinter:
    """DI seam so tests can stub Cognito."""
    return CliTokenMinter()


@router.post(
    "/start",
    response_model=StartResponse,
    summary="Begin a web CLI login (called by bg-cognito-auth.sh login --web)",
)
async def start_cli_login(request: Request, db: AsyncSession = Depends(get_db)) -> StartResponse:
    _require_cli_client_configured()
    client_ip = login_source(request)
    _check_start_rate(client_ip)

    device_code = secrets.token_urlsafe(48)
    user_code = _new_user_code()
    now = datetime.now(UTC)

    row = CliAuthRequest(
        user_code=user_code,
        device_code_hash=_hash_device_code(device_code),
        status="pending",
        expires_at=now + timedelta(seconds=REQUEST_TTL_SECONDS),
    )
    db.add(row)
    await db.commit()

    logger.info("CLI login started request_id=%s", row.id)
    return StartResponse(
        user_code=user_code,
        device_code=device_code,
        verification_path=f"/cli-auth?code={user_code}",
        expires_in=REQUEST_TTL_SECONDS,
        interval=POLL_INTERVAL_SECONDS,
    )


@router.post(
    "/approve",
    summary="Approve or deny a pending CLI login (called by the dashboard)",
)
async def approve_cli_login(
    body: ApproveRequest,
    claims: CognitoTokenClaims = Depends(_get_cognito_claims),
    db: AsyncSession = Depends(get_db),
) -> dict:
    _require_cli_client_configured()

    if body.action == "approve" and not _is_broker_provisioned(claims.username):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "password_login_required",
                "message": "Browser CLI approval requires a supported provider sign-in. "
                "Platform administrators can run adp admin login, then adp admin setup. "
                "Other users should ask their administrator which CLI sign-in method is enabled.",
            },
        )

    user_code = _normalize_user_code(body.user_code)
    result = await db.execute(select(CliAuthRequest).where(CliAuthRequest.user_code == user_code))
    row = result.scalars().first()

    now = datetime.now(UTC)
    if row is None or row.expires_at.replace(tzinfo=UTC) < now:
        raise HTTPException(
            status_code=404,
            detail={"error": "unknown_code", "message": "No pending CLI login with that code — it may have expired. Re-run login --web."},
        )
    if row.status != "pending":
        raise HTTPException(
            status_code=409,
            detail={"error": "already_decided", "message": f"This CLI login was already {row.status}."},
        )

    row.status = "approved" if body.action == "approve" else "denied"
    row.approved_username = claims.username
    row.approved_sub = claims.sub
    row.updated_at = now
    await db.commit()

    logger.info("CLI login %s request_id=%s sub=%s", row.status, row.id, claims.sub)
    return {"status": row.status}


@router.post(
    "/token",
    summary="Redeem an approved CLI login for tokens (polled by the CLI)",
)
async def redeem_cli_login(
    body: TokenRequest,
    db: AsyncSession = Depends(get_db),
    minter: CliTokenMinter = Depends(get_token_minter),
) -> dict:
    settings = get_settings()
    cli_client_id = _require_cli_client_configured()

    code_hash = _hash_device_code(body.device_code)
    result = await db.execute(select(CliAuthRequest).where(CliAuthRequest.device_code_hash == code_hash))
    row = result.scalars().first()

    now = datetime.now(UTC)
    if row is None or row.status == "consumed" or row.expires_at.replace(tzinfo=UTC) < now:
        # One terminal answer for gone/expired/replayed — the CLI restarts the flow.
        raise HTTPException(status_code=410, detail={"error": "expired", "message": "Login request expired or already used. Re-run login --web."})
    if row.status == "denied":
        raise HTTPException(status_code=403, detail={"error": "access_denied", "message": "The login was denied in the browser."})
    if row.status == "pending":
        # 202: approval hasn't happened yet — the CLI keeps polling.
        raise HTTPException(status_code=202, detail={"error": "authorization_pending", "message": "Waiting for browser approval."})

    # Atomically claim the approved row so concurrent polls mint at most once.
    claimed = await db.execute(
        update(CliAuthRequest)
        .where(CliAuthRequest.id == row.id, CliAuthRequest.status == "approved")
        .values(status="consumed", updated_at=now)
        .returning(CliAuthRequest.id)
    )
    await db.commit()
    if claimed.scalar_one_or_none() is None:
        raise HTTPException(status_code=410, detail={"error": "expired", "message": "Login request expired or already used. Re-run login --web."})

    try:
        auth_result = minter.mint(row.approved_username or "", cli_client_id)
    except Exception:
        # Give the row back so the CLI's next poll can retry the mint.
        await db.execute(update(CliAuthRequest).where(CliAuthRequest.id == row.id).values(status="approved"))
        await db.commit()
        logger.exception("CLI token mint failed request_id=%s", row.id)
        raise HTTPException(status_code=502, detail={"error": "mint_failed", "message": "Could not mint tokens; the CLI will retry."})

    logger.info("CLI login redeemed request_id=%s sub=%s", row.id, row.approved_sub)
    return {
        "token_type": "Bearer",
        "access_token": auth_result["AccessToken"],
        "id_token": auth_result.get("IdToken", ""),
        "refresh_token": auth_result.get("RefreshToken", ""),
        "expires_in": auth_result.get("ExpiresIn", 3600),
        "client_id": cli_client_id,
        "user_pool_id": settings.cognito_user_pool_id,
        "region": settings.aws_region,
    }


@router.post(
    "/refresh",
    summary="Renew a CLI token set from a refresh token (no AWS creds on the client)",
)
async def refresh_cli_login(
    body: RefreshRequest,
    minter: CliTokenMinter = Depends(get_token_minter),
) -> dict:
    """Server-side token renewal for `bg-cognito-auth.sh`.

    The CLI app client rotates refresh tokens, so the renewal goes through the
    pool's OAuth2 token endpoint — the only Cognito mechanism that supports
    rotation (see CliTokenMinter.refresh). The gateway makes that call on the
    CLI's behalf so the laptop needs nothing but its on-disk refresh token.
    Possession of a valid refresh token IS the credential, exactly as with
    Cognito's own token endpoint, so no Authorization header is required (the
    access token is typically already expired by the time this is called).
    """
    cli_client_id = _require_cli_refresh_configured()

    try:
        auth_result = await minter.refresh(body.refresh_token, cli_client_id)
    except CliRefreshExpiredError:
        # A dead/rotated-away/revoked refresh token is terminal — the CLI must
        # start a fresh `login --web`, not retry — so map it to 401.
        raise HTTPException(
            status_code=401,
            detail={
                "error": "refresh_expired",
                "message": "Your CLI session has expired. Run `login --web` to sign in again.",
            },
        )
    except Exception:
        # Timeouts, 5xx, unusable bodies: retryable, so 502 and the CLI backs off.
        logger.exception("CLI token refresh failed")
        raise HTTPException(
            status_code=502,
            detail={"error": "refresh_failed", "message": "Could not refresh tokens; the CLI will retry."},
        )

    return {
        "token_type": "Bearer",
        "access_token": auth_result["AccessToken"],
        "id_token": auth_result.get("IdToken", ""),
        # With rotation enabled this is a NEW refresh token that supersedes the
        # one just presented; the CLI must persist it or the next refresh fails.
        "refresh_token": auth_result.get("RefreshToken", ""),
        "expires_in": auth_result.get("ExpiresIn", 3600),
    }


@router.post("/revoke")
async def revoke_cli_login(
    body: RefreshRequest,
    minter: CliTokenMinter = Depends(get_token_minter),
) -> dict:
    cli_client_id = _require_cli_refresh_configured()
    try:
        await minter.revoke(body.refresh_token, cli_client_id)
    except CliRefreshUnavailableError as exc:
        raise HTTPException(
            status_code=502,
            detail={"error": "revoke_failed", "message": "Could not confirm CLI token revocation; retry logout."},
        ) from exc
    return {"revoked": True}
