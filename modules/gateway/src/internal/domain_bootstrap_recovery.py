"""Reconcile only the original bootstrap proven to precede its mutation journal."""

import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from src.internal.domain_operation_store import aws_client, domain_connect, harness
from src.internal.domain_provider_authority import read as read_authority
from src.internal.domain_provider_authority import tables
from src.internal.domain_provider_recovery import expired_execution_proof, require
from src.internal.domain_provider_session import sealed_target
from src.shared.domain_bootstrap_recovery import IDENTITY, record_id, validate
from src.shared.domain_provider_contract import digest, reserved
from src.shared.models.audit import AuditLog


def read_evidence(identity):
    table, _ = tables()
    key = record_id(identity)
    item = aws_client("dynamodb").get_item(TableName=table, Key={"record_id": {"S": key}}, ConsistentRead=True).get("Item")
    require(item is not None and set(item) == {"record_id", "document", "revision"})
    value = validate(json.loads(item["document"]["S"]))
    require(item["revision"]["S"] == digest(value) and value["record_id"] == key and all(value[k] == identity[k] for k in IDENTITY))
    return value


async def untouched(binding, operation, request):
    """Read protected domain journals; caller absence claims are never accepted."""
    async with domain_connect(binding) as connection:
        require(
            await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM workspaces WHERE id::text=$1 AND org_id::text=$2 "
                "AND provisioning_operation_id=$3 AND status='Provisioning' AND cluster_id IS NULL)",
                operation["workspace_id"],
                binding.org_id,
                operation["operation_id"],
            )
        )
        # Check the whole workspace, including prior operations. A revoked journal
        # still proves mutation was possible and must never authorize this retry.
        for table in ("workspace_bootstrap_authority", "workspace_bootstrap_reservations", "workspace_lifecycle_effects", "cluster_memberships"):
            require(
                not await connection.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM " + table + " WHERE workspace_id::text=$1)",
                    operation["workspace_id"],
                )
            )
        require(
            not await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM workspace_lifecycle_artifacts WHERE source_operation_id=$1)",
                operation["operation_id"],
            )
        )
        artifact = await connection.fetchrow(
            "SELECT * FROM workspace_lifecycle_artifacts WHERE artifact_id=$1 AND org_id=$2 AND workspace_id=$3",
            request.parameters["lifecycle_artifact_id"],
            operation["org_id"],
            operation["workspace_id"],
        )
        require(artifact is not None)
        metadata = json.loads(artifact["artifact_metadata_json"])
        outputs = {key: value["value"] for key, value in metadata["outputs"].items()}
        require(metadata.get("next_phase") == "bootstrap-workspace" and outputs.get("cluster_endpoint_public_access") is True)
        require(outputs.get("account_id") == json.loads(request.parameters["lifecycle_request"])["target_account_id"])
    return digest({k: artifact[k] for k in ("artifact_id", "source_operation_id", "artifact_metadata_json", "source_payload_digest")})


async def prove(db, store, binding, operation, lease, call):
    request = harness("identity").decode_payload(operation["request_payload"])
    p = request.parameters
    steps = harness("execution_descriptors").parse_execution_steps(p.get("execution_steps", ""))
    lifecycle = json.loads(p.get("lifecycle_request", "{}"))
    require(
        request.action == "provision"
        and p.get("runtime_config_sha256")
        and p.get("lifecycle_artifact_id")
        and not p.get("shared_membership")
        and lifecycle.get("mode") == "existing-account-managed"
        and len(steps) == 1
        and steps[0].provider == "superplane-lifecycle"
        and steps[0].step_id == steps[0].operation_kind == "bootstrap-workspace"
        and steps[0].target == p["lifecycle_artifact_id"]
    )
    credential, account = sealed_target(operation, lifecycle.get("region"))
    require(reserved(credential[0]))
    identity = {key: operation[key] for key in ("org_id", "workspace_id", "operation_id", "plan_digest")}
    identity.update(source_key=call["idempotency_key"], source_fence=call["fence_token"])
    evidence = await run_in_threadpool(read_evidence, identity)
    authority = await run_in_threadpool(read_authority, credential[0])
    mappings = await expired_execution_proof(store, binding, operation, lease)
    checked = datetime.fromisoformat(evidence["checked_at"])
    require(
        evidence["credential_id"] == credential[0]
        and evidence["adp_org_id"] == binding.adp_org_id
        and evidence["installation_id"] == authority["installation_id"]
        and evidence["account_id"] == authority["account_id"] == account
        and evidence["region"] == authority["region"] == lifecycle["region"]
        and authority["org_id"] == operation["org_id"]
        and authority["workspace_id"] == operation["workspace_id"]
        and authority["subject"] == operation["requester"]
        and evidence["source_principal"] == lease["holder"] == call["attempt_id"]
        and evidence["policy_sha256"] == p["lifecycle_policy_sha256"]
        and datetime.fromisoformat(evidence["source_acquired_at"]) == lease["acquired_at"]
        and checked >= lease["runtime_deadline"] + timedelta(seconds=900)
        and all(checked >= datetime.fromisoformat(m["expired_at"]) + timedelta(seconds=900) for m in mappings)
    )
    invocation, attempt = lease["holder"].rsplit("#", 1)
    record = await run_in_threadpool(store.authority.load_execution, invocation_id=invocation, tenant_id=binding.adp_org_id)
    raw = await run_in_threadpool(store._read, "TENANT#" + binding.adp_org_id, "EXEC#" + invocation)
    require(record is not None and attempt == "1" and record.workload_binding == evidence["workload_binding"])
    require(raw is not None and raw.get("pod_name", {}).get("S") == evidence["source_pod_name"])
    rows = (
        (
            await db.execute(
                select(AuditLog).where(
                    AuditLog.org_id == binding.adp_org_id,
                    AuditLog.event_type.in_(("paid_domain_provider_session_issued", "paid_provider_session_issued")),
                    AuditLog.details["operation_id"].as_string() == operation["operation_id"],
                )
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        expiry = datetime.fromisoformat(row.details["expires_at"])
        require(
            row.event_type == "paid_domain_provider_session_issued"
            and row.details["credential_id"] == credential[0]
            and expiry.tzinfo is not None
            and expiry <= checked <= datetime.now(UTC)
        )
    artifact_digest = await untouched(binding, operation, request)
    require(await run_in_threadpool(read_evidence, identity) == evidence)
    require(await run_in_threadpool(read_authority, credential[0]) == authority)
    require(await untouched(binding, operation, request) == artifact_digest)
    return {
        "evidence_kind": "bootstrap-journal-barrier-v1",
        "bootstrap_mutations_started": False,
        "original_authority_expired": True,
        "issued_sessions_expired": True,
        "owner_evidence_id": evidence["record_id"],
        "owner_evidence": evidence,
        "source_artifact_id": p["lifecycle_artifact_id"],
        "source_artifact_sha256": artifact_digest,
        "issuance_audit_ids": sorted(str(row.id) for row in rows),
        "mappings": mappings,
        "credential_id": credential[0],
        "account_id": account,
        "region": lifecycle["region"],
        "source_key": call["idempotency_key"],
        "checked_at": datetime.now(UTC).isoformat(),
    }
