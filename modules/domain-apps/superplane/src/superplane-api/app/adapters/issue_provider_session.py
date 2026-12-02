"""Use the existing AWS broker with a live original issue's protected authority."""

import asyncio
import json
import re
from datetime import UTC, datetime

import boto3
import botocore.auth
import botocore.awsrequest
from botocore.config import Config
from fastapi import HTTPException


async def aws_session(request, credential_id, account_id, region, role_arn):
    """Keep temporary credentials in the trusted API and verify their real target.

    The API signer still needs the existing broker's registry capability. Missing
    capability is an explicit refusal, never a reason to use ambient AWS access.
    The caller supplies the connection and role from its stored, validated plan.
    """
    admitted = getattr(request.state, "issue_admission", None)
    transport = getattr(getattr(request.app.state, "current_identity_reader", None), "transport", None)
    if (
        not isinstance(admitted, dict)
        or not admitted.get("user_id")
        or not admitted.get("product_run_id")
        or transport is None
        or not isinstance(credential_id, str)
        or not credential_id
        or not all(isinstance(value, str) for value in (account_id, region, role_arn))
        or not re.fullmatch(r"[0-9]{12}", account_id)
        or not re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-[0-9]", region)
        or not re.fullmatch(r"arn:aws:iam::" + re.escape(account_id) + r":role/[A-Za-z0-9+=,.@_/-]+", role_arn)
    ):
        raise HTTPException(403, "original issue AWS authority unavailable")
    proof = {
        key: request.headers.get(key, "")
        for key in ("X-Adp-Run-Credential", "X-Adp-Workload-Token")
    }
    if not all(proof.values()):
        raise HTTPException(403, "original issue worker proof unavailable")
    body = {
        "user_id": admitted["user_id"],
        "agent_id": "superplane-issue-execution",
        "task_id": admitted["product_run_id"],
        "invocation_id": admitted["product_run_id"],
        "service": "aws",
        "credential_id": credential_id,
        "purpose": "Verify the original registered issue deployment",
    }
    encoded = json.dumps(body, separators=(",", ":"), allow_nan=False).encode()
    url = transport.endpoint + "/internal/v1/credential-assume-role"

    def sign():
        credentials = transport.session.get_credentials()
        if credentials is None:
            raise ValueError("API signing identity unavailable")
        signed = botocore.awsrequest.AWSRequest(
            method="POST", url=url, data=encoded,
            headers={"Content-Type": "application/json", **proof},
        )
        botocore.auth.SigV4Auth(
            credentials.get_frozen_credentials(), "execute-api", transport.region
        ).add_auth(signed)
        return dict(signed.headers)

    try:
        headers = await asyncio.to_thread(sign)
        response = await transport.client.post(url, content=encoded, headers=headers)
    except Exception:
        raise HTTPException(503, "original issue AWS broker unavailable") from None
    if response.status_code != 200:
        status = response.status_code if response.status_code in {401, 403, 404, 409} else 503
        raise HTTPException(status, "original issue AWS broker refused")
    try:
        if len(response.content) > 65536:
            raise ValueError("oversized broker response")
        data = response.json()
        expiry = datetime.fromisoformat(data["expiration"].replace("Z", "+00:00"))
        if expiry.tzinfo is None or expiry <= datetime.now(UTC):
            raise ValueError("expired AWS session")
        if any(not isinstance(data.get(key), str) or not data[key] for key in ("access_key_id", "secret_access_key", "session_token")):
            raise ValueError("incomplete AWS session")
        session = boto3.Session(
            aws_access_key_id=data["access_key_id"],
            aws_secret_access_key=data["secret_access_key"],
            aws_session_token=data["session_token"],
            region_name=region,
        )
        sts = session.client("sts", region_name=region, config=Config(connect_timeout=5, read_timeout=15, retries={"total_max_attempts": 1}))
        identity = await asyncio.to_thread(sts.get_caller_identity)
        expected = "arn:aws:sts::" + account_id + ":assumed-role/" + role_arn.rsplit("/", 1)[1] + "/"
        if identity.get("Account") != account_id or not identity.get("Arn", "").startswith(expected) or not identity["Arn"][len(expected):]:
            raise ValueError("AWS broker returned a different role")
    except Exception:
        raise HTTPException(403, "original issue AWS session target unverified") from None
    session._superplane_role_arn = role_arn
    return session
