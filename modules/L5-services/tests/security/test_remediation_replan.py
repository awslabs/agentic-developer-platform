"""Scope amendments preserve the original root and require full union coverage."""
# ruff: noqa: F811 - shared pytest fixture parameters intentionally shadow imports

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import select

from l5_services import continuum_attempts as attempts
from l5_services import security_remediation as remediation
from l5_services.api.results import create_results_router
from l5_services.models.security_remediation_attempt import SecurityRemediationAttempt
from test_remediation import store  # noqa: F401
from test_remediation_retry import BODY, KEY, child_ready, failed

PLAN = {
    **BODY, "repository_alias": "expanded",
    "supplemental_paths": ["modules/receiver.py"],
    "additional_acceptance_criteria": ["Sender replay regression passes"],
    "additional_review_constraints": ["Keep authority fresh"], "rescan_exclusions": ["docs"],
}


@pytest.mark.parametrize("count", [512, 513])
def test_replan_exact_exclusion_bound(count):
    from l5_services.continuum_replan import validate
    plan = {**PLAN, "rescan_exclusions": [f"excluded-{index}" for index in range(count)]}
    if count == 512:
        validate(plan)
    else:
        with pytest.raises(HTTPException) as failure:
            validate(plan)
        assert failure.value.status_code == 422


async def setup(store):
    original, saved = await failed(store)
    store.security_remediation_replan_policy = AsyncMock(return_value={"repository_binding_sha256": "a" * 64})
    return original, saved


async def test_replan_preserves_evidence_constraints_and_prior_receipts(store):
    original, saved = await setup(store)
    result = await attempts.replan(store, "original", "patch", PLAN, KEY)
    assert result["attempt_kind"] == "replan" and result["fixed"] is False
    request = result["task_request"]
    amendment = request["inputs"]["continuum_remediation"]["scope_amendment"]
    assert amendment["rescan_coverage"]["required_paths"] == ["libs/python/main.py", "modules/receiver.py"]
    assert amendment["root_receipt_sha256"] == amendment["predecessor_receipt_sha256"] == attempts.digest(saved)
    assert request["acceptance_criteria"] == original["task_request"]["acceptance_criteria"] + PLAN["additional_acceptance_criteria"]
    assert result["review_constraints"] == saved["review_constraints"]
    _, before_patches, before_context = attempts.retry_material(saved)
    _, after_patches, after_context = attempts.retry_material(result)
    assert (before_patches, before_context) == (after_patches, after_context)
    assert await attempts.replan(store, "original", "patch", PLAN, KEY) == result
    store.security_remediation_replan_policy.assert_awaited_once()
    await child_ready(store, result)
    root = await store.session.get(remediation.SecurityRemediation, ("tenant", "original", "patch"))
    assert root.receipt == saved
    with pytest.raises(HTTPException):
        await attempts.replan(store, "original", "patch", {**PLAN, "reason": "changed"}, KEY)


async def test_retry_after_replan_keeps_the_expanded_scope_and_rescan_key(store):
    await setup(store)
    replanned = await child_ready(store, await attempts.replan(store, "original", "patch", PLAN, KEY))
    next_task = "tsk_" + str(uuid4())
    await remediation.inspect(store, "original", "patch", task_id=next_task, attempt_id=replanned["attempt_id"])
    retried = await attempts.retry(store, "original", "patch", {**BODY, "expected_predecessor_task_id": next_task}, KEY + "-retry")
    assert retried["scope_amendment_sha256"] == replanned["scope_amendment_sha256"]
    assert retried["task_request"]["inputs"] == {key: value for key, value in replanned["task_request"]["inputs"].items() if key != "task_board"}
    assert retried["task_request"]["acceptance_criteria"] == replanned["task_request"]["acceptance_criteria"]
    ready = await child_ready(store, retried)
    store.security_remediation_task.return_value = {
        "validated_commit": "b" * 40, "state": "completed", "publication": {"head_revision": "b" * 40}}
    await remediation.inspect(store, "original", "patch", task_id="tsk_" + str(uuid4()), attempt_id=ready["attempt_id"])
    planned = await remediation.rescan_plan(store, "original", "patch", attempt_id=ready["attempt_id"])
    assert planned["rescan_plan"]["max_scans"] == 1
    assert planned["rescan_plan"]["rescan_coverage"] == ready["task_request"]["inputs"]["continuum_remediation"]["scope_amendment"]["rescan_coverage"]
    from uuid import NAMESPACE_URL, uuid5
    assert planned["rescan_plan"]["idempotency_key"] == str(uuid5(NAMESPACE_URL, "continuum-rescan:tenant:original:patch"))


@pytest.mark.parametrize("failure", ["active", "validation_unknown", "publication", "scan", "policy"])
async def test_replan_cannot_bypass_stop_effect_or_enrollment_gates(store, failure):
    _, saved = await setup(store)
    if failure in {"active", "validation_unknown"}:
        store.security_remediation_recovery.return_value = attempts.blocked(failure, "Not stopped")
    elif failure == "policy":
        store.security_remediation_replan_policy.side_effect = HTTPException(409, detail={"code": "policy_changed"})
    else:
        row = await store.session.get(remediation.SecurityRemediation, ("tenant", "original", "patch"))
        row.receipt = {**row.receipt, "publication" if failure == "publication" else "rescan_plan": {}}
        await store.session.commit()
        saved = deepcopy(row.receipt)
    with pytest.raises(HTTPException):
        await attempts.replan(store, "original", "patch", PLAN, KEY)
    assert list(await store.session.scalars(select(SecurityRemediationAttempt))) == []
    assert (await store.session.get(remediation.SecurityRemediation, ("tenant", "original", "patch"))).receipt == saved


@pytest.mark.parametrize("overrides", [
    {"supplemental_paths": ["../foreign"]}, {"supplemental_paths": [".git/config"]},
    {"source_ref": {}}, {"review_constraints": []}, {"acceptance_criteria": []},
    {"delivery_mode": "auto_merge"}, {"auto_rescan": True}, {"supplemental_paths": []},
    {"rescan_exclusions": ["libs"]}, {"rescan_exclusions": ["modules/receiver.py"]},
])
async def test_replan_rejects_changed_original_intent_or_missing_coverage(store, overrides):
    await setup(store)
    with pytest.raises(HTTPException):
        await attempts.replan(store, "original", "patch", {**PLAN, **overrides}, KEY)
    store.security_remediation_replan_policy.assert_not_called()
    assert list(await store.session.scalars(select(SecurityRemediationAttempt))) == []


@pytest.mark.parametrize("missing", ["original", "added", "exclusions", "none"])
async def test_clean_rescan_requires_every_original_and_added_file(store, missing):
    await setup(store)
    ready = await child_ready(store, await attempts.replan(store, "original", "patch", PLAN, KEY))
    store.security_remediation_task.return_value = {"validated_commit": "b" * 40, "state": "completed"}
    await remediation.inspect(store, "original", "patch", task_id="tsk_" + str(uuid4()), attempt_id=ready["attempt_id"])
    candidate = store.runs["candidate"]
    candidate.admission["exclusions"] = PLAN["rescan_exclusions"] if missing != "exclusions" else []
    source = candidate.input["sources"][0]
    candidate.manifest["files"] = [{"path": path, "source_ref": source} for kind, path in
                                   [("original", "libs/python/main.py"), ("added", "modules/receiver.py")] if kind != missing]
    if missing == "none":
        result = await remediation.inspect(store, "original", "patch", candidate_result_id="candidate", attempt_id=ready["attempt_id"])
        assert result["fixed"] is True
    else:
        with pytest.raises(HTTPException) as error:
            await remediation.inspect(store, "original", "patch", candidate_result_id="candidate", attempt_id=ready["attempt_id"])
        assert error.value.detail["code"] == "remediation_rescan_scope_mismatch"


async def test_http_replan_requires_owner_and_idempotency_precondition(store):
    await setup(store)
    app = FastAPI()
    app.include_router(create_results_router(lambda: SimpleNamespace(result_store=AsyncMock(return_value=store))),
                       prefix="/v1/products/{product_id}/projects/{project_id}/services/{service_id}")
    path = "/v1/products/product/projects/project/services/security/results/original/continuum-patches/patch/replan"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(path, json=PLAN)).status_code == 428
        store.actor_id = "another-owner"
        assert (await client.post(path, json=PLAN, headers={"Idempotency-Key": KEY})).status_code == 404
        store.actor_id = "owner"
        response = await client.post(path, json=PLAN, headers={"Idempotency-Key": KEY})
        assert response.status_code == 200, response.text
        assert response.json()["attempt_kind"] == "replan"


async def test_second_replan_retains_prior_added_files_and_checks(store):
    await setup(store)
    first = await child_ready(store, await attempts.replan(store, "original", "patch", PLAN, KEY))
    task = "tsk_" + str(uuid4())
    await remediation.inspect(store, "original", "patch", task_id=task, attempt_id=first["attempt_id"])
    before = deepcopy((await store.session.get(SecurityRemediationAttempt, ("tenant", "original", "patch", first["attempt_id"]))).receipt)
    changed = {**PLAN, "expected_predecessor_task_id": task, "supplemental_paths": ["src/sender.py"],
               "additional_acceptance_criteria": ["Another sender check"], "additional_review_constraints": ["Keep TLS"]}
    second = await attempts.replan(store, "original", "patch", changed, KEY + "-second")
    amendment = second["task_request"]["inputs"]["continuum_remediation"]["scope_amendment"]
    assert amendment["rescan_coverage"]["required_paths"] == ["libs/python/main.py", "modules/receiver.py", "src/sender.py"]
    assert amendment["additional_review_constraints"] == ["Keep authority fresh", "Keep TLS"]
    assert second["task_request"]["acceptance_criteria"] == first["task_request"]["acceptance_criteria"] + ["Another sender check"]
    assert amendment["predecessor_receipt_sha256"] == attempts.digest(before)
    await child_ready(store, second)
    row = await store.session.get(SecurityRemediationAttempt, ("tenant", "original", "patch", first["attempt_id"]))
    assert row.receipt == before


async def test_original_criterion_positions_and_mapping_are_never_rewritten(store):
    from test_remediation import mapped_source

    mapped_source(store)
    original, _ = await failed(store, {"repository_alias": "product-repo", "acceptance_criteria": ["Same check", "Same check"]})
    store.security_remediation_replan_policy = AsyncMock(return_value={"repository_binding_sha256": "a" * 64})
    result = await attempts.replan(store, "original", "patch", PLAN, KEY)
    assert result["task_request"]["acceptance_criteria"] == ["Same check", "Same check", *PLAN["additional_acceptance_criteria"]]
    assert result["task_request"]["inputs"]["continuum_remediation"]["source_path_mapping"] == original["task_request"]["inputs"]["continuum_remediation"]["source_path_mapping"]


async def test_changed_amendment_digest_cannot_be_resealed_by_retry(store):
    await setup(store)
    first = await child_ready(store, await attempts.replan(store, "original", "patch", PLAN, KEY))
    task = "tsk_" + str(uuid4())
    await remediation.inspect(store, "original", "patch", task_id=task, attempt_id=first["attempt_id"])
    row = await store.session.get(SecurityRemediationAttempt, ("tenant", "original", "patch", first["attempt_id"]))
    altered = deepcopy(row.receipt)
    altered["task_request"]["inputs"]["continuum_remediation"]["scope_amendment"]["rescan_coverage"]["required_paths"] = []
    row.receipt = altered
    await store.session.commit()
    with pytest.raises(HTTPException) as error:
        await attempts.retry(store, "original", "patch", {**BODY, "expected_predecessor_task_id": task}, KEY + "-next")
    assert error.value.detail["code"] == "remediation_replan_scope_unconfirmed"
