"""Read Task-owned completion evidence; caller-supplied success is never proof."""

from types import SimpleNamespace

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from src.agentauth.task_completion_service import KEY, completion_policy, require_completion_receipt, required_acceptance
from src.tasks.records import payload_digest, task_artifact_partition, task_ops_partition
from src.tasks.store import TaskStore, TaskStoreError


async def task_observation(actor, run, task_id, request):
    if actor.account_type != "human" or actor.user_id != run.admission["scope"].get("owner_id"):
        raise HTTPException(404, detail={"code": "not_found"})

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
            or binding.get("repository_id") != source["record_id"]
            or binding.get("connection_id") != source["source_connection_id"]
        ):
            raise HTTPException(404, detail={"code": "not_found"})
        for artifact_id, part in zip(request.get("artifact_ids", []), request["inputs"]["continuum_remediation"].get("patch_parts", []), strict=True):
            artifact = repository._get(task_artifact_partition(artifact_id), "META") or {}
            if (
                artifact.get("content_sha256") != part["content_sha256"]
                or artifact.get("size_bytes") != part["content_length"]
                or artifact.get("content_type") != "text/plain"
                or artifact.get("binding_state") != "bound"
                or artifact.get("task_id") != task_id
                or artifact.get("scope") != task["scope"]
            ):
                raise HTTPException(409, detail={"code": "remediation_artifact_unconfirmed"})
        result = {"task_id": task_id, "state": task.get("state"), "validated_commit": None}
        if task.get("state") != "completed":
            return result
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
            or proof.get("local_head") != proof.get("provider_head")
            or not proof.get("provider_head")
        ):
            raise HTTPException(409, detail={"code": "detached_validation_unconfirmed"})
        return {
            **result,
            "validated_commit": proof["provider_head"],
            "completion_receipt": row["receipt_id"],
            "publication_url": proof.get("url"),
            "requirements": proof["requirements"],
        }

    return await run_in_threadpool(read)
