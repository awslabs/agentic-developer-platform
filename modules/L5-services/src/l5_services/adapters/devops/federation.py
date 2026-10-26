"""Exchange an authorized native-space selection for a bounded AWS console handoff."""

import asyncio
import base64
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlencode, urlsplit

from fastapi import HTTPException

from l5_services.adapters.devops.spaces import SpaceSelection


def _role_account(role_arn: str, account_id: str) -> bool:
    return bool(re.fullmatch(
        rf"arn:aws:iam::{account_id}:role/[A-Za-z0-9_+=,.@/-]{{1,128}}", role_arn,
    ))


async def mint_browser_launch(selection: SpaceSelection, *, native_space_id: str,
                              launcher_role_arn: str, operator_role_arn: str,
                              user_id: str, issuer: str, sts_client, federation_client,
                              now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    try:
        selection.fingerprint()
        issuer_url = urlsplit(issuer)
    except (TypeError, ValueError):
        raise HTTPException(503, detail={"code": "launch_configuration_unavailable"}) from None
    if (not user_id or len(user_id) > 255
            or not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", selection.region)
            or not re.fullmatch(r"[A-Za-z0-9-]{3,128}", native_space_id)
            or not _role_account(launcher_role_arn, selection.account_id)
            or not _role_account(operator_role_arn, selection.account_id)
            or launcher_role_arn == operator_role_arn
            or issuer_url.scheme != "https" or not issuer_url.hostname
            or issuer_url.username or issuer_url.password
            or issuer_url.path not in {"", "/"} or issuer_url.query or issuer_url.fragment):
        raise HTTPException(503, detail={"code": "launch_configuration_unavailable"})

    subject = "adp-" + hashlib.sha256(f"{selection.tenant_id}:{user_id}".encode()).hexdigest()[:32]
    try:
        assumed = await asyncio.to_thread(sts_client.assume_role,
            RoleArn=launcher_role_arn, RoleSessionName=subject,
            SourceIdentity=subject, DurationSeconds=900,
        )
        assumed_arn = assumed["AssumedRoleUser"]["Arn"]
        expected = f"arn:aws:sts::{selection.account_id}:assumed-role/{launcher_role_arn.rsplit('/', 1)[-1]}/{subject}"
        if assumed_arn != expected:
            raise ValueError("assumed role does not match selection")
        credentials = assumed["Credentials"]
        session = json.dumps({"sessionId": credentials["AccessKeyId"],
                              "sessionKey": credentials["SecretAccessKey"],
                              "sessionToken": credentials["SessionToken"]}, separators=(",", ":"))
        response = await federation_client.post(
            "https://signin.aws.amazon.com/federation",
            data={"Action": "getSigninToken", "Session": session},
            follow_redirects=False, timeout=10,
        )
        if response.status_code != 200 or len(response.content) > 4096:
            raise ValueError("federation refused session")
        ticket = response.json()["SigninToken"]
        if not isinstance(ticket, str) or not 1 <= len(ticket) <= 2048:
            raise ValueError("invalid federation ticket")
    except Exception:
        raise HTTPException(503, detail={"code": "federation_unavailable"}) from None

    native = f"https://{native_space_id}.aidevops.global.app.aws/"
    encoded_native = quote(base64.b64encode(native.encode()).decode(), safe="")
    destination = (f"https://{selection.region}.console.aws.amazon.com/aidevops/home"
                   f"?region={selection.region}#/agent-spaces/{native_space_id}/launch?redirect={encoded_native}")
    launch_url = "https://signin.aws.amazon.com/federation?" + urlencode({
        "Action": "login", "Issuer": issuer, "Destination": destination, "SigninToken": ticket,
    })
    if len(launch_url) > 2048:
        raise HTTPException(503, detail={"code": "federation_unavailable"})
    return {"binding_id": selection.binding_id, "launch_url": launch_url,
            "expires_at": (now + timedelta(minutes=15)).isoformat().replace("+00:00", "Z")}
