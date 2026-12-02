"""Match a pending native dispatch to the owner's exact completion evidence.

No deployment or retry is started. The existing external-completion control
verifies provider outcomes before the existing lease settlement runs atomically
with owner acceptance. A missing worker report remains missing.
"""

from copy import deepcopy

from sqlalchemy import select

from .deployment_manifest import EntryStatus, ManifestError, PhysicalTarget, TargetEvidence, load_packaged_manifest
from .environment_leases import foundation_release_scope
from .models import OrchestrationEnvironmentLease


async def pending_native_release(session, *, flow, node, execution, report, contract, request, actions, lock=False):
    from .external_completion import require

    pending = [a for a in actions if a.status not in {"succeeded", "failed"}]
    if not pending:
        return None
    require(len(pending) == 1 and not any(a.kind == "review_cycle_dispatch" for a in actions), "external_effects_unresolved")
    action = pending[0]
    require(
        action.kind == "operations_native_release_dispatch" and action.status in {"prepared", "unknown"} and action.receipt_ref is None,
        "external_effects_unresolved",
    )
    saved = deepcopy(action.detail or {})
    release = saved.get("shared_release") or {}
    accepted = contract.node.operational_release_binding
    recorded = ((report.dispatch_metadata or {}).get("orchestration") or {}).get("release_binding") or {}
    try:
        entry = load_packaged_manifest().entry(release.get("manifest_entry_id"))
    except ManifestError:
        require(False, "native_release_changed")
    require(
        entry is not None and entry.status is EntryStatus.ENABLED and not entry.docs_only and entry.workflow is not None and entry.mutation_role_arn,
        "native_release_changed",
    )
    require(
        accepted.target == entry.entry_id == recorded.get("target")
        and accepted.repository == report.repo == saved.get("repo")
        and saved.get("provider_repository_id") == report.provider_repository_id
        and saved.get("correlation") == report.run_id
        and saved.get("dispatch_started") is True
        and not saved.get("retry_started_at")
        and not saved.get("controller_dispatch")
        and saved.get("source_revision") == request.source_revision
        and saved.get("dispatch_revision") == request.workflow_revision
        and saved.get("workflow") in accepted.workflows
        and entry.workflow.path == recorded.get("workflow") == ".github/workflows/" + saved["workflow"]
        and entry.workflow.definition_revision == recorded.get("manifest_definition_revision")
        and entry.artifact_revision == recorded.get("manifest_artifact_revision")
        and entry.connection_id == recorded.get("connection_id")
        and entry.connection_id in contract.environment_connection_ids
        and entry.mutation_role_arn == recorded.get("mutation_role_arn") == release.get("mutation_role_arn")
        and saved.get("release_job") == {"run_id": str(request.workflow_run_id), "run_attempt": str(request.workflow_run_attempt)}
        and release.get("source_revision") == request.source_revision
        and type(release.get("generation")) is int
        and release["generation"] == execution.claim_generation,
        "native_release_changed",
    )
    raw = release.get("target") or {}
    try:
        physical = PhysicalTarget(**{**raw, "evidence": TargetEvidence(**raw["evidence"])})
        shared, owner = foundation_release_scope(
            node=node,
            flow=flow,
            entry=entry,
            component=accepted.component,
            target=physical,
            environment=release["environment"],
            source_revision=request.source_revision,
        )
    except (KeyError, TypeError, ValueError):
        require(False, "native_release_changed")
    require(
        (physical.resource_kind, physical.resource_id) == (entry.resource_kind, entry.resource_id)
        and physical.evidence.source == f"registered-aws-role:{entry.connection_id}"
        and release.get("target_key") == shared.canonical_key
        and release.get("owner") == owner,
        "native_release_changed",
    )
    query = select(OrchestrationEnvironmentLease).where(OrchestrationEnvironmentLease.canonical_target_key == shared.canonical_key)
    lease = await session.scalar((query.with_for_update() if lock else query).execution_options(populate_existing=True))
    require(
        lease is not None
        and lease.state == "held"
        and lease.owner_org_id == node.org_id
        and lease.owner_action_id == owner
        and lease.owner_generation == execution.claim_generation
        and lease.manifest_entry_id == entry.entry_id
        and lease.release_ref == request.source_revision
        and lease.publication_pending_digest is None,
        "native_release_lease_changed",
    )
    return {"action_id": action.id, "operation_key": action.operation_key, "detail": saved, "lease_revision": lease.revision}
