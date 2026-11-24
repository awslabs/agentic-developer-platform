"""Read the immutable registered EKS receipt from the bound domain database."""

import hashlib
import json
import re
from urllib.parse import urlsplit

from fastapi import HTTPException

from src.internal.domain_operation_store import domain_connect, harness

FIELDS = frozenset(
    {
        "aws_account_id",
        "region",
        "cluster_arn",
        "endpoint",
        "namespace",
        "namespace_uid",
        "cluster_created_at",
        "product_id",
        "project_id",
        "credential_reference_id",
        "role_arn",
    }
)


def registered_aws_request(parameters):
    from src.internal.domain_closed_cleanup_source import native_paths

    native_paths()
    from superplane_contracts.registered_request import is_registered_aws_request

    return is_registered_aws_request(parameters)


async def registered_target(binding, operation, *, account, credential_id, region):
    """The operation selects a row; its request never supplies target authority."""
    async with domain_connect(binding) as connection:
        row = await connection.fetchrow(
            "SELECT w.name AS workspace_name, w.status AS workspace_status, "
            "w.namespace_name, w.operation_request_json, "
            "c.name AS cluster_name, c.status AS cluster_status, c.cloud_provider, "
            "c.eks_cluster_arn, c.endpoint, c.actual_state_json, "
            "a.provider, a.status AS account_status, a.account_identifier, "
            "a.cross_account_role_arn, a.adp_credential_ids_json, o.adp_org_id "
            "FROM workspaces w JOIN organizations o ON o.id=w.org_id "
            "JOIN clusters c ON c.id=w.cluster_id AND c.org_id=w.org_id AND c.workspace_id=w.id "
            "JOIN cloud_accounts a ON a.id=w.aws_account_id AND a.org_id=w.org_id "
            "WHERE w.id::text=$1 AND w.org_id::text=$2",
            operation["workspace_id"],
            binding.org_id,
        )
    try:
        row = dict(row)
        receipt = json.loads(row["operation_request_json"])
        external = row["actual_state_json"]
        if isinstance(external, str):
            external = json.loads(external)
        references = json.loads(row["adp_credential_ids_json"])
        endpoint = urlsplit(receipt["endpoint"])
        receipt_digest = hashlib.sha256(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        allowed_regions = {receipt["region"]}
        if region is not None and region != receipt["region"]:
            identity = harness("identity")
            request = identity.decode_payload(operation["request_payload"])
            parameters = request.parameters
            regions = json.loads(parameters["registered_regions"])
            bindings = json.loads(parameters["controller_regions"])
            plan = json.loads(parameters["controller_plan"])
            if (
                identity.payload_digest(request) != operation["plan_digest"]
                or not registered_aws_request(parameters)
                or plan["cluster_arn"] != receipt["cluster_arn"]
                or plan["provider_account_id"] != account
                or not isinstance(regions, list)
                or not regions
                or regions != [item["region"] for item in bindings]
                or any(not isinstance(item, str) or not re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-[0-9]", item) for item in regions)
                or len(set(regions)) != len(regions)
                or hashlib.sha256(json.dumps(bindings, sort_keys=True, separators=(",", ":")).encode()).hexdigest() != plan["regions_sha256"]
            ):
                raise ValueError("compute regions differ from admission")
            allowed_regions.update(regions)
        if (
            set(receipt) != FIELDS | {"schema_version", "name", "cluster_name"}
            or receipt["schema_version"] != 1
            or any(not isinstance(receipt[key], str) or not receipt[key] for key in FIELDS | {"name", "cluster_name"})
            or row["adp_org_id"] != binding.adp_org_id
            or row["workspace_status"] != "registered"
            or row["cluster_status"] != "registered"
            or row["cloud_provider"] != "aws"
            or row["provider"] != "aws"
            or row["account_status"] not in {"registered", "Active"}
            or receipt["name"] != row["workspace_name"]
            or receipt["cluster_name"] != row["cluster_name"]
            or receipt["namespace"] != row["namespace_name"]
            or receipt["cluster_arn"] != row["eks_cluster_arn"]
            or receipt["endpoint"] != row["endpoint"]
            or receipt["aws_account_id"] != row["account_identifier"]
            or receipt["aws_account_id"] != account
            or receipt["credential_reference_id"] != credential_id
            or (region is not None and region not in allowed_regions)
            or receipt["namespace_uid"] != external["external_registration"]["namespace_uid"]
            or receipt["cluster_created_at"] != external["external_registration"]["cluster_created_at"]
            or receipt_digest != external["external_registration"]["binding_digest"]
            or not isinstance(references, list)
            or credential_id not in references
            or row["cross_account_role_arn"] not in (None, "", receipt["role_arn"])
            or not re.fullmatch(r"[0-9]{12}", account)
            or not re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-[0-9]", receipt["region"])
            or not re.fullmatch(r"arn:aws:iam::" + re.escape(account) + r":role/[A-Za-z0-9+=,.@_/-]+", receipt["role_arn"])
            or not re.fullmatch(
                r"arn:aws:eks:" + re.escape(receipt["region"]) + ":" + re.escape(account) + r":cluster/[A-Za-z0-9_-]+", receipt["cluster_arn"]
            )
            or endpoint.scheme != "https"
            or not endpoint.hostname
            or endpoint.netloc.lower() != endpoint.hostname
            or endpoint.path not in ("", "/")
            or endpoint.query
            or endpoint.fragment
        ):
            raise ValueError("registered receipt changed")
        return receipt
    except (TypeError, ValueError, KeyError, AttributeError):
        raise HTTPException(403, "registered target unavailable") from None
