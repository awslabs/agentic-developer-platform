"""Renew only unused native authority, preserving the original scan and history."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from l5_services.api.bindings import BindingStore
from l5_services.continuum_authority import epochs
from l5_services.models.preparation import AdmissionPreparation
from l5_services.models.receipt import RunReceipt
from l5_services.models.setup import BindingOperation, SetupWork
from sqlalchemy import select

from src import l5_security_rescan_authorization as renewal
from src.auth import l5_owner_delegation as native
from src.l5_integration import GatewayConfigurationBackend
from src.l5_security_continuation import enqueue
from src.l5_security_remediation_readiness import ensure_ready
from src.l5_security_remediation_rescan import Journal
from src.products.models import ProductOperation
from src.shared.models.audit import AuditLog
from src.shared.models.vault import CredentialServiceDelegation as Grant
from tests.products import test_continuum_verification_scope as existing

consent_fixture = existing.consent_fixture
l5_owner = existing.l5_owner
prepared_security = existing.prepared_security
verification = existing.verification


@pytest.fixture
async def pending(db_session, verification, l5_owner, monkeypatch):
    ex = verification
    product, project = ex.base.run.product_id, ex.base.run.project_id
    binding = ex.base.binding
    binding.provider_identity = {
        "account_id": ex.base.credential.scopes["account_id"],
        "role_arn": ex.base.credential.scopes["role_arn"],
        "region": "us-east-1",
    }
    binding.native_resource_ref = {**binding.connection_ref, "record_type": "security_space", "record_id": "example-space"}
    ex.version.settings = {**ex.version.settings, "continuum": {"integration_ref": {"record_id": "native"}}}
    ex.base.run.admission = {
        **ex.base.run.admission,
        "native_space_ref": deepcopy(binding.native_resource_ref),
        "provider_identity": deepcopy(binding.provider_identity),
    }
    receipt = deepcopy(ex.row.receipt)
    receipt.update(task_request={"persona": "agent-task-gpt-developer"}, delivery_mode="pull_request")
    workflow = receipt["rescan_workflow"]
    workflow["initial"]["desired_settings"] = deepcopy(ex.version.settings)
    workflow["configuration"] = {"revision": ex.version.revision, "hash": ex.version.hash}
    workflow["retired_consent"] = {"status": "no_active_parent"}
    ex.row.receipt = receipt
    await db_session.commit()
    backend = GatewayConfigurationBackend(db_session, l5_owner, publish=AsyncMock())
    # Provider source authority is covered by the reused ordinary owner fixture.
    backend.current = AsyncMock(return_value=(ex.configuration, ex.version))
    backend.get_run = AsyncMock(return_value=ex.base.run)
    store = BindingStore(db_session, l5_owner.org_id, product, project, "security")

    async def get_binding(*_):
        return await store.binding(binding.binding_id)

    async def get_operation(*args):
        return await store.operation(args[-1])

    backend.get_binding = AsyncMock(side_effect=get_binding)
    backend.get_binding_operation = AsyncMock(side_effect=get_operation)

    async def start(_p, _j, service, request, key, etag):
        authority = (await Journal(backend, ex.ref["result_id"], ex.ref["artifact_id"]).read())["readiness_delegation"]
        verified = {
            "configuration_id": ex.configuration.configuration_id,
            "configuration_revision": ex.version.revision,
            "scope": binding.scope,
            "connection_ref": binding.connection_ref,
            **binding.provider_identity,
            "authorization": {"actor_id": l5_owner.user_id, "delegation_id": authority["delegation_id"], "delegation_revision": 1},
        }
        return await store.control(request, key, etag, verified)

    backend.start_binding = AsyncMock(side_effect=start)
    journal = Journal(backend, ex.ref["result_id"], ex.ref["artifact_id"])
    await ensure_ready(backend, product, project, ex.plan, journal)
    saved = await journal.read()
    op = await db_session.get(BindingOperation, (l5_owner.org_id, saved["readiness_operation"]["operation_id"]))
    op.state = "succeeded"
    for work in (await db_session.scalars(select(SetupWork))).all():
        work.completed_at = datetime.now(UTC)
    binding.state, binding.gaps = "ready", []
    old = (datetime.now(UTC) - timedelta(minutes=20)).isoformat()
    binding.readiness = [
        {
            "kind": "code_review_source_registration",
            "observed_at": old,
            "registration": {"service_role": binding.provider_identity["role_arn"], "bucket": "example-source"},
        },
        {"kind": "continuum_integration", "observed_at": old, "selection": ex.version.settings["continuum"]},
    ]
    await db_session.commit()
    await journal.once("delegation", saved["readiness_delegation"])
    receipt = deepcopy(ex.row.receipt)
    receipt["continuation"] = await enqueue(backend, ex.base.run, ex.ref["result_id"], ex.ref["artifact_id"], receipt)
    ex.row.receipt = receipt
    job = await db_session.get(ProductOperation, (l5_owner.org_id, receipt["continuation"]["operation_id"]))
    job.state, job.retry_at = "waiting", datetime.now(UTC)
    await db_session.commit()
    grant = await db_session.get(Grant, saved["readiness_delegation"]["delegation_id"])
    ex.backend, ex.job, ex.grant, ex.product_id, ex.project_id = backend, job, grant, product, project
    ex.arguments = (backend, product, project, ex.ref["result_id"], ex.ref["artifact_id"])
    ex.path += f"/results/{ex.ref['result_id']}/continuum-patches/{ex.ref['artifact_id']}/rescan-authorization"
    return ex


async def accept(ex, key="explicit_renewal_test_0001"):
    preview = await renewal.preview(*ex.arguments)
    body = {"scope_digest": preview["scope_digest"], "expires_at": (datetime.now(UTC) + timedelta(hours=3)).isoformat()}
    etag = f'"{ex.version.hash}"'
    result = await renewal.renew(*ex.arguments, body, key, etag)
    return result, body, key, etag


async def test_preview_accept_retire_check_replay_preserves_inputs(pending, db_session):
    ex = pending
    before = deepcopy(ex.row.receipt)
    expiry, controller_deadline = ex.grant.expires_at, ex.job.expires_at
    result, body, key, etag = await accept(ex)
    assert result["scan_idempotency_key"] == ex.plan["idempotency_key"]
    assert ex.grant.revoked_at is None
    assert {k: v for k, v in ex.row.receipt["rescan_workflow"].items() if k != "authorization_renewals"} == before["rescan_workflow"]
    journal = Journal(ex.backend, ex.ref["result_id"], ex.ref["artifact_id"])
    await renewal.retire(ex.backend, ex.product_id, ex.project_id, journal)
    assert ex.grant.revision == 2 and ex.grant.expires_at.replace(tzinfo=UTC) == expiry.replace(tzinfo=UTC)
    assert ex.job.expires_at == controller_deadline
    value = await ensure_ready(ex.backend, ex.product_id, ex.project_id, ex.plan, journal)
    assert value["rescan_readiness"]["binding_generation"] == 3
    effective = await journal.read()
    assert effective["readiness_delegation_input"]["expires_at"] == body["expires_at"]
    assert effective["readiness_input"]["idempotency_key"] != before["rescan_workflow"]["readiness_input"]["idempotency_key"]
    assert effective["readiness_operation"]["operation_id"] != before["rescan_workflow"]["readiness_operation"]["operation_id"]
    ex.job.state = "complete"
    await db_session.commit()
    replay = await renewal.renew(*ex.arguments, body, key, etag)
    assert replay["request_hash"] == result["request_hash"]
    assert replay["sequence"] == 1
    assert len(epochs(ex.row.receipt["rescan_workflow"])) == 1
    assert ex.backend.start_binding.await_count == 2  # Original and one renewed check.
    assert {k: v for k, v in ex.row.receipt["rescan_workflow"].items() if k != "authorization_renewals"} == before["rescan_workflow"]


@pytest.mark.parametrize(
    "fault",
    ["child", "preparation", "run_receipt", "capture", "busy", "unknown", "other_setup", "setup_work", "generation", "grant_revision", "grant_scope"],
)
async def test_preview_refuses_shared_or_uncertain_authority(pending, db_session, fault):
    ex = pending
    if fault == "child":
        values = {col.name: deepcopy(getattr(ex.grant, col.name)) for col in Grant.__table__.columns}
        values.update(id=str(uuid4()), parent_delegation_id=ex.grant.id)
        db_session.add(Grant(**values))
    elif fault in {"preparation", "run_receipt"}:
        values = dict(
            tenant_id=ex.base.run.tenant_id,
            product_id=ex.product_id,
            project_id=ex.project_id,
            service_id="security",
            actor_id=ex.row.actor_id,
            operation="submit",
            idempotency_key=ex.plan["idempotency_key"],
            request_hash="a" * 64,
        )
        db_session.add(
            AdmissionPreparation(**values, verified={}, deadline_at=datetime.now(UTC))
            if fault == "preparation"
            else RunReceipt(**values, run_id=ex.base.run.run_id, expires_at=datetime.now(UTC))
        )
    elif fault == "capture":
        values = {col.name: deepcopy(getattr(ex.job, col.name)) for col in ProductOperation.__table__.columns}
        values.update(id=str(uuid4()), operation="captureL5Source", key_hash="b" * 64, request={"admission_key": ex.plan["idempotency_key"]})
        db_session.add(ProductOperation(**values))
    elif fault in {"busy", "unknown"}:
        ex.base.run.state = "running" if fault == "busy" else "outcome_unknown"
        ex.base.run.provider_state = "unknown"
    elif fault == "setup_work":
        for work in (await db_session.scalars(select(SetupWork))).all():
            work.completed_at = None
    elif fault == "other_setup":
        op = await db_session.get(BindingOperation, (ex.row.tenant_id, ex.row.receipt["rescan_workflow"]["readiness_operation"]["operation_id"]))
        op.state = "running"
    elif fault == "generation":
        ex.base.binding.generation += 1
    elif fault == "grant_revision":
        ex.grant.revoked_at = datetime.now(UTC)
        ex.grant.revision += 1
    else:
        ex.grant.operations = [*ex.grant.operations, "extra:operation"]
    await db_session.commit()
    with pytest.raises(HTTPException):
        await renewal.preview(*ex.arguments)
    assert "authorization_renewals" not in ex.row.receipt["rescan_workflow"]


@pytest.mark.parametrize("change", ["expired", "short", "too_long", "etag", "scope", "busy_controller", "controller_deadline"])
async def test_accept_requires_exact_scope_and_bounded_fixed_expiry(pending, db_session, change):
    ex = pending
    preview = await renewal.preview(*ex.arguments)
    body = {"scope_digest": preview["scope_digest"], "expires_at": (datetime.now(UTC) + timedelta(hours=3)).isoformat()}
    etag = f'"{ex.version.hash}"'
    if change in {"expired", "short", "too_long"}:
        body["expires_at"] = (datetime.now(UTC) + timedelta(seconds={"expired": -1, "short": 610, "too_long": 90000}[change])).isoformat()
    elif change == "etag":
        etag = '"wrong"'
    elif change == "scope":
        body["scope_digest"] = "0" * 64
    elif change == "busy_controller":
        ex.job.state, ex.job.lease_until, ex.job.lease_owner = "running", datetime.now(UTC) + timedelta(minutes=1), "test-worker"
    else:
        ex.job.expires_at = datetime.now(UTC) + timedelta(minutes=20)
    await db_session.commit()
    with pytest.raises(HTTPException):
        await renewal.renew(*ex.arguments, body, "explicit_renewal_test_0001", etag)
    assert ex.grant.revoked_at is None
    assert "authorization_renewals" not in ex.row.receipt["rescan_workflow"]


async def test_recovery_requires_exact_epoch_native_revocation_receipt(pending, db_session, monkeypatch):
    ex = pending
    await accept(ex)
    journal = Journal(ex.backend, ex.ref["result_id"], ex.ref["artifact_id"])
    ordinary = native.revoke_grant

    async def lost(*args, **kwargs):
        await ordinary(*args, **kwargs)
        raise TimeoutError("simulated lost CAS response")

    monkeypatch.setattr(native, "revoke_grant", lost)
    with pytest.raises(TimeoutError):
        await renewal.retire(ex.backend, ex.product_id, ex.project_id, journal)
    assert ex.grant.revoked_at is not None
    assert "renewal_retirement" not in (await journal.read())
    monkeypatch.setattr(native, "revoke_grant", AsyncMock(side_effect=AssertionError("No second revocation")))
    await renewal.retire(ex.backend, ex.product_id, ex.project_id, journal)
    saved = (await journal.read())["renewal_retirement"]
    assert saved["revision"] == 2
    audits = (await db_session.scalars(select(AuditLog).where(AuditLog.event_type == "l5_service_revoked"))).all()
    assert len(audits) == 1 and audits[0].id == saved["audit_id"]


async def test_independent_owner_revocation_cannot_become_renewal(pending):
    ex = pending
    await accept(ex)
    await native.revoke_grant(ex.backend, ex.product_id, ex.project_id, "security", ex.grant.id, '"1"')
    journal = Journal(ex.backend, ex.ref["result_id"], ex.ref["artifact_id"])
    with pytest.raises(HTTPException) as error:
        await renewal.retire(ex.backend, ex.product_id, ex.project_id, journal)
    assert error.value.detail["code"] == "remediation_authority_revocation_unconfirmed"
    assert "renewal_retirement" not in (await journal.read())
    assert ex.backend.start_binding.await_count == 1


async def test_stale_journal_cannot_write_previous_authority_into_new_epoch(pending):
    ex = pending
    stale = Journal(ex.backend, ex.ref["result_id"], ex.ref["artifact_id"])
    old = await stale.read()
    await accept(ex)
    with pytest.raises(HTTPException) as error:
        await stale.once("readiness_input", old["readiness_input"])
    assert error.value.detail["code"] == "remediation_authorization_changed"
    assert epochs(ex.row.receipt["rescan_workflow"])[0]["workflow"] == {}


@pytest.mark.parametrize(
    "body", [{}, {"scope_digest": "wrong", "expires_at": "no"}, {"scope_digest": "a" * 64, "expires_at": "2030-01-01T01:00:00", "extra": 1}]
)
async def test_native_endpoint_reports_invalid_owner_input(test_client, pending, body):
    response = await test_client.post(pending.path, json=body, headers={"Idempotency-Key": "explicit_renewal_test_0001", "If-Match": '"a"'})
    assert response.status_code == 422, response.text


async def test_preview_is_read_only_and_reports_current_exact_scope(pending, db_session):
    from sqlalchemy import event

    ex = pending
    statements = []
    before = deepcopy(ex.row.receipt)
    engine = db_session.bind.sync_engine

    def observe(_conn, _cursor, statement, _parameters, _context, _many):
        statements.append(statement.lstrip().split(None, 1)[0])

    event.listen(engine, "before_cursor_execute", observe)
    try:
        preview = await renewal.preview(*ex.arguments)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert set(statements) == {"SELECT"}
    assert ex.row.receipt == before and ex.grant.revoked_at is None
    assert preview["scope"]["retire_grant"]["delegation_id"] == ex.grant.id
    assert preview["scope"]["replacement_grant"]["scope"]["binding_generation"] == ex.base.binding.generation + 1
    assert preview["scan_deadline_seconds"] == 600 and preview["admission_margin_seconds"] == 900
    assert datetime.fromisoformat(preview["latest_expires_at"]) <= ex.job.expires_at.replace(tzinfo=UTC)


async def test_server_controller_owns_manual_rescan_advancement(pending):
    from src.l5_security_remediation_rescan import start

    with pytest.raises(HTTPException) as error:
        await start(*pending.arguments)
    assert error.value.detail["code"] == "remediation_continuation_owned"
    assert pending.backend.start_binding.await_count == 1


@pytest.mark.parametrize("field", ["expires_at", "scope_digest", "if_match"])
async def test_replay_cannot_reauthorize_changed_request(pending, field):
    ex = pending
    _, body, key, etag = await accept(ex)
    if field == "expires_at":
        body[field] = (datetime.now(UTC) + timedelta(hours=4)).isoformat()
    elif field == "scope_digest":
        body[field] = "0" * 64
    else:
        etag = '"wrong"'
    with pytest.raises(HTTPException) as error:
        await renewal.renew(*ex.arguments, body, key, etag)
    assert error.value.detail["code"] == "idempotency_conflict"
    assert len(epochs(ex.row.receipt["rescan_workflow"])) == 1


@pytest.mark.parametrize("field", ["initial", "configuration", "old_expiry", "epoch_expiry", "epoch_scope", "sequence", "previous", "run_input"])
async def test_authorization_history_rejects_mutation(pending, field):
    ex = pending
    await accept(ex)
    workflow = deepcopy(ex.row.receipt["rescan_workflow"])
    epoch = workflow["authorization_renewals"][0]
    if field in {"initial", "configuration"}:
        workflow[field]["unexpected"] = "changed"
    elif field == "old_expiry":
        workflow["readiness_delegation"]["expires_at"] = datetime.now(UTC).isoformat()
    elif field == "epoch_expiry":
        epoch["request"]["expires_at"] = datetime.now(UTC).isoformat()
    elif field == "epoch_scope":
        epoch["request"]["scope"]["scan_idempotency_key"] = "new-key"
    elif field == "sequence":
        epoch["sequence"] = 2
    elif field == "previous":
        epoch["previous_request_hash"] = "unrelated"
    else:
        workflow["run_input"] = {"sources": ["unrelated"]}
    with pytest.raises(HTTPException):
        epochs(workflow)


async def test_lost_new_grant_response_replays_exact_fixed_expiry_once(pending, monkeypatch, db_session):
    ex = pending
    _, body, _, _ = await accept(ex)
    journal = Journal(ex.backend, ex.ref["result_id"], ex.ref["artifact_id"])
    await renewal.retire(ex.backend, ex.product_id, ex.project_id, journal)
    ordinary = native.authorize

    async def lost(*args, **kwargs):
        await ordinary(*args, **kwargs)
        raise TimeoutError("simulated grant response loss")

    monkeypatch.setattr(native, "authorize", lost)
    with pytest.raises(TimeoutError):
        await ensure_ready(ex.backend, ex.product_id, ex.project_id, ex.plan, journal)
    saved = await journal.read()
    assert saved["readiness_delegation_input"]["expires_at"] == body["expires_at"]
    assert "readiness_delegation" not in saved
    grants = (await db_session.scalars(select(Grant).where(Grant.revoked_at.is_(None), Grant.parent_delegation_id.is_(None)))).all()
    assert len(grants) == 1
    monkeypatch.setattr(native, "authorize", ordinary)
    await ensure_ready(ex.backend, ex.product_id, ex.project_id, ex.plan, journal)
    assert (await journal.read())["readiness_delegation"]["delegation_id"] == grants[0].id
    assert ex.backend.start_binding.await_count == 2


@pytest.mark.parametrize("receipt_saved", [False, True])
async def test_expired_unstarted_grant_requires_new_explicit_epoch(pending, monkeypatch, db_session, receipt_saved):
    ex = pending
    await accept(ex)
    journal = Journal(ex.backend, ex.ref["result_id"], ex.ref["artifact_id"])
    await renewal.retire(ex.backend, ex.product_id, ex.project_id, journal)
    ordinary = native.authorize

    async def lost(*args, **kwargs):
        result = await ordinary(*args, **kwargs)
        if receipt_saved:
            await journal.once(
                "readiness_delegation",
                {"delegation_id": result["delegation_id"], "expires_at": result["expires_at"], "binding_generation": ex.base.binding.generation + 1},
            )
        raise TimeoutError("lost reply before check admission")

    monkeypatch.setattr(native, "authorize", lost)
    with pytest.raises(TimeoutError):
        await ensure_ready(ex.backend, ex.product_id, ex.project_id, ex.plan, journal)
    grants = (await db_session.scalars(select(Grant).where(Grant.revoked_at.is_(None)))).all()
    assert len(grants) == 1
    unstarted = grants[0]
    expiry = unstarted.expires_at
    assert unstarted.binding_generation == ex.base.binding.generation + 1
    before = deepcopy(ex.row.receipt)
    future = expiry.replace(tzinfo=UTC) + timedelta(minutes=1)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return future.astimezone(tz)

    monkeypatch.setattr(renewal, "datetime", Later)
    value = await renewal.preview(*ex.arguments)
    assert value["scope"]["retire_grant"]["delegation_id"] == unstarted.id
    assert ex.row.receipt == before  # No reconstructed journal receipt.
    body = {"scope_digest": value["scope_digest"], "expires_at": (future + timedelta(hours=3)).isoformat()}
    accepted = await renewal.renew(*ex.arguments, body, "explicit_renewal_test_0002", f'"{ex.version.hash}"')
    assert accepted["sequence"] == 2
    assert unstarted.expires_at == expiry and unstarted.revoked_at is None
    assert ex.backend.start_binding.await_count == 1
    assert ex.row.receipt["rescan_workflow"]["authorization_renewals"][0] == before["rescan_workflow"]["authorization_renewals"][0]
    # Exact native authorization evidence is mandatory even with no response.
    audit = await db_session.scalar(select(AuditLog).where(AuditLog.details["delegation_id"].as_string() == unstarted.id))
    audit.details = {**audit.details, "request_hash": "unrelated"}
    await db_session.commit()
    with pytest.raises(HTTPException) as error:
        await renewal.prior_grant(
            ex.backend,
            ex.product_id,
            ex.project_id,
            ex.plan,
            renewal.effective_workflow(before["rescan_workflow"]),
        )
    assert error.value.detail["code"] == "remediation_authority_unconfirmed"


async def test_another_controllers_context_does_not_own_this_scan(pending, monkeypatch):
    from types import SimpleNamespace

    from src import l5_continuation_context
    from src.l5_security_remediation_rescan import start

    monkeypatch.setattr(l5_continuation_context, "fence", AsyncMock(return_value=SimpleNamespace(id="another-controller")))
    with pytest.raises(HTTPException) as error:
        await start(*pending.arguments)
    assert error.value.detail["code"] == "remediation_continuation_owned"
    assert pending.backend.start_binding.await_count == 1


async def test_renewed_workflow_submits_original_scan_key_and_recovers_it(pending, db_session, monkeypatch):
    from l5_services.models.run import Run

    from src import l5_security_continuum_verification as detached

    ex = pending
    await accept(ex)
    journal = Journal(ex.backend, ex.ref["result_id"], ex.ref["artifact_id"])
    await renewal.retire(ex.backend, ex.product_id, ex.project_id, journal)
    await ensure_ready(ex.backend, ex.product_id, ex.project_id, ex.plan, journal)
    current = await journal.read()
    operation = await db_session.get(BindingOperation, (ex.row.tenant_id, current["readiness_operation"]["operation_id"]))
    operation.state = "succeeded"
    ex.base.binding.state = "ready"
    ex.base.binding.readiness = [{**item, "observed_at": datetime.now(UTC).isoformat()} for item in ex.base.binding.readiness]
    await db_session.commit()
    ex.backend.result_store = AsyncMock(return_value=object())
    observed = AsyncMock(return_value={"state": "rescan_pending"})
    monkeypatch.setattr(detached, "inspect", observed)

    async def submit(_product, _project, _service, request, key):
        assert key == ex.plan["idempotency_key"]
        assert request["sources"] == [ex.candidate]
        values = {column.name: deepcopy(getattr(ex.base.run, column.name)) for column in Run.__table__.columns}
        values.update(
            run_id=str(uuid4()), input=deepcopy(request), state="accepted", native_job_ref=None, binding_generation=ex.base.binding.generation
        )
        run = Run(**values)
        db_session.add(run)
        db_session.add(
            RunReceipt(
                tenant_id=ex.row.tenant_id,
                product_id=ex.product_id,
                project_id=ex.project_id,
                service_id="security",
                actor_id=ex.row.actor_id,
                operation="submit",
                idempotency_key=key,
                request_hash="a" * 64,
                run_id=run.run_id,
                expires_at=run.deadline_at,
            )
        )
        await db_session.commit()
        return run

    async def get_run(*args):
        return await db_session.get(Run, (ex.row.tenant_id, args[-1]))

    ex.backend.submit = AsyncMock(side_effect=submit)
    ex.backend.get_run = AsyncMock(side_effect=get_run)
    for _ in range(2):
        await detached.start(
            ex.backend, ex.product_id, ex.project_id, ex.ref["result_id"], ex.ref["artifact_id"], ex.row.receipt, ex.base.run, journal
        )
    ex.backend.submit.assert_awaited_once()
    assert len(epochs(ex.row.receipt["rescan_workflow"])) == 1
    assert ex.row.receipt["rescan_workflow"]["run_input"] == epochs(ex.row.receipt["rescan_workflow"])[0]["request"]["scope"]["run_input"]
