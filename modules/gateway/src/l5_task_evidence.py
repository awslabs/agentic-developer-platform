"""Read Task validation and publication receipts for an explicitly bound L5 source.

Producer evidence is not completion proof. The native Task journal, immutable
artifact digests, enrolled checks and exact publication lineage remain required.
"""

import re
from types import SimpleNamespace

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from src.agentauth.task_completion_service import KEY, completion_policy, require_completion_receipt, required_acceptance
from src.tasks.records import payload_digest, task_artifact_partition, task_ops_partition
from src.tasks.store import TaskStore, TaskStoreError


async def task_evidence(
    actor, run, task_id, request, *, expected_repository, source_ref, artifact_parts, repository=None, reconcile_completion=False
):
    """Read immutable native evidence; provider state must be verified separately."""
    if actor.account_type != "human" or actor.user_id != run.admission["scope"].get("owner_id"):
        raise HTTPException(404, detail={"code": "not_found"})

    repository = repository or TaskStore()

    def read():
        task = repository.read_task(task_id)
        payload = (task or {}).get("input_payload") or {}
        grant = (
            repository._get_authority("TENANT#" + actor.org_id, f"TASK_RUN#{task['invocation_id']}#GEN#{int(task['generation']):010d}")
            if task
            else {}
        )
        binding = ((grant or {}).get("repository_binding") or {}).get("binding") or {}
        source = source_ref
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
        expected = artifact_parts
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
        reconciled = None
        if task.get("state") == "failed" and reconcile_completion:
            import os

            from src.agentauth.task_completion_reconciliation import inspect
            from src.tasks.routes import get_store

            reconciled = inspect(repository, task, grant, artifacts=get_store(), validation_table=os.environ.get("ADP_VALIDATION_TABLE", ""))
        if task.get("state") != "completed" and reconciled is None:
            return result, None, None
        identity = SimpleNamespace(task_id=task_id, runtime_attempt_id=task.get("runtime_attempt_id"))
        try:
            if completion_policy(repository, task) != "validated-change":
                raise TaskStoreError("validated completion policy required")
            if reconciled is None:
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
        if reconciled is not None:
            observed["completion_reconciliation"] = reconciled
        return observed, grant["repository_binding"], published

    if not reconcile_completion:
        return (*await run_in_threadpool(read), expected_repository)
    import os
    from decimal import InvalidOperation

    from botocore.exceptions import BotoCoreError, ClientError
    from redis.exceptions import RedisError

    from src.agentauth.task_budget import TaskBudgetError
    from src.agentauth.task_completion_reconciliation import verify_accounting

    try:
        evidence = await run_in_threadpool(read)
        proof = evidence[0].get("completion_reconciliation")
        if proof:
            await verify_accounting(
                repository, task_id=task_id, snapshot=proof["native_snapshot"], validation_table=os.environ.get("ADP_VALIDATION_TABLE", "")
            )
        return (*evidence, expected_repository)
    except (TaskStoreError, TaskBudgetError, InvalidOperation, BotoCoreError, ClientError, RedisError, KeyError, TypeError, ValueError):
        raise HTTPException(409, detail={"code": "devops_completion_proof_unconfirmed"}) from None
