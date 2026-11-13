"""One closed observer delivery successor under fresh original-human authority.

The operation/lease lock is held by dispatch throughout this path. No native
operation, claim, provider intent, reservation or budget is changed here.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.concurrency import run_in_threadpool

from src.agentauth.archived_worker_exit import ArchivedWorkerExitReader
from src.agentauth.bootstrap import BootstrapRefusedError, _iso, _key, envelope_digest
from src.agentauth.grants import AUTHORITY_PAID_DOMAIN_OPERATION, AgentAction, AuthorityReference, DelegatedGrant, TargetRelationship
from src.internal.domain_operation_store import aws_client

UUID = r"^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$"
KIND = "closed-domain-observation-delivery-v1"


class ObservationContinuation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["expired-unbound"] | None = None
    predecessor_invocation_id: str = Field(pattern=r"^domain-[a-f0-9]{32}$")
    expected_workload_uid: str | None = Field(default=None, pattern=UUID)
    expected_credential_epoch: int = Field(strict=True, ge=1)
    audit_id: str | None = Field(default=None, pattern=UUID)
    audit_at: str | None = Field(default=None, min_length=20, max_length=40)

    @model_validator(mode="after")
    def observation_boundary(self):
        evidence = (self.expected_workload_uid, self.audit_id, self.audit_at)
        if self.kind == "expired-unbound":
            if self.expected_credential_epoch != 1 or any(value is not None for value in evidence):
                raise ValueError("unbound observation cannot carry workload or exit evidence")
        elif any(value is None for value in evidence):
            raise ValueError("bound observation requires its workload and exit evidence")
        return self


def require(value):
    if not value:
        raise BootstrapRefusedError("closed observation delivery continuation refused")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


class _BoundObservationExitReader(ArchivedWorkerExitReader):
    """Historical exit evidence, never an allowlist for running old code.

    Only the closed path below constructs this reader after matching a protected
    POD/EXEC/assignment. An image may have changed after bootstrap. Safety rests
    on that exact workload's proved exit/absence, zero recovery claims/effects,
    and atomic credential revocation. A successor still uses the current verifier.
    """

    def __init__(self, *, binding, selector):
        super().__init__(
            client=aws_client("logs"),
            log_group=os.environ.get("AGENT_WORKER_AUDIT_LOG_GROUP", ""),
            namespace=binding.worker_namespace,
            service_account=binding.worker_service_account,
            image_digests=frozenset(binding.worker_image_digests),
            container_name=binding.worker_container,
        )
        self.selector = selector

    def _image_allowed(self, image):
        return re.fullmatch(r"sha256:[a-f0-9]{64}", image) is not None

    def _pod_allowed(self, pod):
        spec = pod["spec"]
        if len(spec.get("containers", [])) != 1 or spec.get("initContainers") or spec.get("ephemeralContainers"):
            return False
        worker = spec["containers"][0]
        selectors = [v for v in worker.get("env", []) if v.get("name") == "SUPERPLANE_OBSERVATION_ONLY"]
        mounts = [v for v in worker.get("volumeMounts", []) if v.get("name") == "state"]
        return bool(
            not worker.get("command")
            and not worker.get("args")
            and len(selectors) == 1
            and json.loads(selectors[0]["value"]) == self.selector
            and len(mounts) == 1
            and mounts[0].get("readOnly") is True
        )


def _check(store, raw, fields):
    return {
        "TableName": store.table,
        "Key": {key: raw[key] for key in ("pk", "sk")},
        "ConditionExpression": " AND ".join(f"#f{i} = :v{i}" for i in range(len(fields))),
        "ExpressionAttributeNames": {f"#f{i}": field for i, field in enumerate(fields)},
        "ExpressionAttributeValues": {f":v{i}": raw[field] for i, field in enumerate(fields)},
    }


async def require_unclaimed(connection, operation_id, predecessor):
    # The caller holds operation then lease locks, as native recovery does.
    # This intentionally covers only an observer that failed before any claim.
    require(
        not await connection.fetchval(
            "SELECT EXISTS(SELECT 1 FROM harness_recovery_claim_bindings WHERE operation_id=$1) "
            "OR EXISTS(SELECT 1 FROM harness_recovery_settlements WHERE operation_id=$1) "
            "OR EXISTS(SELECT 1 FROM harness_execution_audit WHERE operation_id=$1 AND actor=$2) "
            "OR EXISTS(SELECT 1 FROM harness_provider_call_intent WHERE operation_id=$1 AND attempt_id=$2)",
            operation_id,
            predecessor + "#1",
        )
    )


async def unbound_source(connection, operation, lease, predecessor):
    from src.internal.domain_operation_store import harness

    try:
        await _unbound_source(connection, operation, lease, predecessor)
    except harness("identity").OperationRefused:
        require(False)


async def _unbound_source(connection, operation, lease, predecessor):
    """Keep verified old settlements while refusing any current observer claim.

    This path does not recover a native lease. It replaces only a delivery which
    never obtained a credential. The producer already holds the operation and
    lease locks; retained settlements must still match their immutable retry
    receipts, and the original current provider call must remain untouched.
    """
    from src.internal.domain_operation_store import harness

    now = datetime.now(UTC)
    require(
        lease["closed_at"] is None
        and lease["holder"] is not None
        and lease["expires_at"] is not None
        and lease["runtime_deadline"] is not None
        and lease["expires_at"] <= now
        and lease["runtime_deadline"] <= now
        and predecessor + "#1" not in {lease["holder"], lease["attempt_id"]}
    )
    retry = harness("provider_retry")
    rows = await connection.fetch("SELECT * FROM harness_provider_call_intent WHERE operation_id=$1", operation["operation_id"])
    calls = await retry.active_call_rows(connection, operation["operation_id"], rows)
    require(len(calls) == 1)
    call = calls[0]
    require(
        all(call[key] == operation[key] for key in ("operation_id", "org_id", "workspace_id", "job_id"))
        and call["fence_token"] == lease["fence_token"]
        and call["attempt_id"] == lease["holder"] == lease["attempt_id"]
        and call["stage"] == "intended"
        and call["outcome"] is None
        and call["provider_ref"] is None
    )
    receipts = await retry.receipts_for(connection, operation["operation_id"])
    expected_claims, expected_settlements = [], []
    if receipts:
        await harness("settled_bootstrap_repeat").predecessor(connection, operation, receipts)
        for receipt in receipts:
            require(
                receipt["restored_version"] <= operation["version"]
                and receipt["source_fence"] < lease["fence_token"]
                and receipt["original_approval_id"] == operation["approval_id"]
                and all(receipt[key] == operation[key] for key in ("org_id", "workspace_id", "plan_digest", "requester", "approved_by"))
            )
            closure = harness("settled_bootstrap").validate(json.loads(receipt["proof"])["settled_bootstrap"])
            expected_claims.extend(closure["claims"])
            for interval in closure.get("unstarted_retries", []):
                expected_claims.extend(interval["claims"])
            expected_settlements.append(closure["settlement"])
        require(receipts[-1]["restored_version"] == operation["version"] and receipts[-1]["replacement_key"] == call["idempotency_key"])
        intervals = await harness("settled_bootstrap_repeat").read_unstarted_retries(connection, operation, lease, call, receipts[-1])
        for interval in intervals:
            expected_claims.extend(interval["claims"])
    claims = await connection.fetch(
        "SELECT * FROM harness_recovery_claim_bindings WHERE operation_id=$1 ORDER BY fence_token", operation["operation_id"]
    )
    settlements = await connection.fetch(
        "SELECT * FROM harness_recovery_settlements WHERE operation_id=$1 ORDER BY claim_fence_token", operation["operation_id"]
    )
    snapshot = harness("settled_bootstrap").snapshot
    require(
        snapshot([dict(row) for row in claims]) == sorted(expected_claims, key=lambda row: row["fence_token"])
        and snapshot([dict(row) for row in settlements]) == sorted(expected_settlements, key=lambda row: row["claim_fence_token"])
        and not await connection.fetchval(
            "SELECT EXISTS(SELECT 1 FROM harness_execution_audit WHERE operation_id=$1 AND actor=$2) "
            "OR EXISTS(SELECT 1 FROM harness_provider_call_intent WHERE operation_id=$1 AND attempt_id=$2)",
            operation["operation_id"],
            predecessor + "#1",
        )
    )


def pending_execution(store, raw, mapping, identity, predecessor):
    """Exact never-bound state, as created by BootstrapStore.provision_pending."""
    envelope = mapping["envelope"]
    expected = {
        **_key("TENANT#" + identity["adp_org_id"], "EXEC#" + predecessor),
        "invocation_id": {"S": predecessor},
        "tenant_id": {"S": identity["adp_org_id"]},
        "current_attempt": {"N": "1"},
        "status": {"S": "pending"},
        "current_credential_epoch": {"N": "1"},
        "min_acceptable_credential_epoch": {"N": "1"},
        "repo": {"S": envelope["source_ref"]["repo"]},
        "arrived_at": {"S": envelope["arrived_at"]},
        "persona": {"S": envelope["persona"]},
        "envelope_digest": {"S": envelope_digest(envelope)},
        "domain_operation": {"S": canonical(identity)},
    }
    require(raw == expected)
    require(store._read("TENANT#" + identity["adp_org_id"], "REG#" + predecessor + "#1") is None)
    return expected


def _receipt(store, tenant, predecessor):
    raw = store._read("TENANT#" + tenant, "DOMAIN_OBSERVATION_CONTINUATION#" + predecessor)
    return json.loads(raw["receipt"]["S"]) if raw else None


def _replay(store, receipt, request_digest, identity, operation, fence):
    require(
        receipt["request_digest"] == request_digest
        and receipt["identity"] == identity
        and receipt["source_version"] == operation["version"]
        and receipt["source_fence"] == fence
        and receipt["plan_digest"] == operation["plan_digest"]
        and receipt["approval_id"] == operation["approval_id"]
        and receipt["requester"] == operation["requester"]
        and receipt["approved_by"] == operation["approved_by"]
        and receipt["max_runtime_seconds"] == min(operation["max_runtime_seconds"], 3600)
        and datetime.fromisoformat(receipt["not_after"])
        == datetime.fromisoformat(receipt["issued_at"]) + timedelta(seconds=receipt["max_runtime_seconds"])
        and datetime.fromisoformat(receipt["not_after"]) > datetime.now(UTC)
    )
    tenant, predecessor = identity["adp_org_id"], receipt["predecessor_invocation_id"]
    old = store._read("TENANT#" + tenant, "EXEC#" + predecessor) or {}
    grant = store._read("TENANT#" + tenant, "GRANT#" + predecessor + "#1") or {}
    if receipt.get("predecessor_kind") == "expired-unbound":
        require(
            old.get("status") == {"S": "pending"}
            and "workload_binding" not in old
            and envelope_digest(old) == receipt["predecessor_execution_sha256"]
        )
    else:
        require(
            old.get("status") == {"S": "completed"}
            and old.get("terminal_outcome") == {"S": "failed"}
            and old.get("domain_observation_continuation") == {"S": receipt["receipt_id"]}
            and old.get("workload_binding") == {"S": receipt["predecessor_workload_uid"]}
        )
    require(grant.get("revoked") == {"BOOL": True} and grant.get("revocation_epoch") == {"N": str(receipt["predecessor_revocation_epoch"] + 1)})
    successor = receipt["envelope"]["message_id"]
    live = store.live_grant(invocation_id=successor, tenant_id=tenant, attempt=1, now=datetime.now(UTC))
    require(live.expires_at.isoformat() == receipt["not_after"] and live.authority.reference_id == receipt["authority_reference_id"])
    return receipt


async def continue_observation(binding, body, store, connection, operation, lease, identity, *, authorize):
    from src.internal.domain_current_identity import revalidate_original_humans
    from src.internal.domain_operation_runtime import runtime_for

    request = body.observation_continuation
    require(
        binding.current_identity_enforced
        and body.mode == "recovery"
        and body.expected_version == operation["version"]
        and body.expected_fence == lease["fence_token"]
        and operation["state"] == "running"
        and not operation["cleanup_required"]
        and operation["cancel_requested_at"] is None
        and operation["budget_state"] == operation["reservation_state"] == "confirmed"
    )
    predecessor = request.predecessor_invocation_id
    unbound = request.kind == "expired-unbound"
    if unbound:
        await unbound_source(connection, operation, lease, predecessor)
    else:
        await require_unclaimed(connection, operation["operation_id"], predecessor)
    request_digest = envelope_digest(
        {"request": request.model_dump(exclude_none=True), "identity": identity, "version": body.expected_version, "fence": body.expected_fence}
    )
    existing = await run_in_threadpool(_receipt, store, binding.adp_org_id, predecessor)
    if existing is not None:
        return await run_in_threadpool(_replay, store, existing, request_digest, identity, operation, body.expected_fence)

    # Select only the original fixed observation slot. A successor is not itself
    # a slot, so it cannot acquire another successor through this path.
    mapping_digest = envelope_digest({**identity, "generation": body.expected_fence, "bootstrap_retry": 5})
    pk = "TENANT#" + binding.adp_org_id
    mapping_raw = await run_in_threadpool(store._read, pk, "DOMAIN_OPERATION#" + mapping_digest)
    require(mapping_raw is not None)
    mapping = json.loads(mapping_raw["mapping"]["S"])
    require(
        mapping["identity"] == identity
        and mapping["envelope"]["message_id"] == predecessor
        and mapping["approval_id"] == operation["approval_id"]
        and mapping["plan_digest"] == operation["plan_digest"]
    )
    original = await run_in_threadpool(store._read, pk, "EXEC#" + predecessor)
    require(original is not None)
    if unbound:
        await run_in_threadpool(pending_execution, store, original, mapping, identity, predecessor)
    else:
        require(
            original.get("status") == {"S": "active"}
            and original.get("current_attempt") == {"N": "1"}
            and original.get("current_credential_epoch") == {"N": str(request.expected_credential_epoch)}
            and original.get("workload_binding") == {"S": request.expected_workload_uid}
            and original.get("tenant_id") == {"S": binding.adp_org_id}
            and original.get("invocation_id") == {"S": predecessor}
            and original.get("envelope_digest") == {"S": envelope_digest(mapping["envelope"])}
            and original.get("domain_operation") == {"S": canonical(identity)}
            and not any(
                k in original
                for k in ("domain_observation_continuation", "abort_command_id", "parent_grant_id", "parent_principal", "terminal_outcome")
            )
        )
    # This is historical evidence, not a usable old credential. Expiry is normal;
    # revocation is a withdrawal and must continue to refuse fresh issuance.
    grant = await run_in_threadpool(store.authority.load_grant, principal=predecessor + "#1", tenant_id=binding.adp_org_id)
    require(
        grant is not None
        and not grant.revoked
        and grant.principal == predecessor + "#1"
        and grant.tenant_id == binding.adp_org_id
        and grant.authority.org_id == binding.adp_org_id
        and grant.authority.kind == AUTHORITY_PAID_DOMAIN_OPERATION
        and grant.authority.reference_id == "paid-domain:" + mapping_digest
        and grant.authority.human_id == operation["approved_by"]
        and grant.allowed_actions == frozenset({AgentAction.MONITOR})
        and grant.target_relationships == frozenset({TargetRelationship.SELF})
        and grant.repo_scope == frozenset({binding.repo})
        and not grant.delegable_actions
        and not grant.target_run_ids
        and not grant.flow_id
        and grant.max_dispatch_concurrency == grant.max_chain_depth == 0
        and grant.expires_at == datetime.fromisoformat(mapping["not_after"])
    )
    if unbound:
        require(grant.expires_at <= datetime.now(UTC))
    grant_raw = await run_in_threadpool(store._read, pk, "GRANT#" + predecessor + "#1")
    require(grant_raw == store._grant_item(grant))
    original_authority = await run_in_threadpool(store._read, pk, "AUTHORITY#" + grant.authority.reference_id)
    require(
        original_authority
        == {
            **_key(pk, "AUTHORITY#" + grant.authority.reference_id),
            "authority_kind": {"S": AUTHORITY_PAID_DOMAIN_OPERATION},
            "human_id": {"S": operation["approved_by"]},
            "actor_kind": {"S": "human"},
            "status": {"S": "active"},
            "expires_at": {"S": _iso(grant.expires_at)},
        }
    )
    if unbound:
        lookup = await run_in_threadpool(store._read, "INVOCATION#" + predecessor, "DISPATCH")
        require(
            lookup
            == {
                **_key("INVOCATION#" + predecessor, "DISPATCH"),
                "tenant_id": {"S": binding.adp_org_id},
                "envelope_digest": original["envelope_digest"],
                "grant_digest": {"S": envelope_digest(grant_raw)},
                "arrived_at": original["arrived_at"],
                "execution_metadata_digest": {"S": envelope_digest({"domain_operation": original["domain_operation"]})},
            }
        )
        proof_fields = {
            "predecessor_kind": "expired-unbound",
            "predecessor_execution_sha256": envelope_digest(original),
            "credential_issued": False,
        }
        history_checks = (
            {"ConditionCheck": _check(store, lookup, tuple(k for k in lookup if k not in {"pk", "sk"}))},
            {
                "ConditionCheck": {
                    "TableName": store.table,
                    "Key": _key(pk, "REG#" + predecessor + "#1"),
                    "ConditionExpression": "attribute_not_exists(pk)",
                }
            },
        )
        await unbound_source(connection, operation, lease, predecessor)
    else:
        pod_binding = await run_in_threadpool(store._read, "POD#" + request.expected_workload_uid, "BINDING")
        require(
            pod_binding
            == {
                **_key("POD#" + request.expected_workload_uid, "BINDING"),
                "invocation_id": {"S": predecessor},
                "tenant_id": {"S": binding.adp_org_id},
                "attempt": {"N": "1"},
            }
        )
        assignment = await run_in_threadpool(store._read, "PODTASK#" + request.expected_workload_uid, "DELIVERY")
        require(
            assignment is not None
            and assignment.get("state", {}).get("S") in {"assigned", "heartbeating"}
            and assignment.get("invocation_id") == {"S": predecessor}
            and assignment.get("envelope_digest") == original["envelope_digest"]
            and assignment.get("queue_url") == {"S": binding.queue_url}
            and json.loads(assignment["body"]["S"]) == mapping["envelope"]
        )
        selector = {k: identity[k] for k in ("operation_id", "org_id", "workspace_id", "job_id", "attempt_id")}
        reader = _BoundObservationExitReader(binding=binding, selector=selector)
        proof = await run_in_threadpool(
            reader.observe,
            audit_id=request.audit_id,
            audit_at=request.audit_at,
            name=original["pod_name"]["S"],
            uid=request.expected_workload_uid,
            arrived_at=original["arrived_at"]["S"],
        )
        require(proof.exit_code != 0)
        require(await run_in_threadpool(runtime_for(binding).workloads.is_absent, name=original["pod_name"]["S"]))
        proof_fields = {
            "predecessor_workload_uid": request.expected_workload_uid,
            "predecessor_assignment_version": assignment["version"]["S"],
            "exit": asdict(proof),
        }
        history_checks = (
            {"ConditionCheck": _check(store, pod_binding, ("invocation_id", "tenant_id", "attempt"))},
            {"ConditionCheck": _check(store, assignment, ("version", "state", "invocation_id", "envelope_digest", "queue_url"))},
        )
        await require_unclaimed(connection, operation["operation_id"], predecessor)
    await revalidate_original_humans(operation, adp_org_id=binding.adp_org_id)
    authorize()
    runtime_seconds = min(operation["max_runtime_seconds"], 3600)
    require(runtime_seconds > 0)
    issued_at = datetime.now(UTC).replace(microsecond=0)
    expires_at = issued_at + timedelta(seconds=runtime_seconds)
    successor = "domain-" + hashlib.sha256((KIND + ":" + predecessor).encode()).hexdigest()[:32]
    envelope = {**mapping["envelope"], "message_id": successor, "arrived_at": _iso(issued_at)}
    receipt_id = envelope_digest({"kind": KIND, "predecessor": predecessor, "request_digest": request_digest})
    reference = "paid-domain-observation:" + receipt_id
    receipt = {
        "kind": KIND,
        "receipt_id": receipt_id,
        "request_digest": request_digest,
        "identity": identity,
        "source_version": body.expected_version,
        "source_fence": body.expected_fence,
        "plan_digest": operation["plan_digest"],
        "approval_id": operation["approval_id"],
        "requester": operation["requester"],
        "approved_by": operation["approved_by"],
        "predecessor_invocation_id": predecessor,
        "predecessor_envelope_digest": original["envelope_digest"]["S"],
        "predecessor_revocation_epoch": grant.revocation_epoch,
        "predecessor_not_after": grant.expires_at.isoformat(),
        "issued_at": issued_at.isoformat(),
        "max_runtime_seconds": runtime_seconds,
        "authority_reference_id": reference,
        "not_after": expires_at.isoformat(),
        "envelope": envelope,
        **proof_fields,
    }
    old_update = _check(store, original, tuple(k for k in original if k not in {"pk", "sk"}))
    old_update["ConditionExpression"] += (
        " AND attribute_not_exists(domain_observation_continuation)"
        " AND attribute_not_exists(terminal_outcome) AND attribute_not_exists(abort_command_id)"
    )
    if unbound:
        old_update["ConditionExpression"] += (
            " AND attribute_not_exists(workload_binding) AND attribute_not_exists(pod_name) AND attribute_not_exists(epoch_overlap_expires_at)"
        )
        old_transaction = {"ConditionCheck": old_update}
    else:
        old_update["UpdateExpression"] = "SET #closed = :closed, terminal_outcome = :failed, domain_observation_continuation = :receipt"
        old_update["ExpressionAttributeNames"]["#closed"] = "status"
        old_update["ExpressionAttributeValues"].update({":closed": {"S": "completed"}, ":failed": {"S": "failed"}, ":receipt": {"S": receipt_id}})
        old_transaction = {"Update": old_update}
    grant_update = _check(store, grant_raw, tuple(k for k in grant_raw if k not in {"pk", "sk"}))
    grant_update["UpdateExpression"] = "SET revoked = :revoked, revocation_epoch = :epoch"
    grant_update["ExpressionAttributeValues"].update(
        {
            ":revoked": {"BOOL": True},
            ":epoch": {"N": str(grant.revocation_epoch + 1)},
        }
    )
    items = (
        old_transaction,
        {"Update": grant_update},
        {"ConditionCheck": _check(store, mapping_raw, ("mapping",))},
        {"ConditionCheck": _check(store, original_authority, ("authority_kind", "human_id", "actor_kind", "status", "expires_at"))},
        *history_checks,
        store._put({**_key(pk, "DOMAIN_OBSERVATION_CONTINUATION#" + predecessor), "receipt": {"S": canonical(receipt)}}),
    )
    successor_grant = DelegatedGrant(
        grant_id="paid-domain-" + successor,
        tenant_id=binding.adp_org_id,
        principal=successor + "#1",
        authority=AuthorityReference(AUTHORITY_PAID_DOMAIN_OPERATION, reference, operation["approved_by"], binding.adp_org_id),
        allowed_actions=frozenset({AgentAction.MONITOR}),
        target_relationships=frozenset({TargetRelationship.SELF}),
        repo_scope=frozenset({binding.repo}),
        expires_at=expires_at,
    )
    authority_item = {
        **_key(pk, "AUTHORITY#" + reference),
        "authority_kind": {"S": AUTHORITY_PAID_DOMAIN_OPERATION},
        "human_id": {"S": operation["approved_by"]},
        "actor_kind": {"S": "human"},
        "status": {"S": "active"},
        "expires_at": {"S": _iso(expires_at)},
    }
    await run_in_threadpool(
        store.provision_pending,
        envelope=envelope,
        grant=successor_grant,
        now=datetime.now(UTC),
        execution_metadata={"domain_operation": {"S": canonical(identity)}, "domain_observation_continuation": {"S": receipt_id}},
        additional_transaction=items,
        authority_item=authority_item,
    )
    saved = await run_in_threadpool(_receipt, store, binding.adp_org_id, predecessor)
    require(saved == receipt)
    return await run_in_threadpool(_replay, store, saved, request_digest, identity, operation, body.expected_fence)
