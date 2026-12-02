"""Real Postgres leases + real repair/board preparation, without paid Tasks."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.evidence import AssessmentResult
from l5_services.models.run import Run
from l5_services.models.security_remediation import SecurityRemediation
from l5_services.models.security_remediation_attempt import SecurityRemediationAttempt
from sqlalchemy import ForeignKeyConstraint, MetaData
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src import l5_security_automation as flow
from src.products.models import Product, ProductOperation, Project
from src.tasks.records import payload_digest
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401

TASK = "tsk_11111111-1111-4111-8111-111111111111"
OWNER = "11111111-1111-4111-8111-111111111111"


@pytest.fixture
async def automation(pg_url, monkeypatch):  # noqa: F811
    engine = create_async_engine(to_async_url(pg_url))
    async with engine.begin() as connection:
        for model in (
            Product,
            Project,
            ProductOperation,
            Configuration,
            ConfigurationVersion,
            Run,
            AssessmentResult,
            SecurityRemediation,
            SecurityRemediationAttempt,
        ):
            table = model.__table__.to_metadata(MetaData())
            for constraint in list(table.constraints):
                if isinstance(constraint, ForeignKeyConstraint):
                    table.constraints.remove(constraint)
            await connection.run_sync(table.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    settings = {
        "enabled": True,
        "capabilities": ["vulnerability_remediation"],
        "continuum_auto_remediate": True,
        "continuum_delivery_mode": "pull_request",
        "continuum_auto_rescan": False,
    }
    source = dict(
        tenant_id="tenant",
        project_id="project",
        source_connection_id="git",
        record_type="repository_commit",
        record_id="repo",
        record_revision="a" * 40,
    )
    result = {
        "run_id": "run",
        "coverage": "complete",
        "continuum": {
            "artifacts": [
                {
                    "artifactId": "patch",
                    "artifactType": "PATCH",
                    "issue_id": "issue",
                    "body": {"patch": {"patch": "diff\n", "patchSha256": sha256(b"diff\n").hexdigest()}},
                }
            ]
        },
    }
    findings = [
        {
            "finding_id": "finding",
            "native_id": "native",
            "claim": "Original finding",
            "source_refs": [source],
            "locations": [{"filePath": "app.py", "lineStart": 1}],
            "provider_severity": "HIGH",
            "validation": "supported",
            "continuum": {"issue_id": "issue", "status": "CONFIRMED", "remediation_state": "unfixed"},
        }
    ]
    async with sessions() as db:
        db.add(
            Product(
                tenant_id="tenant",
                id="product",
                name="Example",
                purpose="Remediation",
                intended_users=[],
                owner_user_id=OWNER,
                team_id="team",
                starting_point="existing",
                created_by=OWNER,
            )
        )
        db.add(Project(tenant_id="tenant", id="project", name="Example", owner_user_id=OWNER))
        db.add(
            Configuration(
                tenant_id="tenant",
                configuration_id="config",
                product_id="product",
                project_id="project",
                service_id="security",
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
                service_id="security",
                configuration_id="config",
                configuration_revision=1,
                binding_id="binding",
                trigger_id="trigger",
                binding_generation=1,
                input={"capability": "vulnerability_remediation", "sources": [source]},
                admission={"scope": {"owner_id": OWNER}, "provider_identity": {}, "exclusions": []},
                state="succeeded",
                deadline_at=now + timedelta(hours=1),
                manifest={"sources": [source], "files": [{"path": "app.py", "source_ref": source}]},
            )
        )
        db.add(AssessmentResult(tenant_id="tenant", result_id="result", run_id="run", version=1, payload={}))
        await db.commit()

    async def owner(backend, *_):
        config = await backend.db.get(Configuration, ("tenant", "config"))
        version = await backend.db.get(ConfigurationVersion, ("tenant", "config", config.current_revision))
        if config.owner_id != backend.actor.user_id:
            raise HTTPException(404, detail={"code": "not_found"})
        return config, version

    membership = AsyncMock()
    monkeypatch.setattr("src.auth.l5_owner_delegation._owner", owner)
    monkeypatch.setattr("src.tasks.human_authority.require_current_owner", membership)
    monkeypatch.setattr("src.l5_queue_registry.publisher", lambda _: AsyncMock())
    monkeypatch.setenv("ADP_TASK_API_READ_ENABLED", "true")
    monkeypatch.setenv("ADP_TASK_API_ADMISSION_ENABLED", "true")
    handoffs = []

    class Backend:
        def __init__(self, db, actor, **_):
            self.db, self.actor = db, actor

        async def result_store(self, *_args, **_kwargs):
            run = await self.db.get(Run, ("tenant", "run"))

            async def handoff(*args, **kwargs):
                handoffs.append((args, kwargs))
                return {"mode": "server"}

            return SimpleNamespace(
                session=self.db,
                actor_id=OWNER,
                runs={"run": run},
                clock=lambda: datetime.now(UTC),
                get=AsyncMock(return_value=result),
                findings=AsyncMock(return_value=findings),
                security_remediation_defaults=AsyncMock(
                    return_value={
                        "repository_alias": "repo",
                        "acceptance_criteria": ["Regression tests pass"],
                        "review_constraints": [],
                        "auto_merge_allowed": True,
                    }
                ),
                security_remediation_task=AsyncMock(return_value={"state": "running"}),
                security_remediation_handoff=handoff,
            )

    contents = {}

    def put_artifact(*, record, content):
        if record.artifact_id in contents:
            assert contents[record.artifact_id] == (record, content)
        contents[record.artifact_id] = record, content
        return record

    artifacts = SimpleNamespace(put_artifact=put_artifact)
    admitted = []
    lookup = {}

    async def admit(**kw):
        assert kw["caller"].principal_id == "human:" + OWNER
        submit = kw["submit"]
        assert submit["persona"] == "agent-task-gpt-developer"
        assert submit["product_id"] == "product" and submit["project_id"] == "project"
        assert all(key in contents for key in submit["artifact_ids"])
        admitted.append(deepcopy(submit))
        lookup.update(task_id=TASK, request_digest=payload_digest(submit))
        return {"task_id": TASK}

    service = SimpleNamespace(repository=SimpleNamespace(_read_idempotency=lambda _: dict(lookup) or None), admit=AsyncMock(side_effect=admit))

    errors = []

    async def driver(backend, job):
        try:
            return await flow.advance(backend, job, admission=service, artifacts=artifacts)
        except Exception as error:
            errors.append(error)
            raise

    async def tick():
        identity = await flow.claim(sessions)
        if identity:
            await flow.run(sessions, identity, backend_factory=Backend, driver=driver)
        return identity

    async def job():
        async with sessions() as db:
            return await db.get(ProductOperation, ("tenant", flow.identifier("tenant", "result")))

    async def revision(**changes):
        async with sessions() as db:
            config = await db.get(Configuration, ("tenant", "config"))
            previous = await db.get(ConfigurationVersion, ("tenant", "config", config.current_revision))
            config.current_revision += 1
            db.add(
                ConfigurationVersion(
                    tenant_id="tenant",
                    configuration_id="config",
                    revision=config.current_revision,
                    settings={**previous.settings, **changes},
                    inherited_fields=[],
                    gaps=[],
                    state="ready",
                    hash=str(config.current_revision) * 64,
                )
            )
            await db.commit()

    yield SimpleNamespace(
        sessions=sessions,
        Backend=Backend,
        result=result,
        findings=findings,
        admitted=admitted,
        contents=contents,
        service=service,
        tick=tick,
        job=job,
        revision=revision,
        handoffs=handoffs,
        membership=membership,
        errors=errors,
    )
    await engine.dispose()


async def test_automatic_start_uses_real_board_and_one_task_without_browser(automation):
    h = automation
    await flow.discover(h.sessions)
    for _ in range(7):
        await h.tick()
    job = await h.job()
    assert job.state == "complete" and job.receipt["task_id"] == TASK, h.errors
    assert len(h.admitted) == len(h.handoffs) == 1
    assert len(h.contents) == 2  # Full finding evidence + typed Task board.
    assert "task_board" in h.admitted[0]["inputs"]
    await flow.discover(h.sessions)
    assert await h.tick() is None
    assert len(h.admitted) == 1
    assert h.membership.await_count > 1


@pytest.mark.parametrize("change", ["off", "rescan", "native", "failed"])
async def test_old_disabled_and_verification_scans_never_dispatch(automation, change):
    h = automation
    async with h.sessions() as db:
        run = await db.get(Run, ("tenant", "run"))
        if change == "off":
            version = await db.get(ConfigurationVersion, ("tenant", "config", 1))
            version.settings = {**version.settings, "continuum_auto_remediate": False}
        elif change == "rescan":
            run.input = {**run.input, "continuum_verification": {"original": "run"}}
        elif change == "native":
            run.origin = "native"
        else:
            run.state = "failed"
        await db.commit()
    await h.revision(continuum_auto_remediate=True)
    await flow.discover(h.sessions)
    assert await h.tick() is None
    assert h.admitted == [] and h.contents == {}


async def test_disabling_then_reenabling_does_not_revive_queued_work(automation):
    h = automation
    await flow.discover(h.sessions)
    await h.tick()
    await h.revision(continuum_auto_remediate=False)
    await h.revision(continuum_auto_remediate=True)
    await h.tick()
    assert (await h.job()).receipt["reason_code"] == "remediation_automation_disabled"
    assert (await h.job()).state == "blocked"
    assert h.admitted == [] and h.contents == {}


async def test_lost_task_response_reconciles_same_task_even_after_checkbox_disabled(automation):
    h = automation
    await flow.discover(h.sessions)
    for _ in range(3):
        await h.tick()
    original = h.service.admit.side_effect

    async def lost(**kw):
        await original(**kw)
        raise TimeoutError("Lost acceptance response")

    h.service.admit.side_effect = lost
    await h.tick()
    assert (await h.job()).state == "waiting"
    await h.revision(continuum_auto_remediate=False)
    async with h.sessions() as db:
        job = await db.get(ProductOperation, ("tenant", flow.identifier("tenant", "result")))
        job.retry_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
    await h.tick()
    await h.tick()
    assert (await h.job()).state == "complete", h.errors
    assert len(h.admitted) == h.service.admit.await_count == len(h.handoffs) == 1
    assert "reason_code" not in flow.status(await h.job())


async def test_manual_repair_is_not_taken_over(automation):
    h = automation
    async with h.sessions() as db:
        db.add(
            SecurityRemediation(
                tenant_id="tenant",
                result_id="result",
                artifact_id="patch",
                actor_id=OWNER,
                receipt={"state": "awaiting_artifacts"},
                updated_at=datetime.now(UTC),
            )
        )
        await db.commit()
    await flow.discover(h.sessions)
    await h.tick()
    assert (await h.job()).state == "skipped"
    assert h.admitted == [] and h.contents == {}


async def test_two_workers_cannot_claim_the_same_start(automation):
    import asyncio

    h = automation
    await flow.discover(h.sessions)
    claims = await asyncio.gather(flow.claim(h.sessions), flow.claim(h.sessions))
    assert sum(value is not None for value in claims) == 1


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"continuum_delivery_mode": "auto_merge"}, "remediation_automation_preferences_changed"),
        ({"enabled": False}, "remediation_automation_disabled"),
    ],
)
async def test_pending_start_rechecks_live_settings(automation, change, reason):
    h = automation
    await flow.discover(h.sessions)
    await h.revision(**change)
    await h.tick()
    assert (await h.job()).receipt["reason_code"] == reason
    assert not h.admitted


async def test_native_scan_with_no_patches_completes_without_task(automation):
    h = automation
    h.result["continuum"]["artifacts"] = []
    await flow.discover(h.sessions)
    await h.tick()
    assert (await h.job()).receipt["stage"] == "no_fixes"
    assert not h.admitted


async def test_admission_budget_failure_stops_without_changing_or_retrying_budget(automation):
    from src.tasks.errors import TaskApiError

    h = automation
    await flow.discover(h.sessions)
    for _ in range(3):
        await h.tick()
    h.service.admit.side_effect = TaskApiError(402, "budget_exceeded", "No headroom")
    await h.tick()
    assert (await h.job()).state == "blocked"
    assert (await h.job()).receipt["reason_code"] == "budget_exceeded"
    assert await h.tick() is None
    assert not h.admitted


async def test_revoked_membership_stops_before_upload_or_task(automation):
    h = automation
    await flow.discover(h.sessions)
    h.membership.side_effect = HTTPException(403, detail={"code": "disallowed_scope"})
    await h.tick()
    assert (await h.job()).state == "blocked"
    assert not h.contents and not h.admitted


async def test_manual_automatic_race_cannot_prepare_two_boards_for_same_issue(automation):
    import asyncio

    from l5_services import security_remediation

    h = automation
    proposal = deepcopy(h.result["continuum"]["artifacts"][0])
    proposal.update(artifactId="proposal", artifactType="REMEDIATION_PROPOSAL")
    h.result["continuum"]["artifacts"].append(proposal)

    async def prepare(anchor, automatic):
        async with h.sessions() as db:
            backend = h.Backend(db, flow.ContinuationSubject(user_id=OWNER, org_id="tenant", team_id="team"))
            store = await backend.result_store()
            if automatic:
                store.security_remediation_initiation_id = "automatic"
            return await security_remediation.prepare(
                store, "result", anchor, {"repository_alias": "repo", "acceptance_criteria": ["Regression tests pass"], "task_board": True}
            )

    outcomes = await asyncio.gather(prepare("patch", True), prepare("proposal", False), return_exceptions=True)
    assert sum(isinstance(value, dict) for value in outcomes) == 1
    errors = [value for value in outcomes if isinstance(value, HTTPException)]
    assert len(errors) == 1 and errors[0].detail["code"] == "remediation_findings_already_selected"


async def test_automatic_start_batches_all_eligible_findings_into_one_task(automation):
    h = automation
    patch = deepcopy(h.result["continuum"]["artifacts"][0])
    patch.update(artifactId="patch-two", issue_id="issue-two")
    h.result["continuum"]["artifacts"].append(patch)
    finding = deepcopy(h.findings[0])
    finding.update(finding_id="finding-two", native_id="native-two")
    finding["continuum"]["issue_id"] = "issue-two"
    h.findings.append(finding)
    await flow.discover(h.sessions)
    for _ in range(7):
        await h.tick()
    assert (await h.job()).state == "complete", h.errors
    assert len(h.admitted) == 1
    assert (await h.job()).receipt["body"]["patch_artifact_ids"] == ["patch", "patch-two"]


async def test_unavailable_admission_has_a_bounded_retry_limit(automation):
    h = automation
    await flow.discover(h.sessions)
    for _ in range(3):
        await h.tick()
    h.service.admit.side_effect = ConnectionError("Unavailable")
    for _ in range(10):
        await h.tick()
        async with h.sessions() as db:
            job = await db.get(ProductOperation, ("tenant", flow.identifier("tenant", "result")))
            job.retry_at = datetime.now(UTC) - timedelta(seconds=1)
            await db.commit()
    job = await h.job()
    assert job.state == "blocked" and job.attempt_count == 10
    assert await h.tick() is None
    assert h.service.admit.await_count == 10 and not h.admitted


async def test_model_policy_gate_is_reported_without_retry(automation):
    from src.agentauth.model_policy import ModelPolicyError

    h = automation
    await flow.discover(h.sessions)
    for _ in range(3):
        await h.tick()
    h.service.admit.side_effect = ModelPolicyError("task_model_selection_missing")
    await h.tick()
    assert (await h.job()).state == "blocked"
    assert (await h.job()).receipt["reason_code"] == "task_model_selection_missing"
    assert await h.tick() is None
