"""Owner-selected merge finalization for one retained Continuum repair."""

from copy import deepcopy
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from l5_services.continuum_attempts import resolve_row
from l5_services.security_remediation import inspect, public_receipt, selection
from starlette.concurrency import run_in_threadpool

from src.agentauth.task_repository_merge import advance
from src.agentauth.task_repository_policy import require_current_repository
from src.agentauth.task_service_policy import TaskServicePolicyError, TaskServicePolicyStore
from src.auth.l5_owner_delegation import _owner
from src.l5_continuation_context import fence
from src.l5_security_publication import observation as task_observation
from src.l5_security_remediation import source_repository


def refused(code):
    return HTTPException(409, detail={"code": code})


def require_ready(receipt):
    if receipt.get("delivery_mode") != "auto_merge":
        raise refused("remediation_merge_not_requested")
    if not receipt.get("task_id") or not receipt.get("publication"):
        raise refused("validated_remediation_commit_required")
    if receipt.get("auto_rescan") is True:
        if (
            receipt.get("fixed") is not True
            or receipt.get("state") != "verified_in_revision"
            or receipt.get("verified_revision") != receipt["publication"]["head_revision"]
        ):
            raise refused("remediation_verification_required")
    elif receipt.get("state") != "pr_ready_unverified":
        raise refused("validated_remediation_commit_required")


class Journal:
    def __init__(self, backend, run, result_id, artifact_id, *, attempt_id=None):
        self.backend, self.run = backend, run
        self.key = (run.tenant_id, result_id, artifact_id)
        self.attempt_id = attempt_id
        self.expected_plan = None

    async def row(self, *, read_only=False):
        await fence(self.backend.db, read_only=read_only)
        _, row, _ = await resolve_row(self.backend.db, self.key, self.backend.actor.user_id, attempt_id=self.attempt_id, write=True)
        return row

    async def prepare(self, receipt, plan):
        row = await self.row()
        from src.l5_security_publication_amendment import fence_merge

        fence_merge(row.receipt, plan)
        if any(row.receipt.get(key) != receipt.get(key) for key in ("task_id", "task_request", "auto_rescan", "delivery_mode")):
            raise refused("remediation_merge_changed")
        saved = row.receipt.get("merge_workflow")
        if saved and saved["plan"] != plan:
            raise refused("remediation_merge_changed")
        self.expected_plan = deepcopy(plan)
        if not saved:
            row.receipt = {
                **row.receipt,
                **{key: value for key, value in receipt.items() if key not in {"publication_amendment_evidence", "merge_history"}},
                "merge_workflow": {"plan": plan},
                "merge": {"state": "pending", "head_revision": plan["publication"]["head_revision"], "reason_codes": []},
            }
        await self.backend.db.commit()
        return deepcopy(row.receipt)

    async def claim(self, status, evidence):
        row = await self.row()
        receipt = deepcopy(row.receipt)
        from src.l5_security_publication_amendment import fence_merge

        if self.expected_plan is None or (receipt.get("merge_workflow") or {}).get("plan") != self.expected_plan:
            raise refused("remediation_merge_changed")
        fence_merge(receipt, self.expected_plan)
        if receipt["merge_workflow"].get("attempted"):
            await self.backend.db.commit()
            return False
        receipt["merge_workflow"].update(attempted=True, evidence=evidence)
        receipt["merge"] = {key: value for key, value in status.items() if key != "ci"}
        if status.get("ci") is not None:
            receipt["ci"] = status["ci"]
        row.receipt, row.updated_at = receipt, datetime.now(UTC)
        await self.backend.db.commit()
        return True

    async def record(self, status, *, after_attempt=False):
        row = await self.row(read_only=True)
        receipt = deepcopy(row.receipt)
        # An amendment can archive H while this observer is still reading H.
        # Neither an absent workflow nor a new D workflow belongs to this call.
        current = receipt.get("merge_workflow") or {}
        if (
            self.expected_plan is None
            or current.get("plan") != self.expected_plan
            or (status is not None and status.get("head_revision") != self.expected_plan["publication"]["head_revision"])
        ):
            await self.backend.db.commit()
            return public_receipt(receipt)
        # A concurrent stale observer cannot downgrade a confirmed merge.
        if status is not None and receipt.get("merge", {}).get("state") != "merged":
            # A pre-effect observer must not overwrite a concurrently claimed
            # write with its older eligibility result or lose its merge method.
            if receipt["merge_workflow"].get("attempted") and not after_attempt:
                await self.backend.db.commit()
                return public_receipt(receipt)
            receipt["merge"] = {key: value for key, value in status.items() if key != "ci"}
            if status.get("ci") is not None:
                receipt["ci"] = status["ci"]
            receipt["merge_verified"] = status["state"] == "merged"
            if status["state"] == "merged":
                receipt["merge_workflow"]["attempted"] = True
            row.receipt, row.updated_at = receipt, datetime.now(UTC)
        await self.backend.db.commit()
        return public_receipt(row.receipt)


async def authorize(backend, run, frozen, *, policy_store=None, read_only=False):
    configuration, version = await _owner(backend, run.product_id, run.project_id, "security")
    if configuration.configuration_id != run.configuration_id:
        raise refused("remediation_merge_disabled")
    if not read_only and (
        version.settings.get("enabled") is not True
        or version.settings.get("continuum_delivery_mode") != "auto_merge"
        or "vulnerability_remediation" not in version.settings.get("capabilities", [])
    ):
        raise refused("remediation_merge_disabled")
    expected = await source_repository(backend.db, backend.actor, run)
    binding = frozen["binding"]
    if any(binding.get(key) != value for key, value in expected.items()):
        raise refused("remediation_merge_not_enrolled")
    if read_only:
        return
    if binding.get("remediation_auto_merge") is not True:
        raise refused("remediation_merge_not_enrolled")
    try:
        policy = await run_in_threadpool(
            (policy_store or TaskServicePolicyStore()).get, tenant_id=run.tenant_id, canonical_principal_id="human:" + backend.actor.user_id
        )
        if (
            not policy
            or policy.get("status") != "active"
            or "read" not in policy.get("task_scopes", [])
            or "agent-task-gpt-developer" not in policy.get("allowed_personas", [])
        ):
            raise ValueError("policy unavailable")
        require_current_repository(frozen, policy)
    except (ValueError, RuntimeError, TaskServicePolicyError) as error:
        raise refused("remediation_merge_authority_changed") from error


async def start(backend, product_id, project_id, result_id, artifact_id, *, attempt_id=None):
    selector = {"attempt_id": attempt_id} if attempt_id is not None else {}
    store = await backend.result_store(product_id, project_id, "security")
    _, run, _ = await selection(store, result_id, artifact_id)
    journal = Journal(backend, run, result_id, artifact_id, attempt_id=attempt_id)
    row = await journal.row(read_only=True)
    saved = deepcopy(row.receipt)
    if saved.get("merge", {}).get("state") == "merged":
        await backend.db.commit()
        return public_receipt(saved)
    workflow = saved.get("merge_workflow")
    if not workflow:
        receipt = await inspect(store, result_id, artifact_id, refresh=True, persist=False, **selector)
        require_ready(receipt)
        observed, frozen = await task_observation(
            backend.actor, run, receipt["task_id"], receipt["task_request"], db=backend.db, with_repository=True
        )
        if observed.get("publication") != receipt["publication"]:
            raise refused("remediation_publication_changed")
        await authorize(backend, run, frozen)
        from src.l5_security_publication_amendment import merge_publication

        publication, amendment = await merge_publication(backend, run, receipt)
        plan = {
            "task_id": receipt["task_id"],
            "repository": frozen,
            "publication": publication,
            **({"amendment": amendment} if amendment else {}),
            **({"publication_operation_id": observed["publication_operation_id"]} if observed.get("publication_operation_id") else {}),
            "operation_key": str(uuid5(NAMESPACE_URL, ":".join((run.tenant_id, result_id, artifact_id, "merge")))),
        }
        saved = await journal.prepare(receipt, plan)
        workflow = saved["merge_workflow"]
    journal.expected_plan = deepcopy(workflow["plan"])

    async def current_authority():
        # Verification locks the receipt before the Product source. Keep the
        # same order, including after prepare/claim/record commit their locks.
        current = await journal.row()
        from src.l5_security_publication_amendment import fence_merge, merge_publication

        fence_merge(current.receipt, workflow["plan"])
        if workflow["plan"].get("amendment"):
            publication, amendment = await merge_publication(backend, run, current.receipt)
            if publication != workflow["plan"]["publication"] or amendment != workflow["plan"]["amendment"]:
                raise refused("remediation_amendment_merge_changed")
        await authorize(backend, run, workflow["plan"]["repository"])

    async def read_authority():
        await journal.row(read_only=True)
        await authorize(backend, run, workflow["plan"]["repository"], read_only=True)

    async def claimed_fence():
        # claim commits the unknown effect before transport. Reacquire the
        # current continuation lease immediately before the provider send.
        await fence(backend.db)

    return await advance(
        db=backend.db,
        tenant=run.tenant_id,
        plan=workflow["plan"],
        attempted=workflow.get("attempted", False),
        prior=saved.get("merge"),
        authorize=current_authority,
        authorize_read=read_authority,
        claim=journal.claim,
        record=journal.record,
        effect_fence=claimed_fence,
        **({"actor": backend.actor} if workflow["plan"]["repository"]["binding"]["provider"] == "gitlab" else {}),
    )
