"""Independent SQL tests of paid scan admission, uncertainty and replay."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from l5_services.admission import admit_run, persist_admission
from l5_services.models import Configuration, ConfigurationVersion, Run, RunReceipt, Work, WorkerAttempt
from l5_services.models.base import Base
from l5_services.run_access import RunStore


NOW = datetime(2026, 1, 1, tzinfo=UTC)


def ref(kind, identifier, connection="connection"):
    return dict(tenant_id="tenant", project_id="project", source_connection_id=connection,
                record_type=kind, record_id=identifier, record_revision="1")


def limits(concurrency=1, amount="25"):
    return dict(deadline_seconds=3600, max_provider_attempts=1, max_polls=100,
                concurrency=concurrency, max_cost=amount, currency="USD", policy_ref=ref("policy", "allowance"))


def admission(*, revision=1, concurrency=1, amount="25", key=None, capability="vulnerability_remediation"):
    run_id = str(uuid4())
    source = {**ref("repository_commit", "repository"), "record_revision": "a" * 40}
    inputs = dict(service_id="security", configuration_revision=revision, binding_id="binding",
                  capability=capability, sources=[source])
    snapshot = dict(admitted_at=NOW.isoformat(), configuration_hash="f" * 64, limits=limits(concurrency, amount), exclusions=[],
                    scope=dict(tenant_id="tenant", product_id="product", project_id="project", owner_id="owner", relationship_revision="1"))
    run = Run(tenant_id="tenant", run_id=run_id, product_id="product", project_id="project", service_id="security",
              configuration_id="configuration", configuration_revision=revision, binding_id="binding", trigger_id="manual",
              binding_generation=1, input=inputs, admission=snapshot, deadline_at=NOW + timedelta(hours=1))
    digest = sha256(json.dumps(dict(input=inputs, event_id=None, exclusions=[]), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    receipt = RunReceipt(tenant_id="tenant", product_id="product", project_id="project", service_id="security",
                         actor_id="owner", operation="submit", idempotency_key=key or str(uuid4()), request_hash=digest,
                         run_id=run_id, expires_at=NOW + timedelta(hours=1))
    work = Work(tenant_id="tenant", work_id=str(uuid4()), run_id=run_id, kind="execute", generation=1, step=0, due_at=NOW)
    return run, receipt, work


@pytest.fixture
async def db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'continuum-admission.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        session.add(Configuration(tenant_id="tenant", configuration_id="configuration", product_id="product",
                                  project_id="project", service_id="security", relationship_revision="1", owner_id="owner",
                                  current_revision=1, handoff_state="linked"))
        session.add(ConfigurationVersion(tenant_id="tenant", configuration_id="configuration", revision=1,
                                         settings={"limits": limits()}, inherited_fields=[], gaps=[], state="ready", hash="f" * 64))
        await session.commit()
    yield sessions
    await engine.dispose()


async def save(db, bundle):
    async with db() as session:
        try:
            await persist_admission(session, *bundle)
        except HTTPException as error:
            return error
        except IntegrityError as error:
            return error
    return bundle[0]


async def revise(db, revision, *, concurrency=1, amount="25"):
    async with db() as session:
        current = await session.get(Configuration, ("tenant", "configuration"))
        current.current_revision = revision
        session.add(ConfigurationVersion(tenant_id="tenant", configuration_id="configuration", revision=revision,
                                         settings={"limits": limits(concurrency, amount)}, inherited_fields=[], gaps=[],
                                         state="ready", hash="f" * 64))
        await session.commit()


async def settle(db, run_id, *, state, provider, attempt=None, native=False):
    async with db() as session:
        run = await session.get(Run, ("tenant", run_id))
        run.state, run.provider_state = state, provider
        run.native_job_ref = ref("continuum_scan", "scan") if native else None
        if native and provider in {"completed", "failed"}:
            from l5_services.continuum_eligibility import WORK_FIELD, FINDING_STATES, ISSUE_STATES, manifest_digest
            run.monitoring = {WORK_FIELD: dict(state="settled", code="continuum_work_settled", observed_at=NOW.isoformat(),
                native_job_ref=run.native_job_ref, manifest_sha256=manifest_digest(run),
                scan_status="SUCCEEDED" if provider == "completed" else "FAILED", inventory_complete=True,
                finding_counts=dict.fromkeys(FINDING_STATES, 0), issue_counts=dict.fromkeys(ISSUE_STATES, 0))}
        for work in (await session.scalars(select(Work).where(Work.run_id == run_id))).all():
            work.completed_at = NOW
        if attempt is not None:
            session.add(WorkerAttempt(tenant_id="tenant", attempt_id=str(uuid4()), run_id=run_id, operation="submit",
                                     first_work_id="original", first_fence=1, idempotency_token="a" * 64,
                                     input_hash="b" * 64, started_at=NOW, status=attempt, native_job_ref=run.native_job_ref))
        await session.commit()


async def test_simultaneous_distinct_keys_commit_only_one_run_receipt_and_work(db):
    outcomes = await asyncio.gather(save(db, admission()), save(db, admission()))
    assert sum(isinstance(row, Run) for row in outcomes) == 1
    error = next(row for row in outcomes if isinstance(row, HTTPException))
    assert error.detail["code"] == "continuum_concurrency_exhausted"
    assert error.detail["reserved_allowance"] == "25" and error.detail["actual_cost"] is None
    async with db() as session:
        assert [await session.scalar(select(func.count()).select_from(model)) for model in (Run, RunReceipt, Work)] == [1, 1, 1]


async def test_cross_revision_runs_share_the_same_atomic_slots(db):
    assert isinstance(await save(db, admission()), Run)
    await revise(db, 2, concurrency=2)
    outcomes = await asyncio.gather(save(db, admission(revision=2, concurrency=2)),
                                    save(db, admission(revision=2, concurrency=2)))
    assert sum(isinstance(row, Run) for row in outcomes) == 1
    error = next(row for row in outcomes if isinstance(row, HTTPException))
    assert error.detail["active_runs"] == 2 and error.detail["reserved_allowance"] == "50"
    stale = await save(db, admission(revision=1))
    assert stale.detail["code"] == "stale_revision"


async def test_same_key_winner_survives_configuration_change_before_loser_persistence(db):
    key = str(uuid4())
    winner, loser = admission(key=key), admission(key=key)
    assert isinstance(await save(db, winner), Run)
    await revise(db, 2)
    # This loser already passed admission's first receipt read before the winner
    # committed. Persistence must reach the existing IntegrityError/replay path.
    assert isinstance(await save(db, loser), IntegrityError)
    assert (await save(db, admission(revision=1))).detail["code"] == "stale_revision"
    async with db() as session:
        assert await session.scalar(select(func.count()).select_from(Run)) == 1


async def test_reconcile_cannot_resume_blocked_pre_effect_run_after_slot_was_reused(db):
    first = admission()
    assert isinstance(await save(db, first), Run)
    await settle(db, first[0].run_id, state="blocked", provider="not_started")
    assert isinstance(await save(db, admission()), Run)
    async with db() as session:
        store = RunStore(session, "tenant", "product", "project", "security", "owner", "1")
        with pytest.raises(HTTPException) as caught:
            await store.reconcile(first[0].run_id, "Source access repaired", str(uuid4()), now=NOW)
        assert caught.value.detail["code"] == "continuum_concurrency_exhausted"
    async with db() as session:
        assert (await session.get(Run, ("tenant", first[0].run_id))).state == "blocked"
        assert await session.scalar(select(func.count()).select_from(Work).where(Work.run_id == first[0].run_id)) == 1


async def test_reconcile_can_resume_pre_effect_run_when_its_slot_is_free(db):
    first = admission()
    assert isinstance(await save(db, first), Run)
    await settle(db, first[0].run_id, state="blocked", provider="not_started")
    async with db() as session:
        store = RunStore(session, "tenant", "product", "project", "security", "owner", "1")
        result = await store.reconcile(first[0].run_id, "Source access repaired", str(uuid4()), now=NOW)
    assert result["state"] == "admitted"
    assert (await save(db, admission())).detail["code"] == "continuum_concurrency_exhausted"


async def test_read_only_reconciliation_remains_available_for_unknown_effect(db):
    first = admission()
    assert isinstance(await save(db, first), Run)
    await settle(db, first[0].run_id, state="blocked", provider="unknown", attempt="outcome_unknown")
    async with db() as session:
        store = RunStore(session, "tenant", "product", "project", "security", "owner", "1")
        result = await store.reconcile(first[0].run_id, "Read the original native effect", str(uuid4()), now=NOW)
    assert result["state"] == "blocked"
    async with db() as session:
        owed = (await session.scalars(select(Work).where(Work.completed_at.is_(None)))).one()
        assert owed.run_id == first[0].run_id and owed.kind == "reconcile"


@pytest.mark.parametrize("state,provider,attempt,native", [
    ("outcome_unknown", "unknown", "outcome_unknown", False),
    ("blocked", "unknown", "outcome_unknown", False),
    ("cancelled", "unknown", "outcome_unknown", False),
    ("expired", "unknown", "outcome_unknown", False),
    ("failed", "not_started", "prepared", False),
    ("cancelled", "running", "accepted", True),
    ("expired", "running", "accepted", True),
    ("succeeded", "completed", "outcome_unknown", True),
])
async def test_unknown_effect_blocks_even_after_retirement_or_limit_revision(db, state, provider, attempt, native):
    first = admission()
    assert isinstance(await save(db, first), Run)
    original = deepcopy(first[0].admission)
    await settle(db, first[0].run_id, state=state, provider=provider, attempt=attempt, native=native)
    await revise(db, 2, concurrency=10, amount="1")
    result = await save(db, admission(revision=2, concurrency=10, amount="1"))
    assert result.detail["code"] == "continuum_outcome_unresolved"
    assert result.detail["uncertain_runs"] == 1 and result.detail["reserved_allowance"] == "25"
    assert result.detail["actual_cost"] is None
    async with db() as session:
        stored = await session.get(Run, ("tenant", first[0].run_id))
        assert stored.admission == original and stored.provider_state == provider


@pytest.mark.parametrize("state,provider,attempt,native", [
    ("succeeded", "completed", "accepted", True),
    ("failed", "failed", "accepted", True),
    ("failed", "failed", "definitive_failure", False),
    ("cancelled", "not_started", None, False),
])
async def test_known_terminal_or_no_effect_releases_slot_without_erasing_allowance(db, state, provider, attempt, native):
    first = admission()
    assert isinstance(await save(db, first), Run)
    original = deepcopy(first[0].admission)
    await settle(db, first[0].run_id, state=state, provider=provider, attempt=attempt, native=native)
    assert isinstance(await save(db, admission()), Run)
    async with db() as session:
        assert (await session.get(Run, ("tenant", first[0].run_id))).admission == original


@pytest.mark.parametrize("attempt_ref", [None, ref("continuum_scan", "other-scan")])
async def test_terminal_run_requires_its_original_accepted_attempt_identity(db, attempt_ref):
    first = admission()
    assert isinstance(await save(db, first), Run)
    await settle(db, first[0].run_id, state="failed", provider="completed", attempt="accepted", native=True)
    async with db() as session:
        attempt = (await session.scalars(select(WorkerAttempt))).one()
        attempt.native_job_ref = attempt_ref
        await session.commit()
    assert (await save(db, admission())).detail["code"] == "continuum_outcome_unresolved"


@pytest.mark.parametrize("change", ["zero", "nan", "infinity", "negative", "foreign_policy", "currency", "stale_limits"])
async def test_unverified_or_nonpositive_allowance_cannot_admit(db, change):
    bundle = admission()
    selected = bundle[0].admission["limits"]
    if change in {"zero", "nan", "infinity", "negative"}:
        selected["max_cost"] = {"zero": "0", "nan": "NaN", "infinity": "Infinity", "negative": "-1"}[change]
    if change == "foreign_policy":
        selected["policy_ref"]["project_id"] = "another-project"
    if change == "currency":
        selected["currency"] = "EUR"
    if change == "stale_limits":
        selected["concurrency"] = 10
    result = await save(db, bundle)
    assert result.detail["code"] == "continuum_allowance_unverified"


async def test_legacy_security_work_does_not_consume_continuum_slots(db):
    legacy = admission(capability="code_review")
    legacy[0].state, legacy[0].provider_state = "outcome_unknown", "unknown"
    assert isinstance(await save(db, legacy), Run)
    assert isinstance(await save(db, admission()), Run)


async def test_simultaneous_identical_key_reaches_existing_replay_path(db):
    key = str(uuid4())
    first, second = admission(key=key), admission(key=key)
    outcomes = await asyncio.gather(save(db, first), save(db, second))
    assert sum(isinstance(row, Run) for row in outcomes) == 1
    assert sum(isinstance(row, IntegrityError) for row in outcomes) == 1
    saved = next(row for row in outcomes if isinstance(row, Run))
    verified = dict(
        scope=saved.admission["scope"], service_id="security", actor_id="owner", actor_type="human", exclusions=[],
        configuration_enabled=True, configuration_id="configuration", configuration_revision=1,
        binding_state="ready", binding_id="binding", delegation_active=True,
        connection_ref=ref("connection", "connection"), binding_connection_ref=ref("connection", "connection"),
        native_space_ref=ref("security_space", "space"),
        provider_identity=dict(account_id="123456789012", region="us-east-1", role_arn="arn:aws:iam::123456789012:role/Connection"),
        source_registration=dict(service_role="arn:aws:iam::123456789012:role/Source", bucket="source-bucket"),
        trigger=dict(trigger_id="manual", enabled=True, capability="vulnerability_remediation", binding_id="binding",
                     kind="manual", source_refs=saved.input["sources"]),
    )
    await settle(db, saved.run_id, state="blocked", provider="unknown", attempt="outcome_unknown")
    async with db() as session:
        replayed = await admit_run(session, SimpleNamespace(), saved.input, verified, key, now=NOW, replay_only=True)
    assert replayed.run_id == saved.run_id and replayed.state == "blocked"


@pytest.mark.parametrize('proof', ['missing', 'pending', 'unknown', 'foreign', 'future', 'unfinished_findings', 'unfinished_issues'])
async def test_scan_terminal_alone_never_releases_native_follow_on_allowance(db, proof):
    from l5_services.continuum_eligibility import WORK_FIELD
    first = admission()
    assert isinstance(await save(db, first), Run)
    await settle(db, first[0].run_id, state='failed', provider='completed', attempt='accepted', native=True)
    async with db() as session:
        run = await session.get(Run, ('tenant', first[0].run_id))
        monitoring = deepcopy(run.monitoring)
        work = monitoring[WORK_FIELD]
        if proof == 'missing':
            monitoring.pop(WORK_FIELD)
        elif proof in {'pending', 'unknown'}:
            work.update(state=proof, code='continuum_work_pending' if proof == 'pending' else 'continuum_work_scope_pending')
        elif proof == 'foreign':
            work['native_job_ref'] = ref('continuum_scan', 'foreign')
        elif proof == 'future':
            work['observed_at'] = (datetime.now(UTC) + timedelta(days=1)).isoformat()
        elif proof == 'unfinished_findings':
            work['finding_counts']['VALIDATING'] = 1
        else:
            work['issue_counts']['IN_PROGRESS'] = 1
        run.monitoring = monitoring
        await session.commit()
    denied = await save(db, admission())
    assert denied.detail['code'] == 'continuum_outcome_unresolved'
    assert denied.detail['reserved_allowance'] == '25' and denied.detail['actual_cost'] is None
