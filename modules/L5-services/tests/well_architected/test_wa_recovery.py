"""Late readback retains the original Start and ends at its authorized window."""

from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from l5_services.adapters.well_architected.generation import GenerationAdapter, prepare_generation
from l5_services.admission import reconcile_and_dispatch
from l5_services.models.attempt import WorkerAttempt
from l5_services.models.evidence import AssessmentResult
from l5_services.models.run import Run
from l5_services.models.work import Work
from l5_services.run_access import RunStore
from l5_services.well_architected_recovery import (
    RECOVERY_SECONDS, matches_original_attempt, readback_authority, recovery_deadline, request_recovery,
)
from l5_services.workers.execution import ExecutionService
from test_wa04 import NOW, PROFILE, SCOPE, _database


OWNER_SCOPE = {**SCOPE, "owner_id": "actor-example"}


def _manifest_hash(manifest):
    return sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@pytest.fixture
def original():
    run = SimpleNamespace(
        **SCOPE, run_id="run-original", service_id="well_architected", origin="adp_submitted",
        configuration_revision=1, binding_generation=1,
        input={"capability": "architecture_review"},
        admission={
            "scope": OWNER_SCOPE, "native_profile_ref": PROFILE, "profile_hash": "a" * 64,
            "generation_scope": {"pillars": ["SECURITY"]}, "generation_model_hash": "b" * 64,
            "generation_creator": "actor-example", "monitoring_policy": {"poll_grace_seconds": 300},
        },
        manifest={"run_id": "run-original", "scope": OWNER_SCOPE,
                  "archive": {"version": "source-version", "bytes": 16},
                  "provider_source_uri": "s3://fictional-wa-bucket/original.zip"},
        deadline_at=NOW + timedelta(hours=1), state="expired", provider_state="unknown",
        native_job_ref=None, monitoring={"state": "recovery_blocked"},
    )
    attempt = SimpleNamespace(
        tenant_id=run.tenant_id, run_id=run.run_id, attempt_id="attempt-original",
        operation="submit", status="outcome_unknown", started_at=NOW,
        input_hash=_manifest_hash(run.manifest), native_job_ref=None,
    )
    attempt.prepared_request = prepare_generation(run, attempt.attempt_id, now=NOW).to_record()
    return run, attempt


def _native(run, attempt):
    return {"tenant_id": run.tenant_id, "project_id": run.project_id,
            "profile_arn": PROFILE["record_id"], "generation_id": "original-generation",
            "name": attempt.prepared_request["name"]}


def test_renewed_consent_only_applies_to_bounded_original_reads(original):
    run, _ = original
    admitted = {"delegation_id": "expired-original", "delegation_version": 1}
    renewed = {"delegation_id": "renewed-readback", "delegation_version": 2}
    run.admission.update(admitted)
    now = run.deadline_at + timedelta(hours=2)
    run.monitoring = request_recovery(run, now)
    run.monitoring["well_architected_recovery"]["authorization"] = renewed
    assert readback_authority(run, "reconcile", now) == renewed
    assert readback_authority(run, "submit", now) == admitted
    assert readback_authority(run, "reconcile", now + timedelta(seconds=RECOVERY_SECONDS)) == admitted
    run.manifest["archive"]["version"] = "changed-source"
    assert readback_authority(run, "reconcile", now) == admitted


@pytest.mark.parametrize("status", ["prepared", "outcome_unknown", "accepted"])
def test_retained_attempt_allows_only_its_existing_start_identity(original, status):
    run, attempt = original
    attempt.status = status
    if status == "accepted":
        run.native_job_ref = attempt.native_job_ref = _native(run, attempt)
    assert matches_original_attempt(run, attempt)


@pytest.mark.parametrize("changed", [
    "missing", "failed", "operation", "attempt_id", "input_hash", "started_at", "manifest",
    "creator", "model_hash", "name", "created_after", "scope", "additional_context", "request_hash",
    "native_generation", "native_name", "native_profile", "unaccepted_native",
])
def test_recovery_rejects_a_changed_or_failed_original_attempt(original, changed):
    run, attempt = original
    if changed == "missing":
        attempt = None
    elif changed == "failed":
        attempt.status = "definitive_failure"
    elif changed == "operation":
        attempt.operation = "collect"
    elif changed == "attempt_id":
        attempt.attempt_id = "replacement-attempt"
    elif changed == "input_hash":
        attempt.input_hash = "f" * 64
    elif changed == "started_at":
        attempt.started_at += timedelta(seconds=1)
    elif changed == "manifest":
        run.manifest["archive"]["version"] = "replacement-version"
    elif changed in {"creator", "model_hash", "name", "request_hash"}:
        attempt.prepared_request[changed] = "replacement"
    elif changed == "created_after":
        attempt.prepared_request[changed] = (NOW + timedelta(seconds=1)).isoformat()
    elif changed == "scope":
        attempt.prepared_request[changed] = {"pillars": ["RESILIENCE"]}
    elif changed == "additional_context":
        attempt.prepared_request[changed] = {**attempt.prepared_request[changed], "s3VersionId": "replacement-version"}
    else:
        run.native_job_ref = _native(run, attempt)
        attempt.native_job_ref = deepcopy(run.native_job_ref)
        attempt.status = "accepted"
        if changed == "unaccepted_native":
            attempt.status = "outcome_unknown"
        elif changed == "native_generation":
            run.native_job_ref["generation_id"] = "replacement-generation"
        elif changed == "native_name":
            run.native_job_ref["name"] = attempt.native_job_ref["name"] = "replacement-name"
        else:
            run.native_job_ref["profile_arn"] = attempt.native_job_ref["profile_arn"] = PROFILE["record_id"] + "-other"
    assert not matches_original_attempt(run, attempt)


def test_manual_window_preserves_original_data_and_cannot_extend_itself(original):
    run, _ = original
    now = NOW + timedelta(hours=2)
    frozen = deepcopy((run.admission, run.manifest, run.deadline_at))
    assert recovery_deadline(run, "reconcile", now) is None
    run.monitoring = request_recovery(run, now)
    end = now + timedelta(seconds=RECOVERY_SECONDS)
    assert recovery_deadline(run, "reconcile", now) == end
    assert recovery_deadline(run, "reconcile", end - timedelta(microseconds=1)) == end
    assert recovery_deadline(run, "reconcile", end) is None
    assert (run.admission, run.manifest, run.deadline_at) == frozen
    assert run.monitoring["state"] == "recovery_blocked"


@pytest.mark.parametrize("changed", [
    "submit", "cancel", "poll_without_identity", "other_service", "other_capability", "other_state",
    "configuration", "binding", "profile", "manifest", "future_window", "oversized_window", "naive_window",
])
def test_manual_window_rejects_wrong_work_or_changed_pins(original, changed):
    run, _ = original
    now = NOW + timedelta(hours=2)
    run.monitoring = request_recovery(run, now)
    kind = "reconcile"
    if changed in {"submit", "cancel"}:
        kind = changed
    elif changed == "poll_without_identity":
        kind = "poll"
    elif changed == "other_service":
        run.service_id = "security"
    elif changed == "other_capability":
        run.input["capability"] = "other"
    elif changed == "other_state":
        run.state = "queued"
    elif changed == "configuration":
        run.configuration_revision += 1
    elif changed == "binding":
        run.binding_generation += 1
    elif changed == "profile":
        run.admission["native_profile_ref"] = {**PROFILE, "record_id": PROFILE["record_id"] + "-other"}
    elif changed == "manifest":
        run.manifest["archive"]["version"] = "replacement-version"
    else:
        window = run.monitoring["well_architected_recovery"]
        if changed == "future_window":
            window["requested_at"] = (now + timedelta(seconds=1)).isoformat()
        elif changed == "oversized_window":
            window["expires_at"] = (now + timedelta(seconds=RECOVERY_SECONDS + 1)).isoformat()
        else:
            window["requested_at"] = now.replace(tzinfo=None).isoformat()
    assert recovery_deadline(run, kind, now) is None


async def _late_worker(tmp_path, *, inventory=True):
    engine, sessions = await _database(tmp_path, admission_scope=OWNER_SCOPE)
    clock, published, calls = [NOW + timedelta(hours=2)], [], []
    async with sessions() as session:
        run = await session.get(Run, (SCOPE["tenant_id"], "run-example"))
        run.manifest = {**run.manifest, "scope": OWNER_SCOPE}
        run.state, run.provider_state = "expired", "unknown"
        run.monitoring = {"state": "recovery_blocked"}
        prepared = prepare_generation(run, "attempt-original", now=NOW)
        frozen_manifest = deepcopy(run.manifest)
        session.add(WorkerAttempt(
            tenant_id=run.tenant_id, run_id=run.run_id, attempt_id="attempt-original",
            operation="submit", status="outcome_unknown", started_at=NOW,
            input_hash=_manifest_hash(run.manifest), idempotency_token="a" * 64,
            first_work_id="work-example", first_fence=1, prepared_request=prepared.to_record(),
        ))
        work = await session.get(Work, (SCOPE["tenant_id"], "work-example"))
        work.completed_at = NOW + timedelta(seconds=1)
        await session.commit()

    class Provider:
        def start_agent_recommendation_generation(self, **request):
            pytest.fail("recovery must never submit native Start")

        def list_agent_recommendation_generations(self, **request):
            calls.append("inventory")
            assert request == {"profileArn": prepared.profile_arn, "recommendationType": "ARCHITECTURE"}
            return {"items": [{"id": "original-generation", "profileArn": prepared.profile_arn,
                               "name": prepared.name}] if inventory else []}

        def get_agent_recommendation_generation(self, **request):
            calls.append("generation")
            assert request == {"profileArn": prepared.profile_arn, "generationId": "original-generation"}
            return {"id": "original-generation", "profileArn": prepared.profile_arn, "name": prepared.name,
                    "createdAt": NOW, "createdBy": prepared.creator, "scope": prepared.scope,
                    "additionalContext": prepared.additional_context, "status": "COMPLETED"}

        def list_agent_recommendations(self, **request):
            calls.append("recommendations")
            assert request == {"profileArn": prepared.profile_arn, "maxResults": 1000}
            return {"items": []}

    class DelegatedSession:
        def client(self, service, *, config=None):
            assert service == "wellarchitected"
            return Provider()

    async def authorize(run, claim, operation):
        assert operation in {"reconcile", "observe", "collect"}
        assert recovery_deadline(run, claim.kind, clock[0]) is not None
        return DelegatedSession()

    async def publish(envelope, delay):
        assert delay == 0
        published.append(envelope)

    worker = ExecutionService(sessions, None, None, publish, authorize,
                              well_architected_adapter=GenerationAdapter(None), clock=lambda: clock[0])
    return SimpleNamespace(engine=engine, sessions=sessions, clock=clock, published=published,
                           calls=calls, worker=worker, publish=publish, prepared=prepared,
                           manifest=frozen_manifest)


def _store(session, actor="actor-example"):
    return RunStore(session, SCOPE["tenant_id"], SCOPE["product_id"], SCOPE["project_id"], "well_architected", actor)


async def _request_readback(selected, key="owner-readback-0001"):
    async with selected.sessions() as session:
        return await reconcile_and_dispatch(_store(session), selected.sessions, selected.publish,
                                            "run-example", "read original Start", key, now=selected.clock[0])


async def test_owner_recovery_collects_original_uncertain_start_without_resubmission(tmp_path):
    selected = await _late_worker(tmp_path)
    try:
        async with selected.sessions() as session:
            with pytest.raises(HTTPException) as denied:
                await _store(session, "other-owner").reconcile(
                    "run-example", "read original", "other-owner-0001", now=selected.clock[0])
            assert denied.value.status_code == 404
        receipt = await _request_readback(selected)
        assert len(selected.published) == 1
        assert (await _request_readback(selected))["revision"] == receipt["revision"]
        assert len(selected.published) == 1
        with pytest.raises(HTTPException) as pending:
            await _request_readback(selected, "owner-readback-0002")
        assert pending.value.status_code == 409
        for _ in range(3):
            assert await selected.worker.execute(selected.published.pop(0))
        assert not selected.published
        assert selected.calls == ["inventory", "generation", "generation", "recommendations"]
        async with selected.sessions() as session:
            run = await session.get(Run, (SCOPE["tenant_id"], "run-example"))
            attempt = (await session.scalars(select(WorkerAttempt))).one()
            result = (await session.scalars(select(AssessmentResult))).one()
            assert (run.state, run.provider_state) == ("expired", "completed")
            assert attempt.attempt_id == "attempt-original" and attempt.status == "accepted"
            assert attempt.prepared_request == selected.prepared.to_record()
            assert run.manifest == selected.manifest
            assert attempt.native_job_ref == run.native_job_ref == result.payload["native_job_ref"]
            assert run.native_job_ref["name"] == selected.prepared.name
            assert run.monitoring["state"] == "finished"
    finally:
        await selected.engine.dispose()


@pytest.mark.parametrize("expire_before", ["reconcile", "poll", "collect"])
async def test_expired_owner_window_stops_each_recovery_continuation_before_native_read(tmp_path, expire_before):
    selected = await _late_worker(tmp_path)
    try:
        await _request_readback(selected)
        for _ in range({"reconcile": 0, "poll": 1, "collect": 2}[expire_before]):
            assert await selected.worker.execute(selected.published.pop(0))
        previous_calls = list(selected.calls)
        selected.clock[0] += timedelta(seconds=RECOVERY_SECONDS)
        assert await selected.worker.execute(selected.published.pop(0))
        assert selected.calls == previous_calls and not selected.published
        async with selected.sessions() as session:
            run = await session.get(Run, (SCOPE["tenant_id"], "run-example"))
            attempt = (await session.scalars(select(WorkerAttempt))).one()
            assert run.state == "expired" and run.monitoring["state"] == "recovery_blocked"
            assert run.monitoring["last_poll_error"] == {"code": "recovery_window_exhausted"}
            assert run.manifest == selected.manifest
            assert attempt.attempt_id == "attempt-original"
            assert attempt.prepared_request == selected.prepared.to_record()
            assert not (await session.scalars(select(AssessmentResult))).all()
    finally:
        await selected.engine.dispose()


async def test_empty_inventory_keeps_original_start_uncertain_without_another_attempt(tmp_path):
    selected = await _late_worker(tmp_path, inventory=False)
    try:
        await _request_readback(selected)
        assert await selected.worker.execute(selected.published.pop(0))
        assert selected.calls == ["inventory"] and not selected.published
        async with selected.sessions() as session:
            run = await session.get(Run, (SCOPE["tenant_id"], "run-example"))
            attempt = (await session.scalars(select(WorkerAttempt))).one()
            assert (run.state, run.provider_state, run.native_job_ref) == ("expired", "unknown", None)
            assert run.monitoring["last_poll_error"] == {"code": "reconcile_unknown"}
            assert run.monitoring["state"] == "recovery_blocked"
            assert (attempt.attempt_id, attempt.status, attempt.reconcile_checks) == ("attempt-original", "outcome_unknown", 1)
            assert attempt.prepared_request == selected.prepared.to_record()
            assert run.manifest == selected.manifest
    finally:
        await selected.engine.dispose()
