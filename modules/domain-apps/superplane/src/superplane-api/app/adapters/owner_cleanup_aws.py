"""Current human Product AWS access for observation-only cancellation cleanup."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import quote

import boto3
import httpx
from botocore.config import Config
from harness_jobs.identity import OperationRefused

from app.adapters.product_aws_session import product_session, trusted_origin
from app.config import settings


def require(value):
    if not value:
        raise OperationRefused(
            "Current owner Product AWS cleanup authority unavailable"
        )


def validate_metadata(values, binding):
    require(isinstance(values, list))
    rows = [
        v
        for v in values
        if isinstance(v, dict) and v.get("id") == binding["credential_reference_id"]
    ]
    require(len(rows) == 1)
    row = rows[0]
    require(
        row.get("service") == "aws"
        and row.get("credential_type") == "aws_role"
        and row.get("scope") == "product"
        and row.get("product_id") == binding["product_id"]
        and row.get("agent_consent") is True
        and isinstance(row.get("scopes"), dict)
        and row["scopes"].get("account_id") == binding["aws_account_id"]
        and row["scopes"].get("role_arn") == binding["role_arn"]
    )
    if row.get("expires_at") is not None:
        expiry = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
        require(expiry.tzinfo is not None and expiry > datetime.now(UTC))


async def metadata(request, binding):
    token = request.headers.get("authorization", "")
    require(token.startswith("Bearer ") and bool(token[7:].strip()))
    url = (
        trusted_origin(settings.adp_gateway_public_url)
        + "/auth/credentials/aws/product/"
        + quote(binding["product_id"], safe="")
        + "/connections"
    )
    async with httpx.AsyncClient(
        trust_env=False, follow_redirects=False, timeout=10
    ) as client:
        async with client.stream(
            "GET", url, headers={"Authorization": token}
        ) as response:
            require(response.status_code == 200)
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                raw.extend(chunk)
                require(len(raw) <= 2**20)
    import json

    validate_metadata(json.loads(raw), binding)


async def session(request, binding):
    body = SimpleNamespace(**binding)
    project, connection, credentials = await product_session(
        request.headers.get("authorization", ""), body
    )
    require(
        project == binding["project_id"]
        and connection["scopes"]["role_arn"] == binding["role_arn"]
    )
    expiry = datetime.fromisoformat(credentials["expiration"].replace("Z", "+00:00"))
    require(expiry.tzinfo is not None and expiry > datetime.now(UTC))
    value = boto3.Session(
        aws_access_key_id=credentials["access_key_id"],
        aws_secret_access_key=credentials["secret_access_key"],
        aws_session_token=credentials["session_token"],
        region_name=binding["region"],
    )
    sts = value.client(
        "sts",
        region_name=binding["region"],
        config=Config(
            connect_timeout=3, read_timeout=10, retries={"total_max_attempts": 1}
        ),
    )
    identity = await asyncio.to_thread(sts.get_caller_identity)
    prefix = f"arn:aws:sts::{binding['aws_account_id']}:assumed-role/{binding['role_arn'].rsplit('/', 1)[1]}/"
    require(
        identity.get("Account") == binding["aws_account_id"]
        and identity.get("Arn", "").startswith(prefix)
        and identity["Arn"][len(prefix) :]
    )
    value._superplane_role_arn = binding["role_arn"]
    return value
