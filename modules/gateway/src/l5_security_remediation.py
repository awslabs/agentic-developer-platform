"""Read Task-owned completion evidence; caller-supplied success is never proof."""

import asyncio
import re
from types import SimpleNamespace

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from src.agentauth.task_completion_service import KEY, completion_policy, require_completion_receipt, required_acceptance
from src.agentauth.task_repository_publication import observe_task_change
from src.l5_continuum_task_source import ensure_continuum_branch_enrollment as ensure_continuum_branch_enrollment
from src.l5_continuum_task_source import run_target
from src.tasks.records import payload_digest, task_artifact_partition, task_ops_partition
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
    """Resolve the Product connection UUID through current installation ownership.

    A Product may already select the candidate commit by verification time. Its
    current repository/connection must remain authorized; original commit lineage
    is proven separately from the Task's immutable staging/publication receipts.
    """
    from sqlalchemy import or_, select

    from src.admin.connections.github_client import GitHubAppClient, github_account_id
    from src.products.l5_branch_sources import repository_owned_by_mapping
    from src.products.models import ProductSourceBinding
    from src.products.routes import scoped_product
    from src.products.source_routes import connection_access

    source = run.input["sources"][0]
    target = await run_target(db, actor, run, lock=lock)
    denied = HTTPException(404, detail={"code": "not_found"})
    if source.get("tenant_id") != actor.org_id or source.get("project_id") != run.project_id or source.get("record_type") != "repository_commit":
        raise denied
    await scoped_product(db, actor, run.product_id, run.project_id)
    query = (
        select(ProductSourceBinding)
        .where(
            ProductSourceBinding.tenant_id == actor.org_id,
            ProductSourceBinding.project_id == run.project_id,
            or_(
                (ProductSourceBinding.provider == "github") & (ProductSourceBinding.installation_id == source["source_connection_id"]),
                (ProductSourceBinding.provider == "gitlab")
                & (ProductSourceBinding.managed_gitlab_product_id == run.product_id)
                & (ProductSourceBinding.managed_gitlab_product_id == source["source_connection_id"]),
            ),
            ProductSourceBinding.native_id == source["record_id"],
            ProductSourceBinding.kind == "repository",
            ProductSourceBinding.unlinked_at.is_(None),
            ProductSourceBinding.status != "revoked",
        )
        .execution_options(populate_existing=True)
    )
    # Only the explicitly read-only Product GET stores omit effect fences.
    # Fresh reads still validate current source and connection ownership.
    if lock:
        query = query.with_for_update()
    matches = (await db.scalars(query)).all()
    if len(matches) != 1:
        raise denied
    binding = matches[0]
    if binding.provider == "gitlab":
        from src.l5_gitlab_remediation_source import repository as gitlab_repository

        if target is not None:
            raise HTTPException(409, detail={"code": "continuum_target_mismatch"})
        return await gitlab_repository(db, actor, run, binding, lock=lock)
    if target is not None and (binding.id != target["source_binding_id"] or binding.generation != target["source_binding_generation"]):
        raise HTTPException(409, detail={"code": "continuum_target_mismatch"})
    mapping = await connection_access(db, actor, binding, lock=lock, refresh=True)
    if mapping is None or not github_account_id(mapping.installation_id) or not github_account_id(binding.native_id):
        raise denied
    owned_client = github_client is None
    if owned_client:
        from src.admin.connections.service import _get_github_app_credentials

        try:
            app_id, private_key = _get_github_app_credentials()
        except Exception:
            raise HTTPException(503, detail={"code": "remediation_repository_unavailable"}) from None
        if not app_id or not private_key:
            raise HTTPException(503, detail={"code": "remediation_repository_unavailable"})
        github_client = GitHubAppClient(app_id, private_key)
    try:
        async with asyncio.timeout(25):
            repository = await github_client.get_installation_repository(int(mapping.installation_id), int(binding.native_id))
        name = repository.get("full_name")
        if (
            not repository_owned_by_mapping(repository, binding, mapping)
            or not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", name)
        ):
            raise denied
        return {
            "provider": "github",
            "repository_id": binding.native_id,
            "repository": name,
            "connection_id": f"installation:{mapping.installation_id}",
            **({"base_branch": target["selector"]["record_revision"]} if target is not None else {}),
        }
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, detail={"code": "remediation_repository_unavailable"}) from None
    finally:
        if owned_client:
            await github_client.aclose()


async def _task_evidence(actor, run, task_id, request, *, db, lock_sources=True):
    """Read immutable native evidence; provider state must be verified separately."""
    if actor.account_type != "human" or actor.user_id != run.admission["scope"].get("owner_id"):
        raise HTTPException(404, detail={"code": "not_found"})
    expected_repository = await source_repository(db, actor, run, lock=lock_sources)

    def read():
        repository = TaskStore()
        task = repository.read_task(task_id)
        payload = (task or {}).get("input_payload") or {}
        grant = (
            repository._get_authority("TENANT#" + actor.org_id, f"TASK_RUN#{task['invocation_id']}#GEN#{int(task['generation']):010d}")
            if task
            else {}
        )
        binding = ((grant or {}).get("repository_binding") or {}).get("binding") or {}
        source = run.input["sources"][0]
        work_scope = task or {}
        if (
            task is None
            or task.get("scope") != {"tenant": actor.org_id, "canonical_principal": f"human:{actor.user_id}"}
            or task.get("persona") != request["persona"]
            or work_scope.get("product_id") != run.product_id
            or work_scope.get("project_id") != run.project_id
            or any(payload.get(field) != request[field] for field in ("inputs", "instructions", "acceptance_criteria"))
            or payload.get("artifact_ids", []) != request.get("artifact_ids", [])
            or any(binding.get(key) != value for key, value in expected_repository.items())
        ):
            raise HTTPException(404, detail={"code": "not_found"})
        expected_digest = request["inputs"].get("expected_repository_binding_sha256")
        if expected_digest is not None:
            from src.agentauth.task_repository_policy import repository_digest

            if expected_digest != repository_digest(grant.get("repository_binding")):
                raise HTTPException(409, detail={"code": "remediation_replan_policy_mismatch"})
        board = request["inputs"].get("task_board")
        ids = request.get("artifact_ids", [])
        expected = request["inputs"]["continuum_remediation"].get("patch_parts", [])
        if board:
            if not ids or ids[-1] != board["artifact_id"]:
                raise HTTPException(409, detail={"code": "remediation_artifact_unconfirmed"})
            expected = [*expected, {"content_sha256": board["content_sha256"]}]
        if len(ids) != len(expected):
            raise HTTPException(409, detail={"code": "remediation_artifact_unconfirmed"})
        for artifact_id, part in zip(ids, expected, strict=True):
            artifact = repository._get(task_artifact_partition(artifact_id), "META") or {}
            if (
                artifact.get("content_sha256") != part["content_sha256"]
                or (
                    artifact.get("size_bytes") != part["content_length"]
                    if "content_length" in part
                    else not isinstance(artifact.get("size_bytes"), int) or not 0 < artifact["size_bytes"] <= 32768
                )
                or artifact.get("content_type") != ("application/json" if board else "text/plain")
                or artifact.get("binding_state") != "bound"
                or artifact.get("task_id") != task_id
                or artifact.get("scope") != task["scope"]
            ):
                raise HTTPException(409, detail={"code": "remediation_artifact_unconfirmed"})
        result = {"task_id": task_id, "state": task.get("state"), "validated_commit": None}
        if task.get("state") == "failed":
            # The owned Task record is evidence; provider error text is not a
            # public diagnostic. Recognize only this exact bounded failure.
            error = task.get("error")
            exceeded = (
                isinstance(error, dict)
                and error.get("code") == "process_failed"
                and error.get("message") == "Codex Task model bridge failed: request_bound_exceeded."
                and error.get("child_exit_confirmed") is True
            )
            result["error"] = {
                "code": "request_bound_exceeded" if exceeded else "task_failed",
                "message": "The Task model request exceeded its supported size limit." if exceeded else "The repair Task stopped before completion.",
            }
        if task.get("state") != "completed":
            return result, None, None
        identity = SimpleNamespace(task_id=task_id, runtime_attempt_id=task.get("runtime_attempt_id"))
        try:
            if completion_policy(repository, task) != "validated-change":
                raise TaskStoreError("validated completion policy required")
            require_completion_receipt(repository, identity, task)
            expected_requirements = required_acceptance(binding, request["acceptance_criteria"])
        except TaskStoreError:
            raise HTTPException(409, detail={"code": "detached_validation_unconfirmed"}) from None
        row = repository._get(task_ops_partition(task_id), KEY)
        proof = (row or {}).get("result") or {}
        if (
            not row
            or row.get("receipt_id") != payload_digest(proof)
            or proof.get("status") != "verified"
            or not proof.get("requirements")
            or proof.get("requirements") != expected_requirements
            or proof.get("task_id") != task_id
            or row.get("runtime_attempt_id") != identity.runtime_attempt_id
            or not proof.get("provider_head")
        ):
            raise HTTPException(409, detail={"code": "detached_validation_unconfirmed"})
        # Provider commits have different metadata from the detached local
        # commit. The confirmed publication maps their validated trees; comparing
        # the commit hashes would reject legitimate publications.
        from src.agentauth.task_publication_service import KEY as PUBLICATION_KEY
        from src.agentauth.task_publication_target import publication_branch
        from src.agentauth.task_repository_publication import publication_url

        publication = repository._get(task_ops_partition(task_id), PUBLICATION_KEY) or {}
        identity_binding = {
            "task_id": task_id,
            "invocation_id": task["invocation_id"],
            "generation": task["generation"],
            "runtime_attempt_id": identity.runtime_attempt_id,
            "tenant": actor.org_id,
            "canonical_principal": f"human:{actor.user_id}",
        }
        source_binding = {"identity": identity_binding, "repository_binding": grant["repository_binding"]}
        staged = repository._get(task_ops_partition(task_id), "SOURCE#" + payload_digest(source_binding)) or {}
        published = publication.get("result") or {}
        scoped_mismatch = bool(binding.get("path_prefixes")) and (
            binding.get("source_revision") != source["record_revision"]
            or proof.get("source_revision") != source["record_revision"]
            or proof.get("source_path_prefixes") != binding["path_prefixes"]
            or proof.get("provider_tree") != published.get("provider_tree")
            or not re.fullmatch(r"[a-f0-9]{40}", str(proof.get("provider_tree", "")))
        )
        if (
            publication.get("operation_status") != "confirmed"
            or publication.get("request_digest") != proof.get("publication_receipt")
            or publication.get("request_digest") != payload_digest(publication.get("binding"))
            or (publication.get("binding") or {}).get("identity") != identity_binding
            or (publication.get("binding") or {}).get("repository_binding") != grant["repository_binding"]
            or staged.get("binding") != source_binding
            or staged.get("commit") != source["record_revision"]
            or published.get("source_revision") != source["record_revision"]
            or published.get("task_id") != task_id
            or any(published.get(key) != proof.get(key) for key in ("local_head", "provider_head", "tree", "url"))
            or not re.fullmatch(r"[a-f0-9]{40}", proof["provider_head"])
            or type(published.get("number")) is not int
            or published["number"] < 1
            or published.get("url") != publication_url(expected_repository, published["number"])
            or published.get("branch") != publication_branch(task_id, grant.get("publication_target"))
            or published.get("repair_target") != grant.get("publication_target")
            or (publication.get("binding") or {}).get("publication_target") != grant.get("publication_target")
            or published.get("state") != "open"
            or published.get("draft") is not False
            or scoped_mismatch
        ):
            raise HTTPException(409, detail={"code": "remediation_source_lineage_unconfirmed"})
        observed = {
            **result,
            "validated_commit": proof["provider_head"],
            "completion_receipt": row["receipt_id"],
            "publication_url": proof.get("url"),
            "source_revision": source["record_revision"],
            "validated_local_commit": proof["local_head"],
            "requirements": proof["requirements"],
            "publication": {
                "provider": expected_repository["provider"],
                "url": published["url"],
                "number": published["number"],
                "branch": published["branch"],
                "head_revision": proof["provider_head"],
                "validation_status": "passed",
                **({"repair_target": published["repair_target"]} if published.get("repair_target") else {}),
            },
        }
        return observed, grant["repository_binding"], published

    return (*await run_in_threadpool(read), expected_repository)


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
