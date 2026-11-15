"""Real SQL worker transitions keep identity, result eligibility and paid effects separate."""
import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from l5_services.adapters.protocol import AdapterOutcome
from l5_services.continuum_eligibility import FIELD, WORK_FIELD, FINDING_STATES, ISSUE_STATES, manifest_digest
from l5_services.models import AssessmentResult, Configuration, ConfigurationVersion, Finding, Publication, Run, Work, WorkerAttempt
from l5_services.models.base import Base
from l5_services.runtime_support import run_provider_session
from l5_services.security_recovery import request_recovery
from l5_services.work_store import claim_work, finish_work, renew_work_lease
from l5_services.workers.execution import AuthorityRevoked, ExecutionService

NOW = datetime(2026, 1, 1, tzinfo=UTC)
NATIVE = dict(tenant_id='tenant', project_id='project', source_connection_id='connection',
              record_type='continuum_scan', record_id='scan', record_revision='environment')


def observation(run, *, source='verified', work='settled', scan='SUCCEEDED', now=NOW):
    eligibility = dict(state=source, code={'verified': 'continuum_source_verified', 'rejected': 'continuum_context_unselected',
        'unknown': 'continuum_source_readback_unavailable'}[source], observed_at=now.isoformat(),
        native_job_ref=NATIVE, manifest_sha256=manifest_digest(run))
    quiescence = dict(state=work, code={'settled': 'continuum_work_settled', 'pending': 'continuum_work_pending',
        'unknown': 'continuum_work_scope_pending'}[work], observed_at=now.isoformat(), native_job_ref=NATIVE,
        manifest_sha256=manifest_digest(run), scan_status=scan, inventory_complete=work == 'settled',
        finding_counts=dict.fromkeys(FINDING_STATES, 0) if work == 'settled' else None,
        issue_counts=dict.fromkeys(ISSUE_STATES, 0) if work == 'settled' else None)
    outcome = ('completed' if scan == 'SUCCEEDED' else 'failed') if work == 'settled' else ('running' if work == 'pending' else 'unknown')
    return dict(native_job_ref=NATIVE, native_status=scan, outcome=outcome, observed_at=now.isoformat(),
                progress_coverage='complete', result_eligibility=eligibility, work_quiescence=quiescence)


def result(obs):
    return dict(native_job_ref=NATIVE, result_eligibility=obs['result_eligibility'], work_quiescence=obs['work_quiescence'],
                findings=[], finding_count=0, coverage='complete', continuum={'fixed': False, 'remediation_state': 'unfixed', 'issues': [], 'artifacts': []})


@pytest.fixture
async def db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'lifecycle.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        session.add(Configuration(tenant_id='tenant', configuration_id='configuration', product_id='product', project_id='project',
            service_id='security', relationship_revision='1', owner_id='owner', current_revision=1, handoff_state='linked'))
        session.add(ConfigurationVersion(tenant_id='tenant', configuration_id='configuration', revision=1, settings={},
            inherited_fields=[], gaps=[], state='ready', hash='f' * 64))
        run = Run(tenant_id='tenant', run_id='run', product_id='product', project_id='project', service_id='security',
            configuration_id='configuration', configuration_revision=1, binding_id='binding', trigger_id='manual', binding_generation=1,
            state='running', provider_state='running', native_job_ref=NATIVE, input={'capability': 'vulnerability_remediation', 'sources': []},
            admission={'admitted_at': (NOW - timedelta(hours=1)).isoformat(), 'configuration_hash': 'f' * 64,
                'limits': {'max_polls': 100, 'max_provider_attempts': 1},
                'monitoring_policy': {'poll_interval_seconds': 60, 'poll_grace_seconds': 300},
                'scope': dict(tenant_id='tenant', product_id='product', project_id='project', owner_id='owner', visibility='only_me', relationship_revision='1')},
            manifest={'archive': {'sha256': 'a' * 64, 'bytes': 10}}, deadline_at=NOW + timedelta(hours=1))
        session.add(run)
        session.add(Work(tenant_id='tenant', work_id='work', run_id='run', kind='poll', generation=1, step=0, due_at=NOW))
        await session.commit()
    yield sessions
    await engine.dispose()


async def current(db):
    async with db() as session:
        return await session.get(Run, ('tenant', 'run'))


async def owed(db):
    async with db() as session:
        item = (await session.scalars(select(Work).where(Work.completed_at.is_(None)))).one()
        return {'schema_version': '1.0', 'work_id': item.work_id, 'generation': item.generation}, item


async def no_result(db):
    async with db() as session:
        assert [await session.scalar(select(func.count()).select_from(model)) for model in (AssessmentResult, Finding, Publication)] == [0, 0, 0]


def service(db, adapter, clock=lambda: NOW):
    return ExecutionService(db, None, None, AsyncMock(), AsyncMock(return_value=SimpleNamespace()), security_continuum_adapter=adapter, clock=clock)


@pytest.mark.parametrize('scan', ['SUCCEEDED', 'FAILED'])
async def test_rejected_source_waits_for_follow_on_then_fails_without_results(db, scan):
    run = await current(db)
    reply = observation(run, source='rejected', work='pending', scan=scan)
    adapter = SimpleNamespace(observe=AsyncMock(side_effect=lambda *_: AdapterOutcome(reply['outcome'], observation=reply)))
    worker = service(db, adapter)
    assert await worker.execute((await owed(db))[0])
    stored = await current(db)
    assert stored.state == 'running' and stored.provider_state == 'running'
    assert stored.monitoring[FIELD]['state'] == 'rejected'
    assert stored.monitoring['latest_observation']['native_status'] == scan
    await no_result(db)
    # A later repaired source cannot undo the definite rejection.
    reply = observation(stored, source='verified', work='settled', scan=scan, now=NOW + timedelta(seconds=60))
    worker.clock = lambda: NOW + timedelta(seconds=60)
    assert await worker.execute((await owed(db))[0])
    stored = await current(db)
    assert stored.state == 'failed' and stored.provider_state == ('completed' if scan == 'SUCCEEDED' else 'failed')
    assert stored.native_job_ref == NATIVE and stored.monitoring[FIELD]['state'] == 'rejected'
    assert stored.monitoring[WORK_FIELD]['state'] == 'settled'
    assert stored.monitoring['last_poll_error']['code'] == 'continuum_context_unselected'
    await no_result(db)


async def test_uncertain_source_then_verified_collect_registers_result_and_publication(db):
    run = await current(db)
    reply = observation(run, source='unknown')
    adapter = SimpleNamespace(observe=AsyncMock(side_effect=lambda *_: AdapterOutcome(reply['outcome'], observation=reply)),
        collect=AsyncMock(side_effect=lambda *_: AdapterOutcome('completed', observation=reply, result=result(reply))))
    worker = service(db, adapter)
    assert await worker.execute((await owed(db))[0])
    assert (await owed(db))[1].kind == 'poll'
    await no_result(db)
    reply = observation(run, now=NOW + timedelta(seconds=60))
    worker.clock = lambda: NOW + timedelta(seconds=60)
    assert await worker.execute((await owed(db))[0])
    assert (await owed(db))[1].kind == 'collect'
    assert await worker.execute((await owed(db))[0])
    assert (await current(db)).state == 'succeeded'
    async with db() as session:
        assert await session.scalar(select(func.count()).select_from(AssessmentResult)) == 1
        assert await session.scalar(select(func.count()).select_from(Publication)) == 1


@pytest.mark.parametrize('source', ['rejected', 'unknown'])
async def test_store_rejects_stale_verified_result_against_current_source_atomically(db, source):
    run = await current(db)
    good = observation(run)
    async with db() as session:
        row = await session.get(Run, ('tenant', 'run'))
        row.monitoring = {FIELD: good['result_eligibility'], WORK_FIELD: good['work_quiescence']}
        await session.commit()
    claim = await claim_work(db, 'work', 1, now=NOW)
    with pytest.raises(ValueError):
        await finish_work(db, claim, state='succeeded', provider_state='completed', observation=observation(run, source=source), result=result(good), now=NOW)
    assert (await current(db)).revision == run.revision
    await no_result(db)
    assert (await owed(db))[1].completed_at is None


@pytest.mark.parametrize('change', ['future', 'pre_admission', 'missing', 'unsettled', 'no_result'])
async def test_store_requires_fresh_bound_eligibility_and_quiescence(db, change):
    run = await current(db)
    obs = observation(run)
    async with db() as session:
        row = await session.get(Run, ('tenant', 'run'))
        row.monitoring = {FIELD: obs['result_eligibility'], WORK_FIELD: obs['work_quiescence']}
        await session.commit()
    payload = result(deepcopy(obs))
    if change in {'future', 'pre_admission'}:
        obs['result_eligibility']['observed_at'] = (NOW + timedelta(seconds=1) if change == 'future' else NOW - timedelta(hours=2)).isoformat()
        payload['result_eligibility'] = obs['result_eligibility']
    elif change == 'missing':
        obs.pop('result_eligibility')
    elif change == 'unsettled':
        obs['work_quiescence'] = observation(run, work='pending')['work_quiescence']
    else:
        payload = None
    claim = await claim_work(db, 'work', 1, now=NOW)
    with pytest.raises(ValueError):
        await finish_work(db, claim, state='succeeded', provider_state='completed', observation=obs, result=payload, now=NOW)
    await no_result(db)


@pytest.mark.parametrize('revoked', [False, True])
async def test_lost_claim_cannot_persist_source_verdict_or_result(db, revoked):
    run = await current(db)
    claim = await claim_work(db, 'work', 1, now=NOW)
    if revoked:
        async with db() as session:
            row = await session.get(Run, ('tenant', 'run'))
            row.revision += 1
            await session.commit()
    answer = await finish_work(db, claim, state='failed', provider_state='completed',
        observation=observation(run, source='rejected'), now=NOW if revoked else NOW + timedelta(seconds=61))
    assert answer is None
    assert FIELD not in ((await current(db)).monitoring or {})
    await no_result(db)


async def test_submit_adopts_identity_and_defers_terminal_scan_to_scoped_poll_with_fresh_clock(db):
    async with db() as session:
        run = await session.get(Run, ('tenant', 'run'))
        run.state, run.native_job_ref, run.provider_state = 'queued', None, 'not_started'
        run.deadline_at = NOW + timedelta(seconds=20)
        (await session.get(Work, ('tenant', 'work'))).kind = 'submit'
        await session.commit()
    instant = NOW
    async def submit(run, *_):
        nonlocal instant
        instant += timedelta(seconds=2)
        return AdapterOutcome('accepted', native_job_ref=NATIVE, observation=observation(run, source='rejected', work='unknown', now=instant))
    worker = service(db, SimpleNamespace(submit=submit), clock=lambda: instant)
    assert await worker.execute((await owed(db))[0])
    run = await current(db)
    assert run.native_job_ref == NATIVE and run.state == 'running' and run.provider_state == 'unknown'
    assert run.monitoring[FIELD]['state'] == 'rejected' and run.monitoring[WORK_FIELD]['state'] == 'unknown'
    assert (await owed(db))[1].due_at.replace(tzinfo=UTC) == NOW + timedelta(seconds=20)
    async with db() as session:
        attempt = (await session.scalars(select(WorkerAttempt))).one()
        assert attempt.status == 'accepted' and attempt.native_job_ref == NATIVE
    await no_result(db)


@pytest.mark.parametrize('recovery', [False, True])
async def test_expiry_requires_existing_owner_recovery_and_never_collects_rejected_source(db, recovery):
    async with db() as session:
        run = await session.get(Run, ('tenant', 'run'))
        run.state = 'expired'
        run.deadline_at = NOW - timedelta(minutes=1)
        if recovery:
            run.monitoring = request_recovery(run, NOW)
        await session.commit()
    run = await current(db)
    obs = observation(run, source='rejected')
    adapter = SimpleNamespace(observe=AsyncMock(return_value=AdapterOutcome('completed', observation=obs)))
    worker = service(db, adapter)
    assert await worker.execute((await owed(db))[0])
    assert (await current(db)).state == ('failed' if recovery else 'expired')
    assert adapter.observe.await_count == int(recovery)
    await no_result(db)


async def test_cancel_reads_existing_job_without_native_cancellation(db):
    async with db() as session:
        run = await session.get(Run, ('tenant', 'run'))
        run.state = 'cancel_requested'
        (await session.get(Work, ('tenant', 'work'))).kind = 'cancel'
        await session.commit()
    obs = observation(await current(db), source='rejected', work='pending')
    adapter = SimpleNamespace(observe=AsyncMock(return_value=AdapterOutcome('running', observation=obs)),
                              cancel=AsyncMock(side_effect=AssertionError('No native cancellation API')))
    worker = service(db, adapter)
    assert await worker.execute((await owed(db))[0])
    run = await current(db)
    assert run.state == 'cancel_requested' and run.provider_state == 'running'
    assert (await owed(db))[1].kind == 'poll'
    adapter.cancel.assert_not_awaited()
    assert worker.authorize.await_args.args[2] == 'observe'
    await no_result(db)


async def test_existing_success_reconcile_noop_does_not_require_new_result(db):
    async with db() as session:
        run = await session.get(Run, ('tenant', 'run'))
        run.state, run.provider_state = 'succeeded', 'completed'
        (await session.get(Work, ('tenant', 'work'))).kind = 'reconcile'
        await session.commit()
    worker = service(db, SimpleNamespace())
    assert await worker.execute((await owed(db))[0])
    assert (await current(db)).state == 'succeeded'
    worker.authorize.assert_not_awaited()
    await no_result(db)


async def prepare_collection(db):
    async with db() as session:
        run = await session.get(Run, ('tenant', 'run'))
        run.state, run.provider_state = 'collecting', 'completed'
        obs = observation(run)
        run.monitoring = {FIELD: obs['result_eligibility'], WORK_FIELD: obs['work_quiescence']}
        (await session.get(Work, ('tenant', 'work'))).kind = 'collect'
        await session.commit()


async def guarded_poll_worker(db, monkeypatch, failure, stage='broker'):
    """Real runtime guard and SQL worker, with only the external transports stubbed."""
    monkeypatch.setenv('L5_SERVICE_ID', 'security')
    identity = dict(account_id='123456789012', role_arn='arn:aws:iam::123456789012:role/Selected', region='us-east-1')
    source = {**NATIVE, 'record_type': 'repository', 'record_id': 'repository', 'record_revision': 'revision'}
    snapshot = dict(snapshot_id='snapshot', source_ref=source)
    async with db() as session:
        run = await session.get(Run, ('tenant', 'run'))
        run.input = {**run.input, 'sources': [source]}
        run.admission = {**run.admission, 'provider_identity': identity,
                         'connection_ref': {**source, 'record_type': 'connection'},
                         'delegation_id': 'grant', 'delegation_version': 1, 'source_snapshots': [snapshot]}
        await session.commit()
    control = SimpleNamespace(failing=True, broker_calls=0, provider_calls=0, now=NOW, failure_seconds=0,
                              verification_cancelled=False)

    def fail():
        control.now += timedelta(seconds=control.failure_seconds)
        if failure == 'read_timeout':
            raise httpx.ReadTimeout('verification transport did not complete')
        if failure == 'connect_error':
            raise httpx.ConnectError('verification transport unavailable')
        if failure == 'timeout':
            raise TimeoutError('verification wait did not complete')
        if failure == 'connection_error':
            raise ConnectionError('verification connection unavailable')

    async def broker(request):
        import json

        control.broker_calls += 1
        selected = json.loads(request.content)
        issued = dict(operation_id='run', attempt_id=selected['attempt_id'], delegation_revision=1,
                      provider_identity=identity, expires_at=(datetime.now(UTC) + timedelta(minutes=5)).isoformat())
        if control.failing and control.broker_calls > 1 and stage == 'broker':
            if failure == 'pending_verification':
                try:
                    await asyncio.Event().wait()
                finally:
                    control.verification_cancelled = True
            fail()
            if isinstance(failure, int):
                return httpx.Response(failure, json={'detail': {'code': 'delegation_denied'}})
            if failure == 'foreign_identity':
                issued['provider_identity'] = {**identity, 'account_id': '000000000000'}
            if failure == 'expired':
                issued['expires_at'] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        return httpx.Response(200, json=issued)

    async def read_source(*_):
        if control.failing and stage == 'source':
            fail()
            if failure == 'source_changed':
                return {**snapshot, 'source_ref': {**source, 'record_revision': 'another-revision'}}
        return snapshot

    class Provider:
        def client(self, service, *, region_name):
            assert (service, region_name) == ('continuum', identity['region'])
            return self

        def get_code_scan(self, **kwargs):
            assert kwargs == dict(environmentId=NATIVE['record_revision'], scanRunId=NATIVE['record_id'])
            control.provider_calls += 1
            return {'status': 'SCANNING'}

    transport = httpx.AsyncClient(base_url='https://gateway.example.invalid', transport=httpx.MockTransport(broker))
    sources = SimpleNamespace(read_source=AsyncMock(side_effect=read_source))

    async def authorize(run, claim, operation):
        assert operation == 'observe'
        return await run_provider_session(run, claim, transport, sources, lambda *_: Provider(),
                                          service_id='security', allowed_clients={'continuum'})

    async def observe(run, native, claim, scoped):
        assert native == NATIVE
        scan = await asyncio.to_thread(scoped.client('continuum').get_code_scan,
                                       environmentId=native['record_revision'], scanRunId=native['record_id'])
        obs = observation(run, work='pending', scan=scan['status'], now=control.now)
        return AdapterOutcome(obs['outcome'], observation=obs)

    worker = ExecutionService(db, None, None, AsyncMock(), authorize, service_id='security',
                              security_continuum_adapter=SimpleNamespace(observe=observe), clock=lambda: control.now)
    return worker, control, transport


@pytest.mark.parametrize('failure', ['read_timeout', 'connect_error', 'timeout', 'connection_error'])
@pytest.mark.parametrize('stage', ['broker', 'source'])
async def test_transient_security_verification_retries_without_an_unverified_provider_read(db, monkeypatch, failure, stage):
    worker, control, transport = await guarded_poll_worker(db, monkeypatch, failure, stage)
    try:
        envelope = (await owed(db))[0]
        assert await worker.execute(envelope)
        assert not await worker.execute(envelope)
        stored = await current(db)
        assert stored.state == 'running' and stored.provider_state == 'unknown' and stored.native_job_ref == NATIVE
        assert stored.monitoring['last_poll_error'] == {'code': 'status_read_failed'}
        assert stored.monitoring['consecutive_poll_errors'] == 1
        assert control.provider_calls == 0
        successor, work = await owed(db)
        assert work.kind == 'poll' and work.due_at.replace(tzinfo=UTC) == NOW + timedelta(seconds=60)
        async with db() as session:
            assert await session.scalar(select(func.count()).select_from(Work)) == 2
            assert await session.scalar(select(func.count()).select_from(WorkerAttempt)) == 0
        worker.publish.assert_awaited_once()
        await no_result(db)
        # The same native scan continues only after fresh source and broker
        # verification succeeds on the durable successor Work.
        control.failing = False
        control.now += timedelta(seconds=60)
        assert await worker.execute(successor)
        stored = await current(db)
        assert stored.state == 'running' and stored.provider_state == 'running' and stored.native_job_ref == NATIVE
        assert stored.monitoring['consecutive_poll_errors'] == 0 and 'last_poll_error' not in stored.monitoring
        assert control.provider_calls == 1 and (await owed(db))[1].kind == 'poll'
        await no_result(db)
    finally:
        await transport.aclose()


async def test_security_verification_timeout_at_deadline_does_not_extend_polling(db, monkeypatch):
    worker, control, transport = await guarded_poll_worker(db, monkeypatch, 'read_timeout')
    async with db() as session:
        run = await session.get(Run, ('tenant', 'run'))
        run.deadline_at = NOW + timedelta(seconds=30)
        await session.commit()
    control.failure_seconds = 31
    try:
        assert await worker.execute((await owed(db))[0])
        stored = await current(db)
        assert stored.state == 'expired' and stored.native_job_ref == NATIVE
        assert stored.monitoring['last_poll_error'] == {'code': 'status_read_failed'}
        assert control.provider_calls == 0
        async with db() as session:
            assert await session.scalar(select(func.count()).select_from(Work)) == 1
            assert await session.scalar(select(func.count()).select_from(Work).where(Work.completed_at.is_(None))) == 0
        worker.publish.assert_not_awaited()
        await no_result(db)
    finally:
        await transport.aclose()


async def test_security_verification_wait_timeout_cancels_proof_and_schedules_one_poll(db, monkeypatch):
    worker, control, transport = await guarded_poll_worker(db, monkeypatch, 'pending_verification')
    schedule = asyncio.run_coroutine_threadsafe
    cancellations = []

    def bounded_verification(coroutine, loop):
        future = schedule(coroutine, loop)

        class Verification:
            def result(self, *, timeout):
                assert timeout == 35  # The production bound remains unchanged.
                return future.result(timeout=0.02)

            def cancel(self):
                cancellations.append(future.cancel())

        return Verification()

    monkeypatch.setattr(asyncio, 'run_coroutine_threadsafe', bounded_verification)
    try:
        assert await worker.execute((await owed(db))[0])
        stored = await current(db)
        assert stored.state == 'running' and stored.native_job_ref == NATIVE
        assert stored.monitoring['last_poll_error'] == {'code': 'status_read_failed'}
        assert cancellations == [True] and control.verification_cancelled
        assert control.provider_calls == 0 and (await owed(db))[1].kind == 'poll'
        worker.publish.assert_awaited_once()
        async with db() as session:
            assert await session.scalar(select(func.count()).select_from(Work)) == 2
        await no_result(db)
    finally:
        await transport.aclose()


@pytest.mark.parametrize('capability,kind', [('vulnerability_remediation', 'submit'), ('vulnerability_remediation', 'collect'),
                                            ('vulnerability_remediation', 'reconcile'), ('vulnerability_remediation', 'cancel'),
                                            ('code_review', 'poll'), ('threat_model', 'poll')])
async def test_verification_timeout_outside_continuum_poll_preserves_authority_failure(db, monkeypatch, capability, kind):
    worker, control, transport = await guarded_poll_worker(db, monkeypatch, 'read_timeout')
    run = await current(db)
    run.input = {**run.input, 'capability': capability}
    claim = SimpleNamespace(work_id='work', owner='worker', fence=1, kind=kind)
    try:
        scoped = await worker.authorize(run, claim, 'observe')
        with pytest.raises(AuthorityRevoked, match='current Product work unavailable'):
            await asyncio.to_thread(scoped.client('continuum').get_code_scan,
                                    environmentId=NATIVE['record_revision'], scanRunId=NATIVE['record_id'])
        assert control.provider_calls == 0
    finally:
        await transport.aclose()


@pytest.mark.parametrize('failure,stage', [(401, 'broker'), (403, 'broker'), (409, 'broker'), (410, 'broker'),
                                          ('foreign_identity', 'broker'), ('expired', 'broker'), ('source_changed', 'source')])
async def test_definite_security_verification_denial_stops_without_a_provider_read(db, monkeypatch, failure, stage):
    worker, control, transport = await guarded_poll_worker(db, monkeypatch, failure, stage)
    try:
        assert await worker.execute((await owed(db))[0])
        stored = await current(db)
        assert stored.state == 'outcome_unknown' and stored.provider_state == 'running' and stored.native_job_ref == NATIVE
        assert stored.monitoring['last_poll_error']['code'] == 'work_authority_unavailable'
        assert stored.monitoring['last_poll_error']['stage'] == 'poll'
        assert control.provider_calls == 0
        async with db() as session:
            assert await session.scalar(select(func.count()).select_from(Work)) == 1
            assert await session.scalar(select(func.count()).select_from(Work).where(Work.completed_at.is_(None))) == 0
            assert await session.scalar(select(func.count()).select_from(WorkerAttempt)) == 0
        worker.publish.assert_not_awaited()
        await no_result(db)
    finally:
        await transport.aclose()


@pytest.mark.parametrize('scan', ['SCANNING', 'SUCCEEDED'])
async def test_long_installed_poll_commits_once_and_retains_the_native_scan(db, scan):
    instant = NOW
    envelope = (await owed(db))[0]

    async def observe(run, native, claim, provider):
        nonlocal instant
        assert adapter.observe.await_count == 1
        instant += timedelta(seconds=120)
        # A delayed/duplicate SQS delivery cannot start another observation
        # while the original worker verifies the source and native inventories.
        assert not await worker.execute(envelope)
        obs = observation(run, scan=scan, work='pending' if scan == 'SCANNING' else 'settled', now=instant)
        return AdapterOutcome(obs['outcome'], observation=obs)

    adapter = SimpleNamespace(observe=AsyncMock(side_effect=observe), submit=AsyncMock(), collect=AsyncMock())
    worker = ExecutionService(db, None, None, AsyncMock(), AsyncMock(return_value=SimpleNamespace()),
        security_continuum_adapter=adapter, clock=lambda: instant, service_id='security')
    assert await worker.execute(envelope)
    assert not await worker.execute(envelope)
    run = await current(db)
    assert run.state == ('running' if scan == 'SCANNING' else 'collecting')
    assert run.provider_state == ('running' if scan == 'SCANNING' else 'completed')
    assert run.native_job_ref == NATIVE
    assert run.monitoring['last_successful_poll_at'] == instant.isoformat()
    assert run.monitoring['latest_observation']['native_status'] == scan
    assert run.monitoring[FIELD]['state'] == 'verified'
    async with db() as session:
        original = await session.get(Work, ('tenant', 'work'))
        assert original.completed_at is not None and original.fence == 1
        assert await session.scalar(select(func.count()).select_from(Work)) == 2
        assert await session.scalar(select(func.count()).select_from(WorkerAttempt)) == 0
    assert (await owed(db))[1].kind == ('poll' if scan == 'SCANNING' else 'collect')
    adapter.observe.assert_awaited_once()
    adapter.submit.assert_not_awaited()
    adapter.collect.assert_not_awaited()
    worker.authorize.assert_awaited_once()
    worker.publish.assert_awaited_once()
    await no_result(db)


@pytest.mark.parametrize('lost', ['expired', 'replacement', 'run_revision', 'owner'])
async def test_long_poll_cannot_commit_after_losing_current_authority(db, lost):
    instant = NOW

    async def observe(run, native, claim, provider):
        nonlocal instant
        instant += timedelta(seconds=120)
        assert await claim_work(db, claim.work_id, claim.generation, now=instant, service_id='security') is None
        if lost in {'run_revision', 'owner'}:
            async with db() as session:
                if lost == 'run_revision':
                    (await session.get(Run, ('tenant', 'run'))).revision += 1
                else:
                    (await session.get(Work, ('tenant', 'work'))).lease_owner = 'another-owner'
                await session.commit()
        else:
            instant = NOW + timedelta(seconds=961)
            if lost == 'replacement':
                replacement = await claim_work(db, claim.work_id, claim.generation, now=instant, service_id='security')
                assert replacement is not None and replacement.fence > claim.fence
        assert not await renew_work_lease(db, claim, now=instant, lease_seconds=960)
        obs = observation(run, now=instant)
        return AdapterOutcome('completed', observation=obs)

    adapter = SimpleNamespace(observe=AsyncMock(side_effect=observe))
    worker = ExecutionService(db, None, None, AsyncMock(), AsyncMock(return_value=SimpleNamespace()),
        security_continuum_adapter=adapter, clock=lambda: instant, service_id='security')
    assert not await worker.execute((await owed(db))[0])
    run = await current(db)
    assert run.state == 'running' and run.provider_state == 'running' and run.native_job_ref == NATIVE
    assert FIELD not in (run.monitoring or {})
    assert 'last_successful_poll_at' not in (run.monitoring or {})
    assert (await owed(db))[1].completed_at is None
    async with db() as session:
        assert await session.scalar(select(func.count()).select_from(Work)) == 1
        assert await session.scalar(select(func.count()).select_from(WorkerAttempt)) == 0
    await no_result(db)
    worker.publish.assert_not_awaited()


async def test_long_poll_rejects_another_native_scan(db):
    instant = NOW

    async def observe(run, native, claim, provider):
        nonlocal instant
        instant += timedelta(seconds=120)
        obs = observation(run, now=instant)
        obs['native_job_ref'] = {**NATIVE, 'record_id': 'another-scan'}
        return AdapterOutcome('completed', observation=obs)

    adapter = SimpleNamespace(observe=AsyncMock(side_effect=observe))
    worker = ExecutionService(db, None, None, AsyncMock(), AsyncMock(return_value=SimpleNamespace()),
        security_continuum_adapter=adapter, clock=lambda: instant, service_id='security')
    with pytest.raises(ValueError, match='provider status does not match pinned job'):
        await worker.execute((await owed(db))[0])
    run = await current(db)
    assert run.state == 'running' and run.native_job_ref == NATIVE
    assert FIELD not in (run.monitoring or {})
    assert (await owed(db))[1].completed_at is None
    await no_result(db)
    worker.publish.assert_not_awaited()


async def test_long_installed_collection_keeps_lease_and_registers_result_once(db):
    await prepare_collection(db)
    instant = NOW

    async def collect(run, native, claim, provider):
        nonlocal instant
        instant += timedelta(seconds=120)
        # A second delivery cannot take over while the original collector is
        # still reading provider details and artifact evidence.
        assert await claim_work(db, claim.work_id, claim.generation, now=instant, service_id='security') is None
        obs = observation(run, now=instant)
        return AdapterOutcome('completed', observation=obs, result=result(obs))

    adapter = SimpleNamespace(collect=AsyncMock(side_effect=collect))
    worker = ExecutionService(db, None, None, AsyncMock(), AsyncMock(return_value=SimpleNamespace()),
        security_continuum_adapter=adapter, clock=lambda: instant, service_id='security')
    envelope = (await owed(db))[0]
    assert await worker.execute(envelope)
    assert not await worker.execute(envelope)
    assert (await current(db)).state == 'succeeded'
    assert (await current(db)).native_job_ref == NATIVE
    async with db() as session:
        assert (await session.get(Work, ('tenant', 'work'))).completed_at is not None
        assert await session.scalar(select(func.count()).select_from(AssessmentResult)) == 1
        assert await session.scalar(select(func.count()).select_from(Publication)) == 1
        assert await session.scalar(select(func.count()).select_from(WorkerAttempt)) == 0
    adapter.collect.assert_awaited_once()
    worker.publish.assert_not_awaited()


@pytest.mark.parametrize('lost', ['expired', 'replacement', 'run_revision'])
async def test_long_collection_cannot_commit_after_losing_current_authority(db, lost):
    await prepare_collection(db)
    instant = NOW

    async def collect(run, native, claim, provider):
        nonlocal instant
        instant += timedelta(seconds=120)
        assert await claim_work(db, claim.work_id, claim.generation, now=instant, service_id='security') is None
        if lost == 'run_revision':
            async with db() as session:
                row = await session.get(Run, ('tenant', 'run'))
                row.revision += 1
                await session.commit()
        else:
            # Even after the longer bound expires, the original claim cannot
            # resurrect its lease or overwrite a replacement worker's result.
            instant = NOW + timedelta(seconds=961)
            if lost == 'replacement':
                replacement = await claim_work(db, claim.work_id, claim.generation, now=instant, service_id='security')
                assert replacement is not None and replacement.fence > claim.fence
        assert not await renew_work_lease(db, claim, now=instant, lease_seconds=960)
        obs = observation(run, now=instant)
        return AdapterOutcome('completed', observation=obs, result=result(obs))

    adapter = SimpleNamespace(collect=AsyncMock(side_effect=collect))
    worker = ExecutionService(db, None, None, AsyncMock(), AsyncMock(return_value=SimpleNamespace()),
        security_continuum_adapter=adapter, clock=lambda: instant, service_id='security')
    assert not await worker.execute((await owed(db))[0])
    assert (await current(db)).state == 'collecting'
    assert (await current(db)).native_job_ref == NATIVE
    assert (await owed(db))[1].completed_at is None
    await no_result(db)
    worker.publish.assert_not_awaited()


@pytest.mark.parametrize('kind', ['reconcile', 'cancel', 'deadline'])
async def test_uncertain_original_attempt_can_be_identified_without_repeating_effect(db, kind):
    async with db() as session:
        run = await session.get(Run, ('tenant', 'run'))
        run.state = 'cancel_requested' if kind == 'cancel' else 'outcome_unknown'
        run.native_job_ref, run.provider_state = None, 'unknown'
        if kind == 'deadline':
            run.deadline_at = NOW - timedelta(seconds=1)
        (await session.get(Work, ('tenant', 'work'))).kind = 'cancel' if kind == 'cancel' else 'reconcile'
        session.add(WorkerAttempt(tenant_id='tenant', attempt_id='original', run_id='run', operation='submit',
            first_work_id='original-work', first_fence=1, idempotency_token='a' * 64, input_hash=manifest_digest(run),
            started_at=NOW - timedelta(minutes=1), status='outcome_unknown'))
        await session.commit()
    async def reconcile(run, attempt, *_):
        assert attempt.attempt_id == 'original'
        return AdapterOutcome('accepted', native_job_ref=NATIVE,
                              observation=observation(run, source='rejected', work='unknown'))
    adapter = SimpleNamespace(reconcile_submit=AsyncMock(side_effect=reconcile),
        submit=AsyncMock(side_effect=AssertionError('Do not repeat the effect')),
        cancel=AsyncMock(side_effect=AssertionError('No native cancellation API')))
    worker = service(db, adapter)
    assert await worker.execute((await owed(db))[0])
    run = await current(db)
    assert adapter.reconcile_submit.await_count == int(kind != 'deadline')
    if kind == 'deadline':
        assert run.state == 'expired' and run.native_job_ref is None and run.provider_state == 'unknown'
        worker.authorize.assert_not_awaited()
    else:
        assert run.native_job_ref == NATIVE and run.provider_state == 'unknown'
        assert run.state == ('cancel_requested' if kind == 'cancel' else 'running')
        assert run.monitoring[FIELD]['state'] == 'rejected' and (await owed(db))[1].kind == 'poll'
    async with db() as session:
        attempts = (await session.scalars(select(WorkerAttempt))).all()
        assert len(attempts) == 1 and attempts[0].attempt_id == 'original'
        assert attempts[0].native_job_ref == run.native_job_ref
    await no_result(db)
