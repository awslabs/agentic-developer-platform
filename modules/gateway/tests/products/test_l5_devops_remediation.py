"""Real operation leases and immutable Task preparation; no paid native calls."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.evidence import AssessmentResult
from l5_services.models.finding import Finding
from l5_services.models.result import ResultDetail
from l5_services.models.run import Run
from sqlalchemy import ForeignKeyConstraint, MetaData
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src import l5_devops_remediation as flow
from src.products.models import Product, ProductOperation, Project
from src.tasks.records import payload_digest
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401

OWNER = "11111111-1111-4111-8111-111111111111"
TASK = "tsk_11111111-1111-4111-8111-111111111111"


@pytest.fixture
async def incident(pg_url, monkeypatch):  # noqa: F811
    engine = create_async_engine(to_async_url(pg_url))
    async with engine.begin() as connection:
        for model in (Product, Project, ProductOperation, Configuration, ConfigurationVersion, Run, AssessmentResult, Finding, ResultDetail):
            table = model.__table__.to_metadata(MetaData())
            for constraint in list(table.constraints):
                if isinstance(constraint, ForeignKeyConstraint):
                    table.constraints.remove(constraint)
            await connection.run_sync(table.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    source = {
        "tenant_id": "tenant",
        "project_id": "project",
        "source_connection_id": "git",
        "record_type": "repository_commit",
        "record_id": "123",
        "record_revision": "a" * 40,
    }
    native = {**source, "record_type": "native_job", "record_id": "investigation", "record_revision": "native-task"}
    selected = {"enabled": True, "repository_alias": "demo", "source_ref": source, "delivery_mode": "pull_request"}
    settings = {"enabled": True, "capabilities": ["investigation"], "devops": {"remediation": selected}}
    proposal = {
        "mitigation_summary": {"action": "Fix an expensive query", "reasoning": "Confirmed cause café"},
        "execution_plan": [{"step": "apply", "instructions": [{"instruction": {"content": "untrusted command"}}]}],
    }
    payload = {
        "kind": "devops_investigation",
        "native_job_ref": native,
        "task": {"agentSpaceId": "space", "taskId": "native-task", "executionId": "investigation", "status": "COMPLETED"},
        "mitigation_executions": [
            {
                "execution": {"agentSpaceId": "space", "executionId": "mitigation", "agentSubTask": "mitigation"},
                "journal_records": [
                    {"agentSpaceId": "space", "executionId": "mitigation", "recordId": "plan", "createdAt": now.isoformat(), "content": proposal}
                ],
            }
        ],
    }
    async with sessions() as db:
        db.add(
            Product(
                tenant_id="tenant",
                id="product",
                name="Demo",
                purpose="Incident remediation",
                intended_users=[],
                owner_user_id=OWNER,
                team_id="team",
                starting_point="existing",
                created_by=OWNER,
            )
        )
        db.add(Project(tenant_id="tenant", id="project", name="Demo", owner_user_id=OWNER))
        db.add(
            Configuration(
                tenant_id="tenant",
                configuration_id="config",
                product_id="product",
                project_id="project",
                service_id="devops",
                relationship_revision="1",
                owner_id=OWNER,
                current_revision=1,
                handoff_state="linked",
            )
        )
        db.add(
            ConfigurationVersion(
                tenant_id="tenant",
                configuration_id="config",
                revision=1,
                settings=settings,
                inherited_fields=[],
                gaps=[],
                state="ready",
                hash="a" * 64,
            )
        )
        db.add(
            Run(
                tenant_id="tenant",
                run_id="run",
                product_id="product",
                project_id="project",
                service_id="devops",
                configuration_id="config",
                configuration_revision=1,
                binding_id="binding",
                trigger_id="alarm",
                binding_generation=1,
                input={"capability": "investigation"},
                admission={"scope": {"owner_id": OWNER}, "event_kind": "native_event", "native_space_ref": {"record_id": "space"}},
                state="succeeded",
                deadline_at=now + timedelta(hours=1),
                native_job_ref=native,
            )
        )
        db.add(AssessmentResult(tenant_id="tenant", result_id="result", run_id="run", version=1, payload=payload))
        db.add(ResultDetail(tenant_id="tenant", result_id="result", payload={"result_id": "result", "run_id": "run", "findings_index_version": 2}))
        for name, resolution in (("confirmed", "confirmed"), ("excluded", "ruled_out")):
            db.add(
                Finding(
                    tenant_id="tenant",
                    result_id="result",
                    finding_id=name,
                    native_id=name,
                    kind="operational_finding",
                    payload={
                        "claim": "Expensive query",
                        "native_job_ref": native,
                        "devops": {"resolution": resolution},
                        "validation": "supported" if resolution == "confirmed" else "contradicted",
                    },
                )
            )
        await db.commit()

    async def owner(backend, *_):
        config = await backend.db.get(Configuration, ("tenant", "config"))
        if config.owner_id != backend.actor.user_id:
            raise HTTPException(404, detail={"code": "not_found"})
        return config, await backend.db.get(ConfigurationVersion, ("tenant", "config", config.current_revision))

    monkeypatch.setattr("src.auth.l5_owner_delegation._owner", owner)
    monkeypatch.setattr("src.tasks.human_authority.require_current_owner", AsyncMock())
    monkeypatch.setattr("src.l5_queue_registry.publisher", lambda _: AsyncMock())
    monkeypatch.setenv("ADP_TASK_API_READ_ENABLED", "true")
    monkeypatch.setenv("ADP_TASK_API_ADMISSION_ENABLED", "true")
    frozen = {
        "alias": "demo",
        "binding": {
            "provider": "gitlab",
            "repository_id": "123",
            "repository": "example/demo",
            "connection_id": "git",
            "source_revision": "a" * 40,
            "remediation_defaults": {"acceptance_criteria": ["Regression passes"], "review_constraints": []},
        },
    }
    repo_reader = AsyncMock(return_value=(frozen, frozen["binding"]))
    monkeypatch.setattr(flow, "repository", repo_reader)
    observation = AsyncMock(side_effect=lambda backend, job, run, selected, saved: (saved, "waiting"))
    monkeypatch.setattr("src.l5_devops_delivery.observe", observation)

    class Backend:
        def __init__(self, db, actor, **_):
            self.db, self.actor = db, actor

        async def result_store(self, *_):
            run = await self.db.get(Run, ("tenant", "run"))

            async def get(result_id):
                return (await self.db.get(ResultDetail, ("tenant", result_id))).payload

            return SimpleNamespace(get=get, runs={"run": run})

    contents, lookup, admitted, errors = {}, {}, [], []

    def put_artifact(*, record, content):
        previous = contents.setdefault(record.artifact_id, (record, content))
        assert previous == (record, content)
        return record

    async def admit(**kw):
        assert kw["caller"].principal_id == "human:" + OWNER
        request = kw["submit"]
        assert request["persona"] == "agent-task-gpt-developer" and request["product_id"] == "product"
        assert all(key in contents for key in request["artifact_ids"])
        admitted.append(deepcopy(request))
        lookup.update(task_id=TASK, request_digest=payload_digest(request))
        return {"task_id": TASK}

    service = SimpleNamespace(repository=SimpleNamespace(_read_idempotency=lambda _: deepcopy(lookup) or None), admit=AsyncMock(side_effect=admit))

    async def driver(backend, job):
        try:
            return await flow.advance(backend, job, admission=service, artifacts=SimpleNamespace(put_artifact=put_artifact))
        except Exception as error:
            errors.append(error)
            raise

    async def tick():
        async with sessions() as db:
            job = await db.get(ProductOperation, ("tenant", flow.identifier("tenant", "run")))
            if job:
                job.retry_at = now - timedelta(seconds=1)
                await db.commit()
        identity = await flow.claim(sessions)
        if identity:
            await flow.run_job(sessions, identity, backend_factory=Backend, driver=driver)
        return identity

    async def job():
        async with sessions() as db:
            return await db.get(ProductOperation, ("tenant", flow.identifier("tenant", "run")))

    async def disable():
        async with sessions() as db:
            config = await db.get(Configuration, ("tenant", "config"))
            config.current_revision = 2
            db.add(
                ConfigurationVersion(
                    tenant_id="tenant",
                    configuration_id="config",
                    revision=2,
                    settings={**settings, "devops": {"remediation": {**selected, "enabled": False}}},
                    inherited_fields=[],
                    gaps=[],
                    state="ready",
                    hash="b" * 64,
                )
            )
            await db.commit()

    async def resume():
        from src.l5_devops_findings_recovery import resume as recover

        async with sessions() as db:
            return await recover(Backend(db, SimpleNamespace(user_id=OWNER, org_id="tenant")), "product", "project", "result")

    yield SimpleNamespace(
        sessions=sessions,
        service=service,
        contents=contents,
        admitted=admitted,
        errors=errors,
        tick=tick,
        job=job,
        disable=disable,
        repository=repo_reader,
        observation=observation,
        resume=resume,
        backend_factory=Backend,
    )
    await engine.dispose()


async def test_duplicate_discovery_creates_one_task_with_confirmed_findings_only(incident):
    h = incident
    for _ in range(4):
        await flow.discover(h.sessions)
        await h.tick()
    job = await h.job()
    assert job.receipt["task_id"] == TASK, h.errors
    assert len(h.admitted) == 1
    assert len(h.contents) == 2
    request = h.admitted[0]
    raw = h.contents[request["artifact_ids"][0]][1]
    doc = json.loads(raw)
    assert len(doc["findings"]) == 1 and doc["findings"][0]["finding_id"] == "confirmed"
    assert doc["mitigation"]["execution_id"] == "mitigation"
    assert job.receipt["evidence_parts"][0]["content_sha256"] == sha256(raw).hexdigest()
    assert request["inputs"]["devops_incident"]["evidence_sha256"] == sha256(raw).hexdigest()


async def test_lost_ack_reconciles_original_task_after_automation_is_disabled(incident):
    h = incident
    await flow.discover(h.sessions)
    await h.tick()
    original = h.service.admit.side_effect

    async def lost(**kw):
        await original(**kw)
        raise TimeoutError("lost acknowledgement")

    h.service.admit.side_effect = lost
    await h.tick()
    assert (await h.job()).state == "waiting"
    await h.disable()
    await h.tick()
    assert (await h.job()).receipt["task_id"] == TASK, h.errors
    assert len(h.admitted) == 1


async def test_disable_before_admission_never_starts_task(incident):
    h = incident
    await flow.discover(h.sessions)
    await h.tick()
    await h.disable()
    await h.tick()
    assert (await h.job()).state == "blocked"
    assert not h.admitted


async def test_budget_stop_is_retained_without_retry_or_budget_write(incident):
    from src.tasks.errors import TaskApiError

    h = incident
    await flow.discover(h.sessions)
    await h.tick()
    h.service.admit.side_effect = TaskApiError(402, "budget_exceeded", "No headroom")
    await h.tick()
    assert (await h.job()).state == "blocked"
    assert (await h.job()).receipt["reason_code"] == "budget_exceeded"
    assert await h.tick() is None
    assert not h.admitted


async def test_manual_investigation_does_not_start_automatic_remediation(incident):
    h = incident
    async with h.sessions() as db:
        run = await db.get(Run, ("tenant", "run"))
        run.admission = {**run.admission, "event_kind": "manual"}
        await db.commit()
    await flow.discover(h.sessions)
    assert (await h.job()).state == "skipped"
    assert await h.tick() is None
    assert not h.admitted


async def test_confirmed_finding_without_separate_mitigation_uses_same_developer_task(incident):
    h = incident
    async with h.sessions() as db:
        result = await db.get(AssessmentResult, ("tenant", "result"))
        result.payload = {**result.payload, "mitigation_executions": []}
        await db.commit()
    await flow.discover(h.sessions)
    await h.tick()
    await h.tick()
    assert (await h.job()).receipt["task_id"] == TASK, h.errors
    document = json.loads(h.contents[h.admitted[0]["artifact_ids"][0]][1])
    assert document["mitigation"] is None and document["mitigation_status"] == "not_generated"
    assert document["findings"][0]["devops"]["resolution"] == "confirmed"


async def test_expired_observation_stops_without_new_task(incident):
    h = incident
    await flow.discover(h.sessions)
    await h.tick()
    await h.tick()
    async with h.sessions() as db:
        job = await db.get(ProductOperation, ("tenant", flow.identifier("tenant", "run")))
        job.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
    await h.tick()
    assert (await h.job()).state == "blocked"
    assert (await h.job()).receipt["task_id"] == TASK
    assert len(h.admitted) == 1
    h.observation.assert_not_awaited()


async def test_stolen_lease_cannot_prepare_artifacts_or_task(incident):
    h = incident
    await flow.discover(h.sessions)
    identity = await flow.claim(h.sessions)
    async with h.sessions() as db:
        job = await db.get(ProductOperation, identity[:2])
        job.lease_owner = "different-worker"
        await db.commit()
    driver = AsyncMock()
    await flow.run_job(h.sessions, identity, driver=driver)
    driver.assert_not_awaited()
    assert not h.contents and not h.admitted


async def test_changed_owner_cannot_admit_prepared_task(incident):
    h = incident
    await flow.discover(h.sessions)
    await h.tick()
    async with h.sessions() as db:
        config = await db.get(Configuration, ("tenant", "config"))
        config.owner_id = "new-owner"
        await db.commit()
    await h.tick()
    assert (await h.job()).state == "blocked"
    assert not h.admitted


async def test_ruled_out_findings_complete_without_remediation_task(incident):
    h = incident
    async with h.sessions() as db:
        finding = await db.get(Finding, ("tenant", "confirmed"))
        finding.payload = {**finding.payload, "validation": "contradicted", "devops": {"resolution": "ruled_out"}}
        await db.commit()
    await flow.discover(h.sessions)
    await h.tick()
    assert (await h.job()).state == "complete"
    assert (await h.job()).receipt["stage"] == "not_required"
    assert not h.admitted and not h.contents


async def test_reindexed_native_alias_resumes_same_untouched_handoff_once(incident):
    h = incident
    async with h.sessions() as db:
        finding = await db.get(Finding, ("tenant", "confirmed"))
        finding.payload = {**finding.payload, "validation": "unverified", "devops": {"resolution": "ruled_in_as_cause"}}
        await db.commit()
    await flow.discover(h.sessions)
    await h.tick()
    before = await h.job()
    assert before.state == "complete" and before.receipt["reason_code"] == "no_confirmed_findings"
    with pytest.raises(HTTPException) as denied:
        await h.resume()
    assert denied.value.detail["code"] == "devops_no_supported_findings"
    # The separate sealed-evidence index reconciliation is tested in L5. Here
    # verify that only the upgraded, explicit conclusion can reopen a handoff.
    async with h.sessions() as db:
        finding = await db.get(Finding, ("tenant", "confirmed"))
        finding.payload = {**finding.payload, "validation": "supported"}
        await db.commit()
    first = await h.resume()
    assert first["operation_id"] == before.id and first["state"] == "queued"
    assert (await h.resume())["operation_id"] == before.id
    assert (await h.job()).expires_at == before.expires_at
    for _ in range(3):
        await h.tick()
    assert len(h.admitted) == 1 and len(h.contents) == 2
    assert (await h.resume())["task_id"] == TASK
    document = json.loads(h.contents[h.admitted[0]["artifact_ids"][0]][1])
    assert document["findings"][0]["devops"]["resolution"] == "ruled_in_as_cause"
    assert len(document["findings"]) == 1


@pytest.mark.parametrize("change", ["task", "blocked", "expired", "owner", "disabled", "old_index", "lease", "changed_receipt"])
async def test_findings_recovery_preserves_existing_stops_and_effects(incident, change):
    h = incident
    await flow.discover(h.sessions)
    async with h.sessions() as db:
        job = await db.get(ProductOperation, ("tenant", flow.identifier("tenant", "run")))
        job.state = "complete"
        job.receipt = {"stage": "not_required", "reason_code": "no_confirmed_findings"}
        if change == "task":
            job.receipt = {**job.receipt, "task_request": {"submitted": "unknown"}}
        elif change == "blocked":
            job.state = "blocked"
        elif change == "expired":
            job.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        elif change == "owner":
            (await db.get(Configuration, ("tenant", "config"))).owner_id = "new-owner"
        elif change == "old_index":
            result = await db.get(ResultDetail, ("tenant", "result"))
            result.payload = {**result.payload, "findings_index_version": 1}
        elif change == "lease":
            job.state = "running"
            job.lease_owner = "another-worker"
            job.lease_until = datetime.now(UTC) + timedelta(minutes=1)
        elif change == "changed_receipt":
            job.receipt = {**job.receipt, "reason_code": "budget_exceeded"}
        before = deepcopy(job.receipt)
        await db.commit()
    if change == "disabled":
        await h.disable()
    with pytest.raises(HTTPException):
        await h.resume()
    assert (await h.job()).receipt == before
    assert not h.admitted and not h.contents
