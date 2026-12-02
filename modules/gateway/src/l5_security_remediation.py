"""Read Task-owned completion evidence; caller-supplied success is never proof."""

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from src.agentauth.task_completion_service import required_acceptance
from src.agentauth.task_repository_publication import observe_task_change
from src.l5_continuum_task_source import ensure_continuum_branch_enrollment as ensure_continuum_branch_enrollment
from src.l5_continuum_task_source import run_target
from src.tasks.store import TaskStore, TaskStoreError


async def remediation_defaults(actor, run, *, db, policy_store=None, repository_reader=None, lock_sources=True):
    """Select one current Product repository's explicitly enrolled repair policy."""
    from src.agentauth.task_repository_policy import repositories
    from src.agentauth.task_repository_scope import selected
    from src.agentauth.task_service_policy import TaskServicePolicyError, TaskServicePolicyStore

    if actor.account_type != "human" or actor.user_id != run.admission["scope"].get("owner_id"):
        raise HTTPException(404, detail={"code": "not_found"})
    expected = await (repository_reader or source_repository)(db, actor, run, lock=lock_sources)
    target = await run_target(db, actor, run, lock=lock_sources)
    try:
        policy = await run_in_threadpool(
            (policy_store or TaskServicePolicyStore()).get,
            tenant_id=actor.org_id,
            canonical_principal_id="human:" + actor.user_id,
        )
        if (
            not policy
            or policy.get("status") != "active"
            or "agent-task-gpt-developer" not in policy.get("allowed_personas", [])
            or not {"submit", "read", "artifacts"}.issubset(policy.get("task_scopes", []))
        ):
            raise HTTPException(409, detail={"code": "remediation_task_not_enrolled"})
        candidates = []
        source = run.input["sources"][0]
        for alias, binding in repositories(policy).items():
            if any(binding.get(key) != value for key, value in expected.items()):
                continue
            if target is not None and (not binding.get("continuum_branch_source") or binding["base_branch"] != target["selector"]["record_revision"]):
                continue
            if target is None and binding.get("continuum_branch_source"):
                continue
            if binding.get("source_revision") and binding["source_revision"] != source["record_revision"]:
                continue
            if binding.get("path_prefixes") and any(not selected(entry["path"], binding["path_prefixes"]) for entry in run.manifest.get("files", [])):
                continue
            if binding.get("remediation_defaults"):
                candidates.append((alias, binding))
    except (TaskServicePolicyError, ValueError, TypeError):
        raise HTTPException(503, detail={"code": "remediation_policy_unavailable"}) from None
    if len(candidates) != 1:
        raise HTTPException(409, detail={"code": "remediation_defaults_ambiguous" if candidates else "remediation_defaults_not_enrolled"})
    alias, binding = candidates[0]
    return {
        "repository_alias": alias,
        "auto_merge_allowed": binding.get("remediation_auto_merge") is True,
        "repository": {key: binding[key] for key in ("provider", "repository_id", "repository")},
        "target_branch": binding["base_branch"],
        **binding["remediation_defaults"],
        "validation_checks": [{"name": check["name"]} for check in binding["validation_checks"]],
    }


async def remediation_replan_policy(actor, run, alias, paths, criteria, exclusions, delivery, *, db, policy_store=None, repository_reader=None):
    """Validate an explicit successor against current ordinary owner enrollment."""
    from src.agentauth.task_repository_policy import repositories, repository_digest
    from src.agentauth.task_repository_scope import selected
    from src.agentauth.task_service_policy import TaskServicePolicyError, TaskServicePolicyStore

    if actor.account_type != "human" or actor.user_id != run.admission["scope"].get("owner_id"):
        raise HTTPException(404, detail={"code": "not_found"})
    expected = await (repository_reader or source_repository)(db, actor, run)
    target = await run_target(db, actor, run)
    try:
        policy = await run_in_threadpool(
            (policy_store or TaskServicePolicyStore()).get, tenant_id=actor.org_id, canonical_principal_id="human:" + actor.user_id
        )
        if (
            not policy
            or policy.get("status") != "active"
            or "agent-task-gpt-developer" not in policy.get("allowed_personas", [])
            or not {"submit", "read", "artifacts"}.issubset(policy.get("task_scopes", []))
        ):
            raise HTTPException(409, detail={"code": "remediation_task_not_enrolled"})
        binding = repositories(policy).get(alias) or {}
        if binding.get("continuum_branch_source"):
            from src.agentauth.task_repository_policy import freeze_continuum_source

            binding = freeze_continuum_source({"alias": alias, "binding": binding}, {"target": target, "repository": expected})["binding"]
        prefixes = binding.get("path_prefixes", [])
        if (
            not prefixes
            or not paths
            or any(binding.get(key) != value for key, value in expected.items())
            or binding.get("source_revision") != run.input["sources"][0]["record_revision"]
            or any(not selected(path, prefixes) for path in paths)
            # A full snapshot must scan every possible changed path, including
            # new files under enrolled directories, not only named examples.
            or any(selected(prefix, exclusions) or selected(exclusion, prefixes) for prefix in prefixes for exclusion in exclusions)
        ):
            raise HTTPException(409, detail={"code": "remediation_replan_policy_mismatch"})
        requirements = required_acceptance(binding, criteria)
        if delivery == "auto_merge" and binding.get("remediation_auto_merge") is not True:
            raise HTTPException(409, detail={"code": "remediation_merge_not_enrolled"})
        frozen = {"alias": alias, "binding": binding}
        return {
            "repository_binding_sha256": repository_digest(frozen),
            "source_revision": binding["source_revision"],
            "path_prefixes": prefixes,
            "acceptance_checks": requirements,
        }
    except (TaskServicePolicyError, ValueError, TypeError, TaskStoreError):
        raise HTTPException(409, detail={"code": "remediation_replan_policy_unconfirmed"}) from None


async def source_repository(db, actor, run, *, github_client=None, lock=True):
    from src.l5_task_repository import source_repository as resolve

    return await resolve(
        db, actor, run, run.input["sources"][0], target=await run_target(db, actor, run, lock=lock), github_client=github_client, lock=lock
    )


async def _task_evidence(actor, run, task_id, request, *, db, lock_sources=True):
    from src.l5_task_evidence import task_evidence

    expected = await source_repository(db, actor, run, lock=lock_sources)
    return await task_evidence(
        actor,
        run,
        task_id,
        request,
        expected_repository=expected,
        source_ref=run.input["sources"][0],
        artifact_parts=request["inputs"]["continuum_remediation"].get("patch_parts", []),
        repository=TaskStore(),
    )


async def completed_publication_basis(actor, run, task_id, request, *, db, lock_sources=True):
    """Bind a completed Task's validation tree without reopening its authority.

    The confirmed native completion and publication already authenticate the
    local tree and original source. Only these two manifest fields are needed
    for the amendment provider's independent Git projection checks. This is
    historical evidence, never proof that the current PR still has that head.
    """
    observed, frozen, published, _ = await _task_evidence(actor, run, task_id, request, db=db, lock_sources=lock_sources)
    if observed.get("state") != "completed" or not observed.get("validated_commit") or not frozen or not published:
        raise HTTPException(409, detail={"code": "remediation_amendment_completed_publication_required"})
    plan = {
        "schema": "task-completed-publication-basis/v1",
        "source_task_id": task_id,
        "frozen": frozen,
        "manifest": {"source_revision": observed["source_revision"], "tree": published["tree"]},
        "observed": observed,
        "publication": published,
    }
    return plan, published, {"observed": observed, "frozen": frozen}


async def task_observation(actor, run, task_id, request, *, db, with_repository=False, lock_sources=True):
    observed, frozen, published, expected_repository = await _task_evidence(actor, run, task_id, request, db=db, lock_sources=lock_sources)
    if published is not None:
        from src.agentauth.github_operations import OperationRefusedError
        from src.agentauth.github_provider import ProviderUnavailableError

        async def reauthorize():
            if await source_repository(db, actor, run, lock=lock_sources) != expected_repository:
                raise HTTPException(403, detail={"code": "remediation_repository_changed"})

        try:
            # Completion evidence stays immutable. Recheck the actual PR with
            # the current owner's Product rights, even after the Task expires.
            fresh = await observe_task_change(
                db=db,
                tenant=actor.org_id,
                task_id=task_id,
                frozen=frozen,
                receipt=published,
                reauthorize=reauthorize,
            )
        except ProviderUnavailableError:
            raise HTTPException(503, detail={"code": "remediation_publication_unavailable"}) from None
        except OperationRefusedError:
            raise HTTPException(409, detail={"code": "remediation_publication_changed"}) from None
        if fresh != published:
            raise HTTPException(409, detail={"code": "remediation_publication_changed"})
    return (observed, frozen) if with_repository else observed


async def publication_ci(actor, run, receipt, *, db, lock_sources=True):
    """Observe CI under current Product ownership without starting any operation."""
    from src.agentauth.task_repository_ci import observe
    from src.l5_security_publication import observation

    observed, frozen = await observation(
        actor, run, receipt["task_id"], receipt["task_request"], db=db, with_repository=True, lock_sources=lock_sources
    )
    if observed.get("publication") != receipt["publication"]:
        raise HTTPException(409, detail={"code": "remediation_publication_changed"})
    expected = await source_repository(db, actor, run, lock=lock_sources)

    async def authorize():
        if await source_repository(db, actor, run, lock=lock_sources) != expected:
            raise HTTPException(403, detail={"code": "remediation_repository_changed"})

    return await observe(
        db=db, tenant=actor.org_id, task_id=receipt["task_id"], frozen=frozen, publication=receipt["publication"], authorize=authorize, actor=actor
    )


async def recovery_eligibility(actor, run, task_id, request, *, db, lock_sources=True):
    """Preserve Product/source ownership before reading generic recovery proof."""
    from src.agentauth.task_recovery_eligibility import inspect_recovery

    await task_observation(actor, run, task_id, request, db=db, lock_sources=lock_sources)

    async def visibility(basis):
        return await stopped_publication_visibility(actor, run, task_id, request, basis, db=db, lock_sources=lock_sources)

    repository = TaskStore()
    result = await inspect_recovery(
        repository,
        task_id=task_id,
        tenant=actor.org_id,
        principal="human:" + actor.user_id,
        publication_visibility=visibility,
    )
    if result.get("allowed") is True:
        import os

        from src.agentauth.task_retained_checkpoint import retained_checkpoint
        from src.tasks.routes import get_store

        try:
            checkpoint = await run_in_threadpool(
                retained_checkpoint,
                repository,
                get_store(),
                task_id=task_id,
                tenant=actor.org_id,
                principal="human:" + actor.user_id,
                validation_table=os.environ.get("ADP_VALIDATION_TABLE", ""),
                proof=result["proof"],
            )
            if checkpoint is not None:
                result["retained_checkpoint"] = checkpoint
        except (ValueError, KeyError, TypeError, TaskStoreError):
            return {"allowed": False, "blocker": {"code": "task_checkpoint_unconfirmed", "message": "Retained repair checkpoint is not confirmed."}}
    return result


async def stopped_publication_visibility(actor, run, task_id, request, basis, *, db, lock_sources=True):
    """Fresh current-owner/Product/policy checks for each provider GET and retry.

    This grants no old Task authority. Only the native successor admission path
    may create a new Task after consuming the separate audit.
    """
    from src.admin.membership_revocation import require_not_revoked_context
    from src.agentauth.task_publication_visibility import observe_stopped_publication
    from src.agentauth.task_repository_policy import require_current_repository
    from src.agentauth.task_service_policy import TaskServicePolicyStore

    frozen = basis["publication"]["binding"]["repository_binding"]
    if (
        basis["identity"]["task_id"] != task_id
        or basis["identity"]["tenant"] != actor.org_id
        or basis["identity"]["canonical_principal"] != "human:" + actor.user_id
    ):
        raise HTTPException(404, detail={"code": "not_found"})

    async def reauthorize():
        await require_not_revoked_context(actor, db)
        await task_observation(actor, run, task_id, request, db=db, lock_sources=lock_sources)
        policy = await run_in_threadpool(TaskServicePolicyStore().get, tenant_id=actor.org_id, canonical_principal_id="human:" + actor.user_id)
        if (
            not policy
            or policy.get("status") != "active"
            or request["persona"] not in policy.get("allowed_personas", [])
            or not {"submit", "read", "artifacts"}.issubset(policy.get("task_scopes", []))
        ):
            raise HTTPException(409, detail={"code": "remediation_task_not_enrolled"})
        require_current_repository(frozen, policy)

    return await observe_stopped_publication(db=db, tenant=actor.org_id, task_id=task_id, frozen=frozen, reauthorize=reauthorize)
