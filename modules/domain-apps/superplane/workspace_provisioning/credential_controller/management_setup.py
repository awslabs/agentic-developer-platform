"""One-time registry preparation by the existing privileged installation job.

The caller has already verified the installed issuer, EKS target and projection
identities. This writes domain inventory only; it never adopts infrastructure
ownership or creates AWS/Kubernetes resources.
"""

import json
from datetime import datetime
from uuid import uuid4

from superplane_bootstrap.errors import BootstrapRefused


async def prepare(connection, authority, issuer):
    doc, target = authority.document, authority.document["target"]
    created = getattr(issuer, "observed_cluster_created_at", None)
    if (
        not connection.is_in_transaction()
        or target != doc["management_target"]
        or issuer.target.cluster_arn != target["cluster_arn"]
        or issuer.target.endpoint != target["endpoint"]
        or not isinstance(created, datetime)
        or created.tzinfo is None
    ):
        raise BootstrapRefused(
            "management registration requires verified installed target identity"
        )
    org, cluster_id = doc["org_id"], doc["cluster_id"]
    # Serialize with ordinary registration and other installations in this org.
    source_org = await connection.fetchval(
        "SELECT adp_org_id FROM organizations WHERE id::text=$1 FOR UPDATE", org
    )
    if not source_org:
        raise BootstrapRefused(
            "management registration requires an existing ADP organization"
        )
    rows = await connection.fetch(
        "SELECT id::text, workspace_id, status, cloud_provider, cluster_type, "
        "sharing_enabled, platform_eligible, eks_cluster_arn, endpoint, name, actual_state_json "
        "FROM clusters WHERE org_id::text=$1 AND (id::text=$2 OR eks_cluster_arn=$3 OR name=$4) FOR UPDATE",
        org,
        cluster_id,
        target["cluster_arn"],
        target["cluster_name"],
    )
    identity = {"cluster_created_at": created.isoformat(), "management_namespace": True}
    if rows:
        row = rows[0]
        actual = row["actual_state_json"]
        try:
            if isinstance(actual, str):
                actual = json.loads(actual)
            external = actual["external_registration"]
        except (KeyError, TypeError, ValueError):
            raise BootstrapRefused(
                "existing cluster is not a management namespace registration"
            ) from None
        if (
            len(rows) != 1
            or row["id"] != cluster_id
            or row["workspace_id"] is not None
            or row["status"] != "registered"
            or row["cloud_provider"] != "aws"
            or row["cluster_type"] != "eks"
            or not row["sharing_enabled"]
            or not row["platform_eligible"]
            or row["eks_cluster_arn"] != target["cluster_arn"]
            or row["endpoint"] != target["endpoint"]
            or row["name"] != target["cluster_name"]
            or external != identity
        ):
            raise BootstrapRefused(
                "management preparation cannot replace or reassign an existing cluster"
            )
    else:
        await connection.execute(
            "INSERT INTO clusters(id,org_id,name,status,cloud_provider,cluster_type,"
            "sharing_enabled,platform_eligible,eks_cluster_arn,endpoint,actual_state_json) "
            "VALUES($1::text::uuid,$2::text::uuid,$3,'registered','aws','eks',true,true,$4,$5,$6::jsonb)",
            cluster_id,
            org,
            target["cluster_name"],
            target["cluster_arn"],
            target["endpoint"],
            json.dumps({"external_registration": identity}, sort_keys=True),
        )
    account = await connection.fetchrow(
        "SELECT id::text,provider,status FROM cloud_accounts WHERE org_id::text=$1 AND account_identifier=$2 FOR UPDATE",
        org,
        target["account_id"],
    )
    if account is not None:
        if account["provider"] != "aws" or account["status"] not in {
            "registered",
            "Active",
        }:
            raise BootstrapRefused(
                "management account conflicts with existing inventory"
            )
    else:
        await connection.execute(
            "INSERT INTO cloud_accounts(id,org_id,provider,account_identifier,friendly_name,"
            "provisioning_mode,status,adp_credential_ids_json) "
            "VALUES($1::text::uuid,$2::text::uuid,'aws',$3,'Management cluster account','customer_onboarded','registered','[]')",
            str(uuid4()),
            org,
            target["account_id"],
        )
