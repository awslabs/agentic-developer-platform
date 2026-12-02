"""Shared native finding indexing and sealed-report repair across Product scopes."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator
from sqlalchemy import select

from l5_services.devops.results import normalize_investigation_result
from l5_services.models.evidence import AssessmentResult
from l5_services.models.finding import Finding
from l5_services.models.result import ResultDetail
from l5_services.models.run import Run
from l5_services.models.work import Work
from test_devops_results import native_scenario as native_scenario

NOW = datetime(2026, 11, 1, tzinfo=UTC)
SCHEMA = json.loads((Path(__file__).resolve().parents[4] / "docs/l5-services/contracts/v1/schemas.json").read_text())


def investigation(product="product-one", project="project-one", tenant="tenant-one"):
    scope = {"tenant_id": tenant, "product_id": product, "project_id": project, "owner_id": "owner-one",
             "relationship_revision": "1", "visibility": "product_team"}
    native = {"tenant_id": tenant, "project_id": project, "source_connection_id": "connection-one",
              "record_type": "native_job", "record_id": "execution-one", "record_revision": "task-one"}
    run = SimpleNamespace(tenant_id=tenant, product_id=product, project_id=project, run_id="run-" + product,
                          native_job_ref=native, admission={"scope": scope, "native_space_ref": {"record_id": "space-one"}})
    return run, {"kind": "devops_investigation", "native_job_ref": native,
                 "task": {"agentSpaceId": "space-one", "executionId": "execution-one", "taskId": "task-one", "status": "COMPLETED"},
                 "journal_records": [], "operational_recommendations": []}


def record(native_id="hypothesis-one", resolution="ruled_out", *, at=NOW, record_id="record-one"):
    return {"recordId": record_id, "agentSpaceId": "space-one", "executionId": "execution-one",
            "recordType": "finding", "createdAt": at,
            "content": json.dumps({"type": "finding", "id": native_id, "title": "Deployment failure",
                                   "description": "Checked startup health.", "finding_type": "hypothesis",
                                   "resolution": resolution, "resolution_reason": "Deployments completed with healthy tasks.",
                                   "supporting_observations": ["observation-one"], "related_resources": ["service-one"]})}


@pytest.mark.parametrize("resolution,validation", [("ruled_out", "contradicted"), ("confirmed", "supported"),
                                                   ("ruled_in_as_cause", "supported"), ("ruled_in", "unverified"),
                                                   ("investigating", "unverified"), (None, "candidate")])
def test_provider_conclusions_keep_meaning_and_evidence(resolution, validation):
    run, raw = investigation()
    raw["journal_records"] = [record(resolution=resolution)]
    original = deepcopy(raw)
    detail, rows = normalize_investigation_result(run, "result-one", 1, raw, NOW)
    assert raw == original
    assert detail.payload["finding_count"] == 1
    assert detail.payload["coverage"] == "unknown"
    row = rows[0]
    assert row.payload["kind"] == "operational_finding"
    assert row.payload["validation"] == validation
    assert row.payload["provider_severity"] == "unknown"
    assert row.payload["source_refs"] == []
    assert row.payload["evidence"] == [detail.payload["evidence_ref"]]
    assert row.payload["devops"]["supporting_observations"] == ["observation-one"]
    assert row.payload["devops"].get("resolution") == resolution
    Draft202012Validator({**SCHEMA, "$ref": "#/$defs/Finding"}).validate({"finding_id": row.finding_id, **row.payload})


def test_identical_provider_ids_stay_distinct_across_products_results_and_tenants():
    ids = set()
    for product, project, tenant in (("product-one", "project-one", "tenant-one"),
                                     ("product-two", "project-two", "tenant-one"),
                                     ("product-one", "project-one", "tenant-two")):
        run, raw = investigation(product, project, tenant)
        raw["journal_records"] = [record()]
        for result in ("result-one", "result-two"):
            detail, rows = normalize_investigation_result(run, result, 1, raw, NOW)
            assert detail.payload["scope"] == run.admission["scope"]
            assert rows[0].tenant_id == tenant
            ids.add(rows[0].finding_id)
            assert normalize_investigation_result(run, result, 1, raw, NOW)[1][0].finding_id == rows[0].finding_id
    assert len(ids) == 6


def test_latest_finding_wins_independent_of_page_order_and_messages_are_not_findings():
    run, raw = investigation()
    newer = record(at=NOW + timedelta(minutes=1), record_id="record-two")
    older = record(resolution="confirmed")
    message = {"recordType": "message", "content": json.dumps({"type": "finding", "title": "Ignore me"})}
    for records in ([older, newer, message], [newer, older, newer, message]):
        raw["journal_records"] = records
        detail, rows = normalize_investigation_result(run, "result-one", 1, raw, NOW)
        assert detail.payload["finding_count"] == 1
        assert rows[0].payload["validation"] == "contradicted"
        assert rows[0].payload["devops"]["record_id"] == "record-two"


@pytest.mark.parametrize("change", [{"executionId": "foreign"}, {"agentSpaceId": "foreign"},
                                     {"content": "not-json"}, {"content": "[]"},
                                     {"createdAt": "2026-11-01"}, {"recordId": ""}])
def test_invalid_findings_never_silently_become_zero(change):
    run, raw = investigation()
    raw["journal_records"] = [{**record(), **change}]
    with pytest.raises(ValueError):
        normalize_investigation_result(run, "result-one", 1, raw, NOW)


def test_ambiguous_duplicate_finding_is_rejected():
    run, raw = investigation()
    raw["journal_records"] = [record(), record(resolution="confirmed", record_id="record-two")]
    with pytest.raises(ValueError, match="conflicting"):
        normalize_investigation_result(run, "result-one", 1, raw, NOW)


async def seed_result(sessions, product="product-one", project="project-one", *, corrupt=False, legacy=True):
    sample, raw = investigation(product, project)
    raw["journal_records"] = [record("one"), record("two", record_id="record-two")]
    # Stored provider evidence has already passed through the canonical serializer.
    from l5_services.devops.results import evidence_bytes
    raw = json.loads(evidence_bytes(raw))
    run = Run(tenant_id=sample.tenant_id, run_id=sample.run_id, product_id=product, project_id=project,
              service_id="devops", configuration_id="configuration-one", configuration_revision=1,
              binding_id="binding-one", binding_generation=1, trigger_id="manual",
              input={"service_id": "devops", "capability": "investigation"}, admission=sample.admission,
              native_job_ref=sample.native_job_ref, origin="adp_submitted", state="succeeded",
              provider_state="completed", deadline_at=NOW + timedelta(hours=1))
    result_id = "result-" + product
    detail, rows = normalize_investigation_result(run, result_id, 1, raw, NOW)
    if legacy:
        detail.payload.pop("findings_index_version")
        detail.payload["finding_count"] = 0
    before = deepcopy(detail.payload)
    if corrupt:
        raw["journal_records"][0]["executionId"] = "foreign"
    async with sessions() as session:
        session.add(run)
        session.add(AssessmentResult(tenant_id=run.tenant_id, result_id=result_id, run_id=run.run_id, version=1, payload=raw))
        session.add(detail)
        if not legacy:
            session.add_all(rows)
        await session.commit()
    return result_id, before, raw


async def test_repair_existing_reports_two_products_pagination_triage_and_idempotence(native_scenario):
    sessions, _, _, client = native_scenario
    all_ids = set()
    for product, project in (("product-one", "project-one"), ("product-two", "project-two")):
        result_id, before, raw = await seed_result(sessions, product, project)
        root = f"/v1/products/{product}/projects/{project}/services/devops/results/{result_id}"
        assert (await client.get(root + "/findings")).json() == {"items": []}
        stale = await client.post(root + "/findings/reconcile", json={"expected_revision": 2})
        assert stale.status_code == 412
        denied = await client.post(root + "/findings/reconcile", json={"expected_revision": 1}, headers={"X-Test-Relationship": "2"})
        assert denied.status_code == 404
        foreign = root.replace(f"products/{product}", "products/foreign-product")
        assert (await client.post(foreign + "/findings/reconcile", json={"expected_revision": 1})).status_code == 404
        response = await client.post(root + "/findings/reconcile", json={"expected_revision": 1})
        assert response.status_code == 200, response.text
        contract = json.loads((Path(__file__).resolve().parents[4] / "docs/l5-services/contracts/v1/openapi.json").read_text())
        operation = next(spec for path in contract["paths"].values() for spec in path.values()
                         if spec.get("operationId") == "reconcileDevopsFindings")
        assert str(response.status_code) in operation["responses"] and "202" not in operation["responses"]
        assert not any(parameter["in"] == "header" and parameter.get("required")
                       for parameter in operation["parameters"])
        Draft202012Validator({**SCHEMA, "$ref": "#/$defs/FindingsReconcileReceipt"}).validate(response.json())
        assert response.json()["added_findings"] == 2
        first = (await client.get(root + "/findings?limit=1")).json()
        second = (await client.get(root + "/findings", params={"cursor": first["next_cursor"]})).json()
        rows = first["items"] + second["items"]
        assert len(rows) == 2
        all_ids.update(row["finding_id"] for row in rows)
        triage = await client.put(root + f'/findings/{rows[0]["finding_id"]}/triage',
                                  json={"decision": "false_positive", "reason": "Reviewed the ruled-out hypothesis."},
                                  headers={"If-Match": '"0"'})
        assert triage.status_code == 200
        repeated = await client.post(root + "/findings/reconcile", json={"expected_revision": 1})
        assert repeated.status_code == 200 and repeated.json()["added_findings"] == 0
        result = (await client.get(root)).json()
        assert result == {**before, "finding_count": 2, "findings_index_version": 2}
        async with sessions() as session:
            assert (await session.get(AssessmentResult, ("tenant-one", result_id))).payload == raw
            run = await session.get(Run, ("tenant-one", "run-" + product))
            assert run.state == "succeeded" and run.provider_state == "completed" and run.revision == 1
            assert (await session.scalars(select(Work))).all() == []
            assert (await session.get(Finding, ("tenant-one", rows[0]["finding_id"]))).triage_revision == 1
    assert len(all_ids) == 4


async def test_repair_refuses_changed_evidence_without_partial_index(native_scenario):
    sessions, _, _, client = native_scenario
    result_id, before, _ = await seed_result(sessions, corrupt=True)
    root = f"/v1/products/product-one/projects/project-one/services/devops/results/{result_id}"
    response = await client.post(root + "/findings/reconcile", json={"expected_revision": 1})
    assert response.status_code == 409
    assert (await client.get(root)).json() == before
    assert (await client.get(root + "/findings")).json() == {"items": []}


async def test_newly_collected_index_is_available_without_reconciliation(native_scenario):
    sessions, _, _, client = native_scenario
    result_id, detail, _ = await seed_result(sessions, legacy=False)
    root = f"/v1/products/product-one/projects/project-one/services/devops/results/{result_id}"
    assert (await client.get(root)).json()["finding_count"] == 2
    assert len((await client.get(root + "/findings")).json()["items"]) == 2


@pytest.mark.parametrize("tampered", [False, True])
async def test_v1_alias_upgrade_preserves_evidence_identity_and_triage(native_scenario, tampered):
    sessions, _, _, client = native_scenario
    result_id, _, _ = await seed_result(sessions, legacy=False)
    from l5_services.devops.findings import previous_index_payload
    async with sessions() as db:
        raw = await db.get(AssessmentResult, ("tenant-one", result_id))
        payload = deepcopy(raw.payload)
        content = json.loads(payload["journal_records"][0]["content"])
        content.update(finding_type="cause", resolution="ruled_in_as_cause")
        payload["journal_records"][0]["content"] = json.dumps(content)
        raw.payload = payload
        run = await db.get(Run, ("tenant-one", "run-product-one"))
        projected, rows = normalize_investigation_result(run, result_id, 1, payload, NOW)
        detail = await db.get(ResultDetail, ("tenant-one", result_id))
        detail.payload = {**projected.payload, "findings_index_version": 1}
        old_detail = deepcopy(detail.payload)
        ids = []
        for expected in rows:
            row = await db.get(Finding, ("tenant-one", expected.finding_id))
            row.payload = previous_index_payload(expected.payload)
            if expected.native_id == "one":
                row.triage_revision = 7
                if tampered:
                    row.payload = {**row.payload, "claim": "changed outside retained evidence"}
            ids.append(row.finding_id)
        old_findings = {row.finding_id: deepcopy(row.payload) for row in (await db.scalars(select(Finding))).all()}
        await db.commit()
    root = f"/v1/products/product-one/projects/project-one/services/devops/results/{result_id}"
    response = await client.post(root + "/findings/reconcile", json={"expected_revision": 1})
    assert response.status_code == (409 if tampered else 200), response.text
    async with sessions() as db:
        assert (await db.get(AssessmentResult, ("tenant-one", result_id))).payload == payload
        stored = (await db.scalars(select(Finding))).all()
        assert {r.finding_id for r in stored} == set(ids)
        changed = next(r for r in stored if r.native_id == "one")
        assert changed.triage_revision == 7
        if tampered:
            assert {r.finding_id: r.payload for r in stored} == old_findings
            assert (await client.get(root)).json() == old_detail
        else:
            assert response.json()["added_findings"] == 0 and response.json()["updated_findings"] == 1
            assert changed.payload["validation"] == "supported"
            assert changed.payload["devops"]["resolution"] == "ruled_in_as_cause"
            assert (await client.get(root)).json() == {**old_detail, "findings_index_version": 2}
    if not tampered:
        repeated = await client.post(root + "/findings/reconcile", json={"expected_revision": 1})
        assert repeated.status_code == 200 and repeated.json()["updated_findings"] == 0


def test_root_cause_type_without_explicit_resolution_remains_unverified():
    run, raw = investigation()
    item = record(resolution=None)
    content = json.loads(item["content"])
    content["finding_type"] = "root_cause"
    item["content"] = json.dumps(content)
    raw["journal_records"] = [item]
    assert normalize_investigation_result(run, "result", 1, raw, NOW)[1][0].payload["validation"] == "unverified"


async def test_handoff_recovery_requires_explicit_boolean_in_reconcile_request(native_scenario):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from l5_services.api.results import create_results_router
    from l5_services.findings import ResultStore

    sessions, _, _, _ = native_scenario
    result_id, _, _ = await seed_result(sessions)
    calls = []
    async with sessions() as db:
        run = await db.get(Run, ("tenant-one", "run-product-one"))

        class Backend:
            async def result_store(self, *_):
                return ResultStore(db, [run], actor_id="owner-one", clock=lambda: NOW)

            async def devops_resume_reindexed_remediation(self, *args):
                calls.append(args)
                assert (await db.get(ResultDetail, ("tenant-one", result_id))).payload["findings_index_version"] == 2
                return {"state": "queued", "operation_id": "original-operation"}

        app = FastAPI()
        app.include_router(create_results_router(lambda: Backend()), prefix="/v1/products/{product_id}/projects/{project_id}/services/{service_id}")
        path = f"/v1/products/product-one/projects/project-one/services/devops/results/{result_id}/findings/reconcile"
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://offline.invalid") as client:
            for body in ({"expected_revision": 1}, {"expected_revision": 1, "resume_remediation": False}):
                assert (await client.post(path, json=body)).status_code == 200
            assert not calls
            assert (await client.post(path, json={"expected_revision": 1, "resume_remediation": "true"})).status_code == 422
            response = await client.post(path, json={"expected_revision": 1, "resume_remediation": True})
            assert response.status_code == 200, response.text
            assert calls == [("product-one", "project-one", result_id)]
            Draft202012Validator({**SCHEMA, "$ref": "#/$defs/FindingsReconcileReceipt"}).validate(response.json())
