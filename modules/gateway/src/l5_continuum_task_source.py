"""Derive repair source authority from a retained, owner-selected native scan."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool


def owner_context(tenant_id, owner_id):
    """Use only the caller's authenticated or persisted canonical human owner."""
    from src.shared.schemas.auth import TokenContext

    return TokenContext(
        user_id=owner_id, org_id=tenant_id, team_id="", department_id="", account_type="human", expires_at=datetime.now(UTC) + timedelta(seconds=30)
    )


async def run_target(db, actor, run, *, lock=False):
    ref = run.input.get("continuum_target")
    saved = (getattr(run, "admission", None) or {}).get("continuum_target")
    if ref is None and saved is None:
        return None
    from src.auth.l5_continuum_branch_scope import resolve, target_capability

    if (
        ref is None
        or saved is None
        or run.tenant_id != actor.org_id
        or run.service_id != "security"
        or run.input.get("capability") != "vulnerability_remediation"
        or run.admission.get("scope", {}).get("owner_id") != actor.user_id
    ):
        raise HTTPException(409, detail={"code": "continuum_target_mismatch"})
    target = await resolve(
        db,
        tenant_id=actor.org_id,
        product_id=run.product_id,
        project_id=run.project_id,
        owner_id=actor.user_id,
        ref=ref,
        lock=lock,
    )
    if (
        target_capability(target) != "vulnerability_remediation"
        or target != saved
        or run.input.get("sources") != [target.get("source_ref")]
        or target.get("configuration_id") != run.configuration_id
        or target.get("configuration_revision") != run.configuration_revision
        or target.get("binding_id") != run.binding_id
        or target.get("owner_id") != actor.user_id
    ):
        raise HTTPException(409, detail={"code": "continuum_target_mismatch"})
    return target


async def ensure_continuum_branch_enrollment(
    db,
    tenant_id,
    product_id,
    owner_id,
    selector,
    *,
    policy_store=None,
    repository_reader=None,
):
    """Refuse an unenrolled repair destination before a paid scan is admitted."""
    from src.agentauth.task_repository_policy import repositories, repository_digest
    from src.agentauth.task_service_policy import TaskServicePolicyStore
    from src.l5_security_remediation import source_repository

    actor = owner_context(tenant_id, owner_id)
    if selector.get("tenant_id") != tenant_id or selector.get("record_type") != "repository_branch":
        raise HTTPException(403, detail={"code": "continuum_branch_source_unavailable"})
    # This reads repository ownership only. No commit is captured or repinned.
    run = SimpleNamespace(
        product_id=product_id,
        project_id=selector["project_id"],
        input={"sources": [{**selector, "record_type": "repository_commit"}]},
    )
    expected = await (repository_reader or source_repository)(db, actor, run)
    policy = await run_in_threadpool(
        (policy_store or TaskServicePolicyStore()).get,
        tenant_id=tenant_id,
        canonical_principal_id="human:" + owner_id,
    )
    if (
        not policy
        or policy.get("status") != "active"
        or "agent-task-gpt-developer" not in policy.get("allowed_personas", [])
        or not {"submit", "read", "artifacts"}.issubset(policy.get("task_scopes", []))
    ):
        raise HTTPException(409, detail={"code": "remediation_task_not_enrolled"})
    candidates = [
        (alias, binding)
        for alias, binding in repositories(policy).items()
        if binding.get("continuum_branch_source") is True
        and binding.get("base_branch") == selector["record_revision"]
        and all(binding.get(key) == value for key, value in expected.items())
    ]
    if len(candidates) != 1:
        raise HTTPException(409, detail={"code": "remediation_branch_not_enrolled"})
    alias, binding = candidates[0]
    return {
        "repository_alias": alias,
        "repository": expected,
        "base_branch": binding["base_branch"],
        "path_prefixes": binding.get("path_prefixes", []),
        "auto_merge_allowed": binding.get("remediation_auto_merge") is True,
        "repository_policy_sha256": repository_digest({"alias": alias, "binding": binding}),
    }


async def require_target_repair_scope(db, run):
    """Final source fence before billing: current policy and every sealed path."""
    from src.agentauth.task_repository_policy import freeze_continuum_source, repositories, repository_digest
    from src.agentauth.task_repository_scope import selected
    from src.agentauth.task_service_policy import TaskServicePolicyStore

    owner = (run.admission or {}).get("scope", {}).get("owner_id")
    actor = owner_context(run.tenant_id, owner)
    target = await run_target(db, actor, run)
    if target is None:
        raise HTTPException(409, detail={"code": "continuum_target_mismatch"})
    enrollment = target.get("repair_enrollment", {})
    policy = await run_in_threadpool(
        TaskServicePolicyStore().get,
        tenant_id=run.tenant_id,
        canonical_principal_id="human:" + owner,
    )
    try:
        if (
            not policy
            or policy.get("status") != "active"
            or "agent-task-gpt-developer" not in policy.get("allowed_personas", [])
            or not {"submit", "read", "artifacts"}.issubset(policy.get("task_scopes", []))
        ):
            raise ValueError("repair policy unavailable")
        alias = enrollment["repository_alias"]
        frozen = {"alias": alias, "binding": repositories(policy)[alias]}
        if repository_digest(frozen) != enrollment["repository_policy_sha256"]:
            raise ValueError("repair policy changed")
        binding = freeze_continuum_source(frozen, {"target": target, "repository": enrollment["repository"]})["binding"]
        files = (run.manifest or {}).get("files")
        if not files or any(
            item.get("source_ref") != target["source_ref"] or binding.get("path_prefixes") and not selected(item["path"], binding["path_prefixes"])
            for item in files
        ):
            raise ValueError("scan source exceeds enrolled repair scope")
    except (ValueError, KeyError, TypeError):
        raise HTTPException(409, detail={"code": "remediation_branch_scope_changed"}) from None


async def task_source(*, caller, submit, idempotency_key, db):
    """Task input cannot invent a commit, target or repair under a branch grant."""
    from l5_services.continuum_attempts import resolve_row
    from l5_services.models.evidence import AssessmentResult
    from l5_services.models.run import Run

    from src.l5_security_remediation import source_repository

    if not caller.principal_id.startswith("human:") or submit.get("persona") != "agent-task-gpt-developer":
        raise HTTPException(403, detail={"code": "remediation_branch_source_required"})
    owner = caller.principal_id.removeprefix("human:")
    payload = submit.get("inputs", {}).get("continuum_remediation")
    if not isinstance(payload, dict) or not isinstance(payload.get("continuum_target"), dict):
        raise HTTPException(403, detail={"code": "remediation_branch_source_required"})
    result_id, artifact_id = payload.get("result_id"), payload.get("artifact_id")
    if not isinstance(result_id, str) or not isinstance(artifact_id, str):
        raise HTTPException(403, detail={"code": "remediation_branch_source_required"})
    result = await db.get(AssessmentResult, (caller.tenant_id, result_id), populate_existing=True)
    run = await db.get(Run, (caller.tenant_id, result.run_id), populate_existing=True) if result else None
    if (
        run is None
        or run.product_id != submit.get("product_id")
        or run.project_id != submit.get("project_id")
        or run.input.get("sources") != [payload.get("source_ref")]
        or run.input.get("continuum_target") != payload["continuum_target"]
    ):
        raise HTTPException(403, detail={"code": "remediation_branch_source_required"})
    root, _, children = await resolve_row(db, (caller.tenant_id, result_id, artifact_id), owner)
    prepared = (children[-1] if children else root).receipt
    if prepared.get("task_request") != submit or prepared.get("idempotency_key") != idempotency_key:
        raise HTTPException(409, detail={"code": "remediation_prepared_request_mismatch"})
    actor = owner_context(caller.tenant_id, owner)
    target = await run_target(db, actor, run)
    if target is None:
        raise HTTPException(403, detail={"code": "remediation_branch_source_required"})
    repository = await source_repository(db, actor, run)
    return {"target": target, "repository": repository}
