"""Non-mutating identity checks for an existing EKS target."""

import asyncio
import base64
import binascii
import json
import ssl
from urllib.parse import quote, urlsplit

import boto3
import httpx
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.adapters.product_aws_session import refusal
from app.config import settings
from app.services.eks_auth import EksAuthError, build_cluster_token


async def inspect_existing_target(
    body, connection, credentials, *, verified_namespace_uid=None
):
    deadline = (
        asyncio.get_running_loop().time()
        + settings.superplane_registration_timeout_seconds
    )
    region = body.region
    account = body.aws_account_id
    role_name = connection["scopes"]["role_arn"].split("/")[-1]
    keys = {
        "AccessKeyId": credentials["access_key_id"],
        "SecretAccessKey": credentials["secret_access_key"],
        "SessionToken": credentials["session_token"],
    }

    def read_provider():
        session = boto3.Session(
            aws_access_key_id=keys["AccessKeyId"],
            aws_secret_access_key=keys["SecretAccessKey"],
            aws_session_token=keys["SessionToken"],
            region_name=region,
        )
        configuration = Config(
            connect_timeout=3, read_timeout=3, retries={"max_attempts": 0}
        )
        identity = session.client(
            "sts", region_name=region, config=configuration
        ).get_caller_identity()
        cluster = session.client(
            "eks", region_name=region, config=configuration
        ).describe_cluster(name=body.cluster_name)["cluster"]
        return identity, cluster

    try:
        identity, cluster = await asyncio.wait_for(
            asyncio.to_thread(read_provider),
            timeout=max(0, deadline - asyncio.get_running_loop().time()),
        )
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code", "")
        if code in {
            "AccessDenied",
            "AccessDeniedException",
            "ResourceNotFoundException",
            "UnauthorizedOperation",
        }:
            raise refusal(
                422,
                "target_access_denied",
                "AWS target identity or EKS access is unavailable",
            ) from None
        raise refusal(
            503, "target_unavailable", "AWS target lookup is unavailable"
        ) from None
    except (BotoCoreError, TimeoutError, KeyError, ValueError):
        raise refusal(
            503, "target_unavailable", "AWS target lookup is unavailable"
        ) from None

    if not isinstance(identity, dict) or not isinstance(cluster, dict):
        raise refusal(503, "target_unavailable", "AWS target response is invalid")
    expected_arn = f"arn:aws:eks:{region}:{account}:cluster/{body.cluster_name}"
    if (
        identity.get("Account") != account
        or not identity.get("Arn", "").startswith(
            f"arn:aws:sts::{account}:assumed-role/{role_name}/"
        )
        or cluster.get("arn") != expected_arn
        or cluster.get("name") != body.cluster_name
        or cluster.get("status") != "ACTIVE"
        or not cluster.get("createdAt")
    ):
        raise refusal(
            422,
            "target_identity_mismatch",
            "AWS identity or ACTIVE EKS cluster does not match the requested target",
        )
    endpoint = cluster.get("endpoint")
    try:
        parsed = urlsplit(endpoint or "")
    except ValueError:
        raise refusal(
            422, "target_tls_invalid", "EKS endpoint is not a valid HTTPS origin"
        ) from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise refusal(
            422, "target_tls_invalid", "EKS endpoint is not a valid HTTPS origin"
        )
    try:
        encoded_ca = cluster["certificateAuthority"]["data"]
        ca = base64.b64decode(encoded_ca, validate=True).decode("ascii")
        tls = ssl.create_default_context(cadata=ca)
        token = build_cluster_token(body.cluster_name, keys, region)
    except (
        KeyError,
        ValueError,
        UnicodeDecodeError,
        binascii.Error,
        ssl.SSLError,
        EksAuthError,
    ):
        raise refusal(
            422, "target_tls_invalid", "EKS certificate authority or token is invalid"
        ) from None
    if verified_namespace_uid is not None:
        # The management composition obtained this UID through its installed
        # issuer. Product compute credentials need no management Kubernetes RBAC.
        if not isinstance(verified_namespace_uid, str) or not verified_namespace_uid:
            raise refusal(
                422, "namespace_identity_mismatch", "Verified namespace UID is invalid"
            )
        return {
            "cluster_arn": expected_arn,
            "endpoint": endpoint,
            "namespace_uid": verified_namespace_uid,
            "cluster_created_at": cluster["createdAt"].isoformat(),
        }
    namespace_path = "/api/v1/namespaces/" + quote(body.namespace, safe="")
    try:
        async with (
            asyncio.timeout_at(deadline),
            httpx.AsyncClient(
                verify=tls,
                follow_redirects=False,
                trust_env=False,
                timeout=min(
                    settings.adp_vault_timeout_seconds,
                    max(0.001, deadline - asyncio.get_running_loop().time()),
                ),
            ) as client,
            client.stream(
                "GET",
                endpoint.rstrip("/") + namespace_path,
                headers={"Authorization": "Bearer " + token},
            ) as response,
        ):
            if response.status_code == 404:
                raise refusal(422, "namespace_missing", "Existing namespace is missing")
            if response.status_code in {401, 403}:
                raise refusal(
                    422,
                    "namespace_access_denied",
                    "Existing namespace access is denied",
                )
            if response.status_code != 200:
                raise refusal(
                    503, "target_unavailable", "Kubernetes API is unavailable"
                )
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > 65536:
                    raise refusal(
                        503,
                        "target_unavailable",
                        "Kubernetes response is too large",
                    )
        namespace = json.loads(data)
    except TimeoutError:
        raise refusal(503, "target_unavailable", "Kubernetes API timed out") from None
    except httpx.HTTPError:
        raise refusal(
            503, "target_unavailable", "Kubernetes API or TLS connection is unavailable"
        ) from None
    except (ValueError, UnicodeDecodeError):
        raise refusal(
            503, "target_unavailable", "Kubernetes namespace response is invalid"
        ) from None
    if not isinstance(namespace, dict):
        raise refusal(
            503, "target_unavailable", "Kubernetes namespace response is invalid"
        )
    metadata = namespace.get("metadata")
    status = namespace.get("status")
    if not isinstance(metadata, dict) or not isinstance(status, dict):
        raise refusal(
            503, "target_unavailable", "Kubernetes namespace response is invalid"
        )
    namespace_uid = metadata.get("uid")
    if (
        metadata.get("name") != body.namespace
        or status.get("phase") != "Active"
        or not isinstance(namespace_uid, str)
        or not namespace_uid
    ):
        raise refusal(
            422,
            "namespace_identity_mismatch",
            "Namespace name, UID or phase is invalid",
        )
    return {
        "cluster_arn": expected_arn,
        "endpoint": endpoint,
        "namespace_uid": namespace_uid,
        "cluster_created_at": cluster["createdAt"].isoformat(),
    }
