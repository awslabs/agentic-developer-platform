"""Publication must recheck durable Continuum evidence before any peer call."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from l5_services.continuum_eligibility import (
    FIELD,
    FINDING_STATES,
    ISSUE_STATES,
    WORK_FIELD,
    manifest_digest,
)
from l5_services.models import AssessmentResult, Configuration, ConfigurationVersion, Publication, Run
from l5_services.models.base import Base
from l5_services.publication.client import ContextClient
from l5_services.publication.installed import InstalledPublicationClient
from l5_services.publication.recovery import repair_publication


NOW = datetime(2026, 1, 2, tzinfo=UTC)
PATHS = ("recovery", "publish", "read_receipt")
FAULTS = (
    "missing_run", "missing_result", "foreign_result_tenant", "wrong_payload_run",
    "wrong_result_run", "wrong_result_version", "wrong_product", "wrong_publication_scope",
    "wrong_publication_result", "wrong_publication_version", "wrong_result_reference_scope",
    "wrong_publication_native",
    "missing_run_verdict", "stale_verified_result", "unknown_run_verdict",
    "missing_result_verdict", "rejected_result_verdict", "unknown_result_verdict",
    "pre_admission_verdict", "future_verdict", "result_native_mismatch",
    "verdict_native_mismatch", "verdict_manifest_mismatch", "changed_run_manifest",
    "missing_run_quiescence", "pending_run_quiescence", "unknown_result_quiescence",
    "pending_result_quiescence", "quiescence_native_mismatch",
)


@pytest.fixture
async def publication_case(tmp_path):
    # SQLite deliberately permits damaged parent links: these tests exercise
    # readback defenses, including a missing row, independently of SQL FKs.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'publication.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    scope = dict(tenant_id="tenant", product_id="product", project_id="project",
                 owner_id="owner", relationship_revision="1", visibility="only_me")
    source = dict(tenant_id="tenant", project_id="project", source_connection_id="git",
                  record_type="repository_commit", record_id="repository", record_revision="a" * 40)
    native = dict(tenant_id="tenant", project_id="project", source_connection_id="aws",
                  record_type="continuum_scan", record_id="scan1", record_revision="environment1")
    run = Run(tenant_id="tenant", run_id="run", product_id="product", project_id="project",
              service_id="security", configuration_id="configuration", configuration_revision=1,
              binding_id="binding", binding_generation=1, trigger_id="manual", state="succeeded",
              provider_state="completed", input={"capability": "vulnerability_remediation", "sources": [source]},
              admission={"scope": scope, "delegation_id": "grant", "admitted_at": (NOW - timedelta(hours=1)).isoformat()},
              native_job_ref=native, deadline_at=NOW + timedelta(hours=1),
              manifest={"run_id": "run", "sources": [source], "archive": {"sha256": "b" * 64, "bytes": 100}})
    verdict = dict(state="verified", code="continuum_source_verified", observed_at=NOW.isoformat(),
                   native_job_ref=native, manifest_sha256=manifest_digest(run))
    quiescence = dict(state="settled", code="continuum_work_settled", observed_at=NOW.isoformat(),
                     native_job_ref=native, manifest_sha256=manifest_digest(run), scan_status="SUCCEEDED",
                     inventory_complete=True, finding_counts=dict.fromkeys(FINDING_STATES, 0),
                     issue_counts=dict.fromkeys(ISSUE_STATES, 0))
    run.monitoring = {FIELD: deepcopy(verdict), WORK_FIELD: deepcopy(quiescence)}
    result = AssessmentResult(tenant_id="tenant", result_id="result", run_id="run", version=1,
                              payload={"native_job_ref": native, "result_eligibility": verdict,
                                       "work_quiescence": quiescence, "findings": [], "coverage": "complete"})
    result_ref = dict(tenant_id="tenant", project_id="project", source_connection_id="l5-security",
                      record_type="security_result", record_id="result", record_revision="1")
    payload = dict(schema_version="1.0", contribution_id="publication", scope=scope,
                   result_ref=result_ref, run_id="run", native_job_ref=native,
                   source_refs=[source], classification="confidential", claims=[], evidence=[],
                   invalidation_watermark=0)
    publication = Publication(tenant_id="tenant", publication_id="publication", result_id="result",
                              result_version=1, destination="product-context", schema_version="1.0",
                              contribution_hash=sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                              payload=payload, state="pending", next_due_at=NOW)
    async with sessions() as session:
        session.add(Configuration(tenant_id="tenant", configuration_id="configuration", product_id="product",
                                  project_id="project", service_id="security", relationship_revision="1",
                                  owner_id="owner", current_revision=1, handoff_state="linked"))
        session.add(ConfigurationVersion(tenant_id="tenant", configuration_id="configuration", revision=1,
                                         settings={}, inherited_fields=[], gaps=[], state="ready", hash="c" * 64))
        session.add_all([run, result, publication])
        await session.commit()
    calls = []
    receipt = dict(receipt_id="receipt", contribution_id="publication", admitted_schema="1.0",
                   consumer_revision="1", record_refs=[result_ref])

    def receive(request):
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json=receipt)

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive), base_url="https://consumer.invalid") as transport:
        contract = dict(kind="security_result", schema_version="1.0", path="/internal/v1/context/l5-contributions",
                        private_read_fencing=True, qualification_ref="fixture-qualified-contract")
        installed = InstalledPublicationClient(service_kind="security", destination="product-context",
                                               transport=transport, sessions=sessions, contract=contract)
        plain = ContextClient(transport, "grant", private_read_fencing=True,
                              scope={key: scope[key] for key in ("tenant_id", "product_id", "project_id")})
        yield SimpleNamespace(sessions=sessions, installed=installed, plain=plain, calls=calls, receipt=receipt)
    await engine.dispose()


async def damage(case, fault):
    async with case.sessions() as session:
        run = await session.get(Run, ("tenant", "run"))
        result = await session.get(AssessmentResult, ("tenant", "result"))
        publication = await session.get(Publication, ("tenant", "publication"))
        if fault in {"wrong_payload_run", "wrong_result_run"}:
            session.add(Run(tenant_id="tenant", run_id="other-run", product_id="product", project_id="project",
                            service_id="security", configuration_id="configuration", configuration_revision=1,
                            binding_id="binding", binding_generation=1, trigger_id="manual", state="succeeded",
                            input={"capability": "code_review", "sources": run.input["sources"]},
                            admission=deepcopy(run.admission), deadline_at=run.deadline_at))
        if fault == "missing_run":
            await session.execute(delete(Run).where(Run.tenant_id == "tenant", Run.run_id == "run"))
        elif fault == "missing_result":
            await session.delete(result)
        elif fault == "foreign_result_tenant":
            result.tenant_id = "another-tenant"
        elif fault == "wrong_payload_run":
            publication.payload = {**publication.payload, "run_id": "other-run"}
        elif fault == "wrong_result_run":
            result.run_id = "other-run"
        elif fault == "wrong_result_version":
            result.version = 2
        elif fault == "wrong_product":
            run.product_id = "another-product"
        elif fault == "wrong_publication_scope":
            publication.payload = {**publication.payload, "scope": {**publication.payload["scope"], "project_id": "other-project"}}
        elif fault in {"wrong_publication_result", "wrong_publication_version", "wrong_result_reference_scope"}:
            field, value = {"wrong_publication_result": ("record_id", "other-result"),
                            "wrong_publication_version": ("record_revision", "2"),
                            "wrong_result_reference_scope": ("project_id", "other-project")}[fault]
            publication.payload = {**publication.payload, "result_ref": {**publication.payload["result_ref"], field: value}}
        elif fault == "wrong_publication_native":
            publication.payload = {**publication.payload, "native_job_ref": {**publication.payload["native_job_ref"], "record_id": "other-scan"}}
        elif fault == "changed_run_manifest":
            run.manifest = {**run.manifest, "archive": {"sha256": "d" * 64, "bytes": 100}}
        elif fault in {"missing_run_verdict", "stale_verified_result", "unknown_run_verdict"}:
            monitoring = deepcopy(run.monitoring)
            if fault == "missing_run_verdict":
                monitoring.pop(FIELD)
            else:
                rejected = fault == "stale_verified_result"
                monitoring[FIELD].update(state="rejected" if rejected else "unknown",
                                         code="continuum_context_unselected" if rejected else "continuum_source_readback_unavailable")
            run.monitoring = monitoring
        elif fault in {"missing_run_quiescence", "pending_run_quiescence"}:
            monitoring = deepcopy(run.monitoring)
            if fault == "missing_run_quiescence":
                monitoring.pop(WORK_FIELD)
            else:
                monitoring[WORK_FIELD].update(state="pending", code="continuum_work_pending")
                monitoring[WORK_FIELD]["issue_counts"]["IN_PROGRESS"] = 1
            run.monitoring = monitoring
        else:
            payload = deepcopy(result.payload)
            verdict = payload["result_eligibility"]
            work = payload["work_quiescence"]
            if fault == "missing_result_verdict":
                payload.pop("result_eligibility")
            elif fault in {"rejected_result_verdict", "unknown_result_verdict"}:
                rejected = fault == "rejected_result_verdict"
                verdict.update(state="rejected" if rejected else "unknown",
                               code="continuum_archive_unverified" if rejected else "continuum_source_readback_unavailable")
            elif fault == "pre_admission_verdict":
                verdict["observed_at"] = (NOW - timedelta(hours=2)).isoformat()
            elif fault == "future_verdict":
                verdict["observed_at"] = datetime(2099, 1, 1, tzinfo=UTC).isoformat()
            elif fault == "result_native_mismatch":
                payload["native_job_ref"] = {**payload["native_job_ref"], "record_id": "another-scan"}
            elif fault == "verdict_native_mismatch":
                verdict["native_job_ref"] = {**verdict["native_job_ref"], "record_id": "another-scan"}
            elif fault == "verdict_manifest_mismatch":
                verdict["manifest_sha256"] = "e" * 64
            elif fault == "unknown_result_quiescence":
                work.update(state="unknown", code="continuum_work_readback_unavailable",
                            inventory_complete=False, finding_counts=None, issue_counts=None)
            elif fault == "pending_result_quiescence":
                work.update(state="pending", code="continuum_work_pending")
                work["finding_counts"]["VALIDATING"] = 1
            elif fault == "quiescence_native_mismatch":
                work["native_job_ref"] = {**work["native_job_ref"], "record_id": "another-scan"}
            else:
                raise AssertionError(f"Unhandled fault: {fault}")
            result.payload = payload
        # Keep payload integrity internally consistent so the regressions test
        # authoritative lineage, rather than merely a stale copied hash.
        publication.contribution_hash = sha256(json.dumps(publication.payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        await session.commit()


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("fault", FAULTS)
async def test_ineligible_publication_stops_before_any_transport(publication_case, path, fault):
    case = publication_case
    await damage(case, fault)
    if path == "recovery":
        # A plain client cannot hide an absent guard in the repair service.
        await repair_publication(case.sessions, case.plain, "tenant", "publication", now=NOW)
    else:
        async with case.sessions() as session:
            publication = await session.get(Publication, ("tenant", "publication"))
        with pytest.raises(ValueError):
            await getattr(case.installed, path)(publication)
    assert case.calls == []
    async with case.sessions() as session:
        publication = await session.get(Publication, ("tenant", "publication"))
        assert publication.receipt is None and publication.state != "published"


@pytest.mark.parametrize("path", PATHS)
async def test_verified_settled_publication_reaches_transport(publication_case, path):
    case = publication_case
    if path == "recovery":
        assert await repair_publication(case.sessions, case.plain, "tenant", "publication", now=NOW)
        async with case.sessions() as session:
            publication = await session.get(Publication, ("tenant", "publication"))
            assert publication.state == "published" and publication.receipt == case.receipt
    else:
        async with case.sessions() as session:
            publication = await session.get(Publication, ("tenant", "publication"))
        assert await getattr(case.installed, path)(publication) == case.receipt
    assert case.calls == [("POST" if path == "publish" else "GET", "/internal/v1/context/l5-contributions"
                           + ("" if path == "publish" else "/publication"))]
