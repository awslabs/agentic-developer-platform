"""Read the immutable registered EKS receipt from the bound domain database."""

import hashlib
import json
import re
from types import SimpleNamespace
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


async def registered_target(binding, operation, *, account, credential_id, region, require_management=False):
    """The operation selects a row; its request never supplies target authority."""
    async with domain_connect(binding) as connection:
        row = await connection.fetchrow(
            "SELECT w.id::text AS workspace_id, w.org_id::text AS org_id, "
            "w.operation_id::text AS operation_id, w.cluster_id::text AS cluster_id, "
            "w.shared_cluster_id::text AS shared_cluster_id, w.isolation_mode, "
            "w.name AS workspace_name, w.status AS workspace_status, "
            "w.namespace_name, w.operation_request_json, "
            "c.name AS cluster_name, c.status AS cluster_status, c.cloud_provider, "
            "c.eks_cluster_arn, c.endpoint, c.actual_state_json, c.sharing_enabled, c.platform_eligible, "
            "to_jsonb(m) AS membership, to_jsonb(r) AS registration, "
            "a.provider, a.status AS account_status, a.account_identifier, "
            "a.cross_account_role_arn, a.adp_credential_ids_json, o.adp_org_id "
            "FROM workspaces w JOIN organizations o ON o.id=w.org_id "
            "JOIN clusters c ON c.id=w.cluster_id AND c.org_id=w.org_id "
            "AND (c.workspace_id=w.id OR w.shared_cluster_id=c.id) "
            "JOIN cloud_accounts a ON a.id=w.aws_account_id AND a.org_id=w.org_id "
            "LEFT JOIN cluster_memberships m ON m.workspace_id=w.id AND m.org_id=w.org_id "
            "AND m.cluster_id=c.id AND m.state='active' "
            "LEFT JOIN cluster_registration_requests r ON r.workspace_id=w.id AND r.org_id=w.org_id "
            "AND r.operation_id=w.operation_id "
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
        shared = row.get("shared_cluster_id") is not None
        if require_management and not (
            shared and row.get("platform_eligible") is True and external.get("external_registration", {}).get("management_namespace") is True
        ):
            raise ValueError("Product access requires an installed management namespace")
        if shared:
            namespace_uid = _member_namespace(row, receipt, receipt_digest)
        else:
            namespace_uid = external["external_registration"]["namespace_uid"]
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
            or receipt["namespace_uid"] != namespace_uid
            or receipt["cluster_created_at"] != external["external_registration"]["cluster_created_at"]
            or (not shared and receipt_digest != external["external_registration"]["binding_digest"])
            or not isinstance(references, list)
            or credential_id not in references
            or (not shared and row["cross_account_role_arn"] not in (None, "", receipt["role_arn"]))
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


def _member_namespace(row, receipt, digest):
    """Use the domain's canonical membership check, not a second grant model."""
    from src.internal.domain_closed_cleanup_source import native_paths

    native_paths()
    from superplane_contracts.registered_membership import registered_membership

    def record(value):
        if isinstance(value, str):
            value = json.loads(value)
        return SimpleNamespace(**value) if isinstance(value, dict) else None

    workspace = SimpleNamespace(
        id=row["workspace_id"],
        org_id=row["org_id"],
        operation_id=row["operation_id"],
        cluster_id=row["cluster_id"],
        shared_cluster_id=row["shared_cluster_id"],
        isolation_mode=row["isolation_mode"],
        namespace_name=row["namespace_name"],
    )
    cluster = SimpleNamespace(id=row["cluster_id"], sharing_enabled=row["sharing_enabled"])
    return registered_membership(workspace, cluster, record(row["membership"]), record(row["registration"]), binding=receipt, digest=digest)
