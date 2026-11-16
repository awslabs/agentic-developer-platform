"""Exact candidate authority preserves the Product pin and all ordinary guards."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from l5_services.admission import persist_admission
from l5_services.models.binding import Binding
from l5_services.models.configuration import Configuration
from l5_services.models.run import Run
from l5_services.models.security_remediation import SecurityRemediation
from l5_services.models.work import Work

from src.auth import l5_continuum_scope as scope
from src.auth.l5_delegation import issue_l5_work_delegation
from src.auth.l5_execution_scope import current_execution_scope
from src.auth.l5_security_admission import require_current_security_admission
from src.l5_security_remediation_rescan import Journal
from src.products.models import ProductOperation, ProductSourceBinding, Project
from src.products.source_routes import service_visible_bindings, source_ref_authorized
from src.shared.identity.product_scope import current_l5_parent
from src.shared.models.vault import CredentialServiceDelegation
from tests.products import test_l5_security_admission_fence as existing

consent_fixture = existing.consent_fixture
l5_owner = existing.l5_owner
prepared_security = existing.prepared_security


@pytest.fixture
async def verification(db_session, prepared_security, consent_fixture, l5_owner):
    base = prepared_security
    configuration, version = consent_fixture["configurations"]["security"]
    original = deepcopy(base.run.input["sources"][0])
    candidate = {**original, "record_revision": "b" * 40}
    limits = {
        "deadline_seconds": 600,
        "max_provider_attempts": 1,
        "max_polls": 10,
        "concurrency": 1,
        "max_cost": "1.00",
        "currency": "USD",
        "policy_ref": {**original, "record_type": "policy"},
    }
    version.settings = {**version.settings, "capabilities": ["vulnerability_remediation"], "exclusions": ["excluded"], "limits": limits}
    base.parent.revoked_at = base.grant.revoked_at = datetime.now(UTC)
    project = await db_session.get(Project, (l5_owner.org_id, base.run.project_id))
    project.configuration = {"basic": {"repositories": [{**original, "record_type": "repository"}]}}
    base.run.input = {"capability": "vulnerability_remediation", "sources": [original]}
    base.run.admission = {
        **base.run.admission,
        "exclusions": ["excluded"],
        "continuum": {"integration_ref": {"record_id": "native"}},
        "limits": limits,
        "configuration_hash": version.hash,
    }
    base.run.state = "succeeded"
    db_session.add(base.run)
    result_id, artifact_id = str(uuid4()), "patch"
    task_id = "tsk_" + str(uuid4())
    plan = {
        "schema_version": "1.0",
        "task_id": task_id,
        "source_run_id": base.run.run_id,
        "source_result_id": result_id,
        "artifact_id": artifact_id,
        "source_ref": candidate,
        "binding_id": base.binding.binding_id,
        "original_configuration_revision": 1,
        "idempotency_key": str(uuid4()),
        "max_scans": 1,
        "publication": {"head_revision": candidate["record_revision"], "validation_status": "passed", "provider": "github"},
    }
    ref = scope.selector(result_id, artifact_id, None, plan)
    initial = {
        "configuration_id": configuration.configuration_id,
        "configuration_revision": 1,
        "configuration_hash": version.hash,
        "source_binding_id": base.source_binding.id,
        "source_binding_generation": base.source_binding.generation,
        "plan_sha256": scope.digest(plan),
        "desired_settings": deepcopy(version.settings),
    }
    selected = scope.selection(initial, plan, original, ref)
    initial[scope.CONSENT] = selected
    row = SecurityRemediation(
        tenant_id=l5_owner.org_id,
        result_id=result_id,
        artifact_id=artifact_id,
        actor_id=l5_owner.user_id,
        receipt={
            "task_id": task_id,
            "auto_rescan": True,
            "rescan_plan": plan,
            "publication": plan["publication"],
            "task_observation": {"state": "completed", "completion_receipt": "native-proof", "validated_commit": candidate["record_revision"]},
            "rescan_workflow": {"schema_version": "1.0", "mode": scope.MODE, "initial": initial},
        },
        updated_at=datetime.now(UTC),
    )
    db_session.add(row)
    await db_session.commit()
    return SimpleNamespace(
        base=base,
        configuration=configuration,
        version=version,
        original=original,
        candidate=candidate,
        plan=plan,
        ref=ref,
        selected=selected,
        row=row,
        path=consent_fixture["path"] + "/security",
        project=project,
    )


async def authorize(client, ex, *, control=False):
    body = {"binding_id": ex.base.binding.binding_id, "for_control": control, scope.CONSENT: ex.ref}
    preview = await client.post(ex.path + "/delegation-scope", json=body)
    assert preview.status_code == 200, preview.text
    response = await client.post(
        ex.path + "/delegations",
        json={**body, "scope_digest": preview.json()["scope_digest"], "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat()},
        headers={"If-Match": preview.headers["etag"], "Idempotency-Key": "continuum_exact_consent_0001"},
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
async def phase_verification(db_session, verification, l5_owner):
    from src import l5_security_publication as phase
    from src.agentauth import task_publication_continuation as core
    from src.agentauth.task_repository_publication import task_publication_branch
    from src.l5_continuation_context import intent

    ex = verification
    saved = deepcopy(ex.row.receipt)
    task_id = saved["task_id"]
    operation_id = phase.identifier(l5_owner.org_id, task_id)
    plan = {
        "schema": core.PLAN,
        "source_task_id": task_id,
        "scope": {"tenant": l5_owner.org_id, "canonical_principal": "human:" + l5_owner.user_id},
        "product_id": ex.base.run.product_id,
        "project_id": ex.base.run.project_id,
        "audit_snapshot": "a" * 64,
        "manifest_sha256": "b" * 64,
        "requirements": ["all-original-criteria"],
        "validation_receipts": [{"check": "regression", "commit": "c" * 40}],
        "frozen": {"binding": {"path_prefixes": ["selected/"]}},
        "manifest": {
            "repository": "tenant/repository",
            "repository_id": ex.original["record_id"],
            "source_revision": ex.original["record_revision"],
            "local_head": "c" * 40,
            "tree": "d" * 40,
        },
    }
    publication = {
        "schema_version": "1.0",
        "task_id": task_id,
        "provider": "github",
        "repository_id": ex.original["record_id"],
        "source_revision": ex.original["record_revision"],
        "local_head": "c" * 40,
        "tree": "d" * 40,
        "provider_head": ex.candidate["record_revision"],
        "provider_tree": "e" * 40,
        "state": "open",
        "draft": False,
        "publication_operation_id": operation_id,
        "branch": task_publication_branch(task_id, operation_id),
        "number": 42,
        "url": "https://github.com/tenant/repository/pull/42",
    }
    completion = core._receipt(plan, operation_id, publication)
    observed = core.completion_evidence(plan=plan, operation_id=operation_id, receipt=completion)["observed"]
    saved.update(
        task_request={"persona": "agent-task-gpt-developer"},
        delivery_mode="auto_merge",
        publication_phase={"operation_id": operation_id},
        task_observation={**observed, "error": {"code": "task_failed"}},
        publication=deepcopy(observed["publication"]),
    )
    ex.plan = {**ex.plan, "publication": deepcopy(saved["publication"])}
    ex.ref = scope.selector(ex.ref["result_id"], ex.ref["artifact_id"], None, ex.plan)
    initial = saved["rescan_workflow"]["initial"]
    initial["plan_sha256"] = scope.digest(ex.plan)
    ex.selected = scope.selection(initial, ex.plan, ex.original, ex.ref)
    initial[scope.CONSENT] = ex.selected
    saved["rescan_plan"] = ex.plan
    ex.row.receipt = saved
    request = {
        "plan": plan,
        "run_id": ex.base.run.run_id,
        "configuration_id": ex.configuration.configuration_id,
        "task_request_sha256": phase.digest(saved["task_request"]),
        "intent_sha256": phase.digest(intent(saved)),
        "result_id": ex.ref["result_id"],
        "artifact_id": ex.ref["artifact_id"],
        "attempt_id": None,
    }
    now = datetime.now(UTC)
    ex.phase = ProductOperation(
        tenant_id=l5_owner.org_id,
        id=operation_id,
        actor_id=l5_owner.user_id,
        product_id=ex.base.run.product_id,
        project_id=ex.base.run.project_id,
        operation=phase.OPERATION,
        key_hash=phase.digest([l5_owner.org_id, task_id]),
        request_hash=phase.digest(request),
        request=request,
        state="confirmed",
        receipt={"attempted": True, "completion": completion},
        created_at=now,
        updated_at=now,
        completed_at=now,
        expires_at=now + timedelta(hours=1),
    )
    db_session.add(ex.phase)
    await db_session.commit()
    return ex


@pytest.mark.parametrize(
    "change",
    [
        None,
        "missing-operation",
        "unknown-operation",
        "wrong-owner",
        "changed-request",
        "other-attempt",
        "changed-intent",
        "missing-completion",
        "forged-completion",
        "stale-observation",
        "missing-phase-proof",
        "wrong-phase",
        "changed-head",
        "changed-publication",
    ],
)
async def test_candidate_scope_requires_exact_confirmed_publication_phase(db_session, phase_verification, l5_owner, change):
    from src import l5_security_publication as phase

    ex = phase_verification
    saved = deepcopy(ex.row.receipt)
    operation_receipt = deepcopy(ex.phase.receipt)
    if change == "missing-operation":
        await db_session.delete(ex.phase)
    elif change == "unknown-operation":
        ex.phase.state = "unknown"
    elif change == "wrong-owner":
        ex.phase.actor_id = "other-owner"
    elif change == "changed-request":
        ex.phase.request = {**ex.phase.request, "task_request_sha256": "0" * 64}
    elif change == "other-attempt":
        ex.phase.request = {**ex.phase.request, "attempt_id": str(uuid4())}
        ex.phase.request_hash = phase.digest(ex.phase.request)
    elif change == "changed-intent":
        saved["delivery_mode"] = "pull_request"
    elif change == "missing-completion":
        operation_receipt.pop("completion")
    elif change == "forged-completion":
        operation_receipt["completion"]["validation_receipts_sha256"] = "0" * 64
    elif change == "stale-observation":
        saved["task_observation"]["phase_completion_receipt"] = "0" * 64
    elif change == "missing-phase-proof":
        saved["task_observation"].pop("phase_completion_receipt")
    elif change == "wrong-phase":
        saved["task_observation"]["publication_operation_id"] = str(uuid4())
    elif change == "changed-head":
        saved["task_observation"]["validated_commit"] = "f" * 40
    elif change == "changed-publication":
        saved["task_observation"]["publication"]["number"] = 43
    ex.row.receipt, ex.phase.receipt = saved, operation_receipt
    await db_session.commit()
    arguments = {
        "tenant_id": l5_owner.org_id,
        "product_id": ex.base.run.product_id,
        "project_id": ex.base.run.project_id,
        "owner_id": l5_owner.user_id,
        "ref": ex.ref,
    }
    if change is None:
        assert await scope.resolve(db_session, **arguments) == ex.selected
        assert ex.row.receipt["task_observation"]["state"] == "failed"
    else:
        with pytest.raises(HTTPException) as rejected:
            await scope.resolve(db_session, **arguments)
        assert rejected.value.detail["code"] == "continuum_verification_scope_changed"


@pytest.mark.parametrize("change", [False, True])
async def test_phase_candidate_native_admission_rechecks_confirmed_operation(
    test_client, db_session, db_session_factory, phase_verification, l5_owner, change
):
    ex = phase_verification
    parent, grant, run, receipt, work = await candidate_admission(db_session, test_client, ex, l5_owner)
    if change:
        async with db_session_factory() as writer:
            operation = await writer.get(ProductOperation, (l5_owner.org_id, ex.phase.id))
            operation.state = "unknown"
            await writer.commit()
        with pytest.raises(HTTPException) as rejected:
            await persist_admission(db_session, run, receipt, work, admission_guard=require_current_security_admission)
        assert rejected.value.detail["code"] == "security_admission_authority_changed"
        assert await existing.admission_counts(db_session_factory) == [1, 0, 0]
    else:
        await persist_admission(db_session, run, receipt, work, admission_guard=require_current_security_admission)
        assert await existing.admission_counts(db_session_factory) == [2, 1, 1]
        assert await current_execution_scope(db_session, parent)
        assert await current_l5_parent(db_session, grant)


async def child(db, client, ex, actor):
    saved = await authorize(client, ex)
    parent = await db.get(CredentialServiceDelegation, saved["delegation_id"])
    grant = await issue_l5_work_delegation(
        db,
        actor,
        parent,
        ex.base.credential,
        ex.base.binding,
        ex.version.settings["connection_ref"],
        [ex.candidate],
        "vulnerability_remediation",
        600,
        "submit",
        ex.plan["idempotency_key"],
        continuum_occurrence=scope.proof(ex.selected, parent.id, ex.plan["idempotency_key"]),
    )
    await db.commit()
    return parent, grant


@pytest.mark.parametrize("control", [False, True])
async def test_exact_owner_preview_keeps_original_source_and_requested_generation(test_client, db_session, verification, control):
    ex = verification
    before = deepcopy(ex.project.configuration)
    saved = await authorize(test_client, ex, control=control)
    assert saved["sources"][-1] == ex.original
    assert saved["binding_generation"] == ex.base.binding.generation + int(control)
    assert saved["execution_scope"][scope.CONSENT] == ex.selected
    assert ex.project.configuration == before


async def test_child_has_only_exact_candidate_and_current_parent_without_repin(test_client, db_session, verification, l5_owner):
    ex = verification
    before = (
        deepcopy(ex.project.configuration),
        deepcopy(ex.version.settings),
        deepcopy(ex.base.source_binding.observed),
        ex.base.source_binding.generation,
    )
    parent, grant = await child(db_session, test_client, ex, l5_owner)
    assert await current_execution_scope(db_session, grant)
    assert await current_l5_parent(db_session, grant)
    visible = await service_visible_bindings(db_session, grant)
    assert ex.base.source_binding in visible
    assert source_ref_authorized(grant, ex.base.source_binding, ex.candidate)
    assert not source_ref_authorized(grant, ex.base.source_binding, ex.original)
    assert not source_ref_authorized(parent, ex.base.source_binding, ex.candidate)
    assert before == (ex.project.configuration, ex.version.settings, ex.base.source_binding.observed, ex.base.source_binding.generation)


@pytest.mark.parametrize(
    "fault",
    [
        "missing-occurrence",
        "proof-digest",
        "wrong-key",
        "other-service",
        "candidate-sha",
        "original-generation",
        "original-revision",
        "publication",
        "owner",
        "superseded-plan",
    ],
)
async def test_forged_or_changed_candidate_authority_fails_at_current_boundary(test_client, db_session, verification, l5_owner, fault):
    ex = verification
    _, grant = await child(db_session, test_client, ex, l5_owner)
    if fault == "missing-occurrence":
        value = deepcopy(grant.execution_scope)
        value.pop(scope.OCCURRENCE)
        grant.execution_scope = value
    elif fault in {"proof-digest", "wrong-key"}:
        value = deepcopy(grant.execution_scope)
        value[scope.OCCURRENCE]["selection_sha256" if fault == "proof-digest" else "idempotency_key"] = "0" * 64
        grant.execution_scope = value
    elif fault == "other-service":
        grant.service_id = "aws-transform-agent"
    elif fault == "candidate-sha":
        grant.sources = [grant.sources[0], {**ex.candidate, "record_revision": "c" * 40}]
    elif fault == "original-generation":
        ex.base.source_binding.generation += 1
    elif fault == "original-revision":
        ex.base.source_binding.observed = {"source_revision": "c" * 40}
    elif fault == "owner":
        ex.row.actor_id = "other"
    else:
        value = deepcopy(ex.row.receipt)
        if fault == "publication":
            value["publication"]["head_revision"] = "c" * 40
        else:
            value["rescan_plan"]["max_scans"] = 2
        ex.row.receipt = value
    await db_session.commit()
    assert not await current_execution_scope(db_session, grant)
    assert not await current_l5_parent(db_session, grant)


async def test_plain_security_grant_cannot_request_candidate(test_client, db_session, verification, l5_owner):
    ex = verification
    saved = await authorize(test_client, ex)
    parent = await db_session.get(CredentialServiceDelegation, saved["delegation_id"])
    with pytest.raises(HTTPException):
        await issue_l5_work_delegation(
            db_session,
            l5_owner,
            parent,
            ex.base.credential,
            ex.base.binding,
            ex.version.settings["connection_ref"],
            [ex.candidate],
            "vulnerability_remediation",
            600,
            "submit",
            ex.plan["idempotency_key"],
        )


async def test_same_root_key_reuses_child_and_different_key_is_denied(test_client, db_session, verification, l5_owner):
    ex = verification
    parent, grant = await child(db_session, test_client, ex, l5_owner)
    again = await issue_l5_work_delegation(
        db_session,
        l5_owner,
        parent,
        ex.base.credential,
        ex.base.binding,
        ex.version.settings["connection_ref"],
        [ex.candidate],
        "vulnerability_remediation",
        600,
        "submit",
        ex.plan["idempotency_key"],
        continuum_occurrence=scope.proof(ex.selected, parent.id, ex.plan["idempotency_key"]),
    )
    assert again.id == grant.id
    with pytest.raises(HTTPException):
        await issue_l5_work_delegation(
            db_session,
            l5_owner,
            parent,
            ex.base.credential,
            ex.base.binding,
            ex.version.settings["connection_ref"],
            [ex.candidate],
            "vulnerability_remediation",
            600,
            "submit",
            "another_scan_key",
            continuum_occurrence=scope.proof(ex.selected, parent.id, ex.plan["idempotency_key"]),
        )


async def test_workflow_mode_never_relabels_old_source_effects(db_session, verification, l5_owner):
    ex = verification
    legacy = {"schema_version": "1.0", "source": {"operation_id": "unknown-source-effect"}}
    ex.row.receipt = {**ex.row.receipt, "rescan_workflow": legacy}
    await db_session.commit()
    journal = Journal(SimpleNamespace(db=db_session, actor=l5_owner), ex.ref["result_id"], ex.ref["artifact_id"])
    assert await journal.mode() is None
    assert await journal.read() == legacy


async def test_new_workflow_mode_is_durably_selected_once(db_session, verification, l5_owner):
    ex = verification
    value = deepcopy(ex.row.receipt)
    value.pop("rescan_workflow")
    ex.row.receipt = value
    await db_session.commit()
    journal = Journal(SimpleNamespace(db=db_session, actor=l5_owner), ex.ref["result_id"], ex.ref["artifact_id"])
    assert await journal.mode() == scope.MODE
    assert await journal.mode() == scope.MODE
    assert await journal.read() == {"schema_version": "1.0", "mode": scope.MODE}


@pytest.mark.parametrize("effect", ["candidate_run_id", "candidate_result_id", "candidate_run_state", "verified_revision", "merge", "merge_workflow"])
async def test_legacy_candidate_effect_without_workflow_is_never_relabelled(db_session, verification, l5_owner, effect):
    ex = verification
    receipt = deepcopy(ex.row.receipt)
    receipt.pop("rescan_workflow")
    receipt[effect] = "retained-effect" if effect not in {"merge", "merge_workflow"} else {"attempted": True}
    ex.row.receipt = deepcopy(receipt)
    await db_session.commit()
    journal = Journal(SimpleNamespace(db=db_session, actor=l5_owner), ex.ref["result_id"], ex.ref["artifact_id"])
    assert await journal.mode() is None
    assert ex.row.receipt == receipt


async def candidate_admission(db, client, ex, actor):
    parent, grant = await child(db, client, ex, actor)
    original = ex.base.run
    run = Run(
        tenant_id=original.tenant_id,
        run_id=str(uuid4()),
        product_id=original.product_id,
        project_id=original.project_id,
        service_id="security",
        configuration_id=original.configuration_id,
        configuration_revision=original.configuration_revision,
        binding_id=original.binding_id,
        binding_generation=original.binding_generation,
        trigger_id="manual",
        input={"capability": "vulnerability_remediation", "sources": [deepcopy(ex.candidate)], scope.CONSENT: deepcopy(ex.ref)},
        admission={
            **deepcopy(original.admission),
            "delegation_id": grant.id,
            "delegation_version": grant.revision,
            scope.CONSENT: deepcopy(ex.selected),
        },
        deadline_at=datetime.now(UTC) + timedelta(seconds=300),
    )
    receipt, work = ex.base.receipt, ex.base.work
    receipt.run_id, receipt.idempotency_key, receipt.expires_at = run.run_id, ex.plan["idempotency_key"], run.deadline_at
    work.run_id = run.run_id
    return parent, grant, run, receipt, work


@pytest.mark.parametrize(
    "change",
    [
        None,
        "parent",
        "source-generation",
        "source-revision",
        "configuration",
        "owner",
        "binding",
        "task-proof",
        "plan",
        "selector",
        "admission-proof",
        "exclusions",
    ],
)
async def test_candidate_final_admission_rechecks_current_authority_atomically(
    test_client, db_session, db_session_factory, verification, l5_owner, change
):
    ex = verification
    parent, grant, run, receipt, work = await candidate_admission(db_session, test_client, ex, l5_owner)
    if change in {"selector", "admission-proof", "exclusions"}:
        if change == "selector":
            run.input[scope.CONSENT]["plan_sha256"] = "0" * 64
        elif change == "admission-proof":
            run.admission[scope.CONSENT]["plan"]["max_scans"] = 2
        else:
            run.admission["exclusions"] = ["**"]
    elif change is not None:
        # Independent current state changes after candidate capture/preparation.
        async with db_session_factory() as writer:
            if change == "parent":
                row = await writer.get(CredentialServiceDelegation, parent.id)
                row.revoked_at = datetime.now(UTC)
            elif change.startswith("source-"):
                row = await writer.get(ProductSourceBinding, (run.tenant_id, ex.base.source_binding.id))
                if change == "source-generation":
                    row.generation += 1
                else:
                    row.observed = {"source_revision": "c" * 40}
            elif change in {"configuration", "owner"}:
                row = await writer.get(Configuration, (run.tenant_id, run.configuration_id))
                if change == "configuration":
                    row.current_revision += 1
                else:
                    row.owner_id = "other-owner"
            elif change == "binding":
                row = await writer.get(Binding, (run.tenant_id, run.binding_id))
                row.generation += 1
            else:
                row = await writer.get(SecurityRemediation, (run.tenant_id, ex.ref["result_id"], ex.ref["artifact_id"]))
                changed = deepcopy(row.receipt)
                if change == "task-proof":
                    changed["task_observation"].pop("completion_receipt")
                else:
                    changed["rescan_plan"]["max_scans"] = 2
                row.receipt = changed
            await writer.commit()
    if change is None:
        await persist_admission(db_session, run, receipt, work, admission_guard=require_current_security_admission)
        assert await existing.admission_counts(db_session_factory) == [2, 1, 1]
        assert ex.base.source_binding.generation == ex.selected["source_binding_generation"]
    else:
        with pytest.raises(HTTPException) as rejected:
            await persist_admission(db_session, run, receipt, work, admission_guard=require_current_security_admission)
        assert rejected.value.detail["code"] == "security_admission_authority_changed"
        assert await existing.admission_counts(db_session_factory) == [1, 0, 0]


async def test_detached_start_preserves_effective_transform_grant_and_unknown_work(
    test_client, db_session, verification, consent_fixture, l5_owner, monkeypatch
):
    from l5_services import security_remediation

    from src import l5_security_continuum_verification as detached
    from src import l5_security_remediation_rescan as flow
    from src.l5_integration import GatewayConfigurationBackend
    from src.products.models import Product
    from tests.products.test_l5_owner_delegation import request_grant

    ex = verification
    tf_config, tf_version = consent_fixture["configurations"]["transform"]
    tf_version.settings = {**tf_version.settings, "source_refs": [deepcopy(ex.original)]}
    await db_session.commit()
    response, *_ = await request_grant(test_client, consent_fixture["path"] + "/transform")
    assert response.status_code == 200, response.text
    tf_parent = await db_session.get(CredentialServiceDelegation, response.json()["delegation_id"])
    assert await current_execution_scope(db_session, tf_parent)
    unknown = Run(
        tenant_id=l5_owner.org_id,
        run_id=str(uuid4()),
        product_id=ex.base.run.product_id,
        project_id=ex.base.run.project_id,
        service_id="transform",
        configuration_id=tf_config.configuration_id,
        configuration_revision=1,
        binding_id="transform-binding",
        binding_generation=1,
        trigger_id="manual",
        input={"sources": [deepcopy(ex.original)]},
        admission={"delegation_id": tf_parent.id},
        state="outcome_unknown",
        provider_state="unknown",
        native_job_ref={"record_id": "unsettled-transform"},
        deadline_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    work = Work(
        tenant_id=l5_owner.org_id, work_id=str(uuid4()), run_id=unknown.run_id, kind="execute", generation=1, step=0, due_at=datetime.now(UTC)
    )
    db_session.add_all([unknown, work])
    await db_session.commit()
    product = await db_session.get(Product, (l5_owner.org_id, ex.base.run.product_id))
    protected = [product, ex.project, ex.base.source_binding, ex.configuration, ex.version, tf_config, tf_version, tf_parent, unknown, work]

    def snapshot(row):
        def normalize(value):
            return value.replace(tzinfo=UTC).isoformat() if isinstance(value, datetime) else deepcopy(value)

        return {column.name: normalize(getattr(row, column.name)) for column in row.__table__.columns}

    before = [snapshot(row) for row in protected]
    backend = GatewayConfigurationBackend(db_session, l5_owner, publish=AsyncMock())
    backend.current = AsyncMock(return_value=(ex.configuration, ex.version))
    backend.result_store = AsyncMock(return_value=SimpleNamespace())
    backend.submit = AsyncMock(return_value=SimpleNamespace(run_id="candidate-scan"))
    forbidden = AsyncMock(side_effect=AssertionError("Detached verification must not repin or edit shared configuration"))
    monkeypatch.setattr("src.products.repository_pin.repin", forbidden)
    monkeypatch.setattr("src.products.routes.update_project", forbidden)
    monkeypatch.setattr(flow, "refresh_configuration", forbidden)
    monkeypatch.setattr(detached, "ensure_ready", AsyncMock(return_value=True))
    monkeypatch.setattr(security_remediation, "rescan_plan", AsyncMock(return_value=deepcopy(ex.row.receipt)))
    monkeypatch.setattr(security_remediation, "selection", AsyncMock(return_value=(None, ex.base.run, None)))
    inspect = AsyncMock(return_value={"candidate_run_id": "candidate-scan", "state": "rescan_pending", "fixed": False})
    monkeypatch.setattr(detached, "inspect", inspect)
    from src import l5_continuation_context

    fixed_deadline = datetime.now(UTC) + timedelta(seconds=900)
    monkeypatch.setattr(l5_continuation_context, "deadline", lambda: fixed_deadline)
    result = await flow.start(backend, ex.base.run.product_id, ex.base.run.project_id, ex.ref["result_id"], ex.ref["artifact_id"])
    assert result["candidate_run_id"] == "candidate-scan"
    backend.submit.assert_awaited_once()
    submitted = backend.submit.call_args.args
    assert submitted[-1] == ex.plan["idempotency_key"]
    assert submitted[-2]["sources"] == [ex.candidate] and submitted[-2][scope.CONSENT] == ex.ref
    assert datetime.fromisoformat(ex.row.receipt["rescan_workflow"]["delegation_input"]["expires_at"]) == fixed_deadline
    forbidden.assert_not_awaited()
    for row in protected:
        await db_session.refresh(row)
    assert [snapshot(row) for row in protected] == before
    assert await current_execution_scope(db_session, tf_parent)


async def test_detached_retains_unresolved_security_reservation_without_effects(db_session, verification, l5_owner):
    from src.l5_security_remediation_rescan import retire_original_consent

    ex = verification
    ex.base.run.state, ex.base.run.provider_state = "outcome_unknown", "unknown"
    await db_session.commit()
    backend = SimpleNamespace(db=db_session, actor=l5_owner)
    journal = Journal(backend, ex.ref["result_id"], ex.ref["artifact_id"])
    before = deepcopy(ex.row.receipt)
    with pytest.raises(HTTPException) as error:
        await retire_original_consent(backend, ex.base.run.product_id, ex.base.run.project_id, ex.base.run, journal)
    assert error.value.detail["code"] == "remediation_service_busy"
    assert ex.row.receipt == before and ex.base.run.state == "outcome_unknown" and ex.base.run.provider_state == "unknown"


@pytest.mark.parametrize("case", ["provider-unknown", "prepared", "outcome-unknown", "settled", "other-parent"])
async def test_retirement_preserves_unknown_code_review_sharing_original_parent(db_session, verification, l5_owner, case):
    from l5_services.models.attempt import WorkerAttempt

    from src.l5_security_remediation_rescan import retire_original_consent

    ex = verification
    original_parent = ex.base.parent
    original_parent.revoked_at = ex.base.grant.revoked_at = None
    parent = original_parent
    if case == "other-parent":
        parent = CredentialServiceDelegation(
            **{column.name: deepcopy(getattr(original_parent, column.name)) for column in original_parent.__table__.columns}
        )
        parent.id, parent.revoked_at = str(uuid4()), datetime.now(UTC)
        db_session.add(parent)
        await db_session.flush()
    child = CredentialServiceDelegation(**{column.name: deepcopy(getattr(ex.base.grant, column.name)) for column in ex.base.grant.__table__.columns})
    child.id, child.parent_delegation_id = str(uuid4()), parent.id
    review = Run(**{column.name: deepcopy(getattr(ex.base.run, column.name)) for column in ex.base.run.__table__.columns})
    review.run_id = str(uuid4())
    review.input = {**review.input, "capability": "code_review"}
    review.admission = {**review.admission, "delegation_id": child.id}
    review.state = "succeeded" if case == "settled" else "blocked"
    review.provider_state = "unknown" if case in {"provider-unknown", "other-parent"} else "completed" if case == "settled" else "not_started"
    work = Work(
        tenant_id=review.tenant_id, work_id=str(uuid4()), run_id=review.run_id, kind="execute", generation=1, step=0, due_at=datetime.now(UTC)
    )
    attempt = WorkerAttempt(
        tenant_id=review.tenant_id,
        attempt_id=str(uuid4()),
        run_id=review.run_id,
        operation="submit",
        first_work_id=work.work_id,
        first_fence=1,
        idempotency_token="retained-code-review",
        input_hash="a" * 64,
        started_at=datetime.now(UTC),
        status={"prepared": "prepared", "outcome-unknown": "outcome_unknown"}.get(case, "accepted"),
        native_job_ref=deepcopy(review.native_job_ref),
    )
    db_session.add_all([child, review, work, attempt])
    await db_session.commit()

    def snapshot(row):
        return {
            column.name: value.replace(tzinfo=UTC).isoformat() if isinstance(value := getattr(row, column.name), datetime) else deepcopy(value)
            for column in row.__table__.columns
        }

    protected = [child, review, work, attempt]
    before = [snapshot(row) for row in protected]
    parent_before = snapshot(original_parent)
    # revoke_grant uses ordinary owner reads, so use the real Gateway backend.
    from src.l5_integration import GatewayConfigurationBackend

    backend = GatewayConfigurationBackend(db_session, l5_owner)
    journal = Journal(backend, ex.ref["result_id"], ex.ref["artifact_id"])
    if case in {"settled", "other-parent"}:
        await retire_original_consent(backend, review.product_id, review.project_id, ex.base.run, journal)
        await db_session.refresh(original_parent)
        assert original_parent.revoked_at is not None
    else:
        with pytest.raises(HTTPException) as rejected:
            await retire_original_consent(backend, review.product_id, review.project_id, ex.base.run, journal)
        assert rejected.value.detail["code"] == "remediation_authority_busy"
        await db_session.rollback()
        await db_session.refresh(original_parent)
        assert snapshot(original_parent) == parent_before
    for row in protected:
        await db_session.refresh(row)
    assert [snapshot(row) for row in protected] == before
