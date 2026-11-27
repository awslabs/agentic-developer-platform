"""Existing EKS authentication using the admitted Product session, held only in memory."""

import asyncio
from datetime import datetime
from types import SimpleNamespace

from botocore.exceptions import BotoCoreError, ClientError
from harness_jobs.identity import OperationRefused
from superplane_contracts.registered_profiles import valid_binding
from superplane_contracts.registered_request import is_registered_aws_request

from .provider_session import session_for
from .registered_readiness import pinned_context


async def credentials(authority, operation, target, management_endpoint):
    binding = target.get("registered_binding")
    if (
        authority is None
        or not is_registered_aws_request(operation.request.parameters)
        or not valid_binding(binding)
        or any(
            target.get(key) != binding[key]
            for key in ("endpoint", "cluster_arn", "namespace", "namespace_uid")
        )
        or binding["endpoint"].rstrip("/") == management_endpoint.rstrip("/")
        or target.get("membership_credential") is not None
    ):
        raise OperationRefused("registered Kubernetes credential binding unavailable")
    session = await session_for(authority, operation, binding["region"])
    if session._superplane_role_arn != binding["role_arn"]:
        raise OperationRefused("registered Kubernetes provider role changed")

    def authenticate():
        from superplane_bootstrap.closed_cleanup_kube import token

        name = binding["cluster_arn"].rsplit("/", 1)[1]
        cluster = session.client("eks", region_name=binding["region"]).describe_cluster(
            name=name
        )["cluster"]
        if (
            cluster["arn"] != binding["cluster_arn"]
            or cluster["endpoint"] != binding["endpoint"]
            or cluster["status"] != "ACTIVE"
            or cluster["createdAt"]
            != datetime.fromisoformat(binding["cluster_created_at"])
        ):
            raise OperationRefused("registered Kubernetes cluster identity changed")
        tls = pinned_context(cluster["certificateAuthority"]["data"])
        bearer = token(
            session, SimpleNamespace(region=binding["region"], cluster_name=name)
        )
        return bearer, tls

    try:
        return await asyncio.to_thread(authenticate)
    except (BotoCoreError, ClientError, KeyError, TypeError, ValueError, OSError):
        raise OperationRefused(
            "registered Kubernetes authentication unavailable"
        ) from None
