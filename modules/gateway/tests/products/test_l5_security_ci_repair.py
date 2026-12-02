# ruff: noqa: F811
"""Protected CI repair authority and cleanup gates cannot be supplied by a Task."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from src import l5_security_ci_repair as repair
from src.agentauth.task_publication_target import publication_branch, validate_target
from src.agentauth.task_repository_policy import repository_digest
from src.tasks.store import TaskStoreError, _protected_grant_digest, _serialize
from tests.agentauth.test_task_repository_ci_repair import BASE, BRANCH, CHILD, OLD, PARENT
from tests.tasks.test_store import _request, client  # noqa: F401
from tests.tasks.test_store import concurrent_store as store  # noqa: F401

FROZEN = {
    "alias": "repo",
    "binding": {"provider": "github", "repository_id": "1", "repository": "example/app", "connection_id": "installation:1", "base_branch": "main"},
}
ORIGINAL = {
    "schema_version": "1.0",
    "task_id": PARENT,
    "provider": "github",
    "repository_id": "1",
    "source_revision": BASE,
    "local_head": "e" * 40,
    "tree": "f" * 40,
    "provider_head": OLD,
    "branch": BRANCH,
    "number": 1,
    "url": "https://github.com/example/app/pull/1",
    "state": "open",
    "draft": False,
}
TARGET = {
    "schema": "task-ci-repair-target/v1",
    "source_task_id": PARENT,
    "attempt_id": PARENT.removeprefix("tsk_"),
    "result_id": "result",
    "artifact_id": "patch",
    "publication": ORIGINAL,
    "source_completion_sha256": "1" * 64,
    "repository_sha256": repository_digest(FROZEN),
}


@pytest.mark.parametrize("change", ["branch", "parent", "nested", "phase", "head", "number"])
def test_target_cannot_invent_destination_or_repair_twice(change):
    target = deepcopy(TARGET)
    values = {
        "branch": "main",
        "task_id": CHILD,
        "repair_target": {},
        "publication_operation_id": "operation",
        "provider_head": "bad",
        "number": True,
    }
    key = {"parent": "task_id", "nested": "repair_target", "phase": "publication_operation_id", "head": "provider_head"}.get(change, change)
    target["publication"][key] = values[key]
    with pytest.raises(ValueError):
        validate_target(target)
    with pytest.raises(ValueError):
        publication_branch(PARENT, TARGET)


def test_admission_protects_target_in_grant_digest_and_atomic_authority(store):
    request = _request(persona="agent-task-gpt-developer", repository_binding=FROZEN, publication_target=TARGET)
    from src.tasks.records import task_policy_sort_key

    store._client.update_item(
        TableName=store.authority_table_name,
        Key=_serialize({"pk": "TENANT#" + request.tenant, "sk": task_policy_sort_key(request.canonical_principal)}),
        UpdateExpression="SET personas = :personas",
        ExpressionAttributeValues={":personas": {"SS": [request.persona]}},
    )
    store.accept(request)
    task = store.read_task(request.task_id)
    grant = store._get_authority("TENANT#" + request.tenant, f"TASK_RUN#{request.invocation_id}#GEN#0000000001")
    assert grant["publication_target"] == TARGET and _protected_grant_digest(grant) == task["grant_digest"]
    altered = deepcopy(grant)
    altered["publication_target"]["publication"]["number"] = 2
    assert _protected_grant_digest(altered) != task["grant_digest"]
    conditions = store._authority_condition_checks(snapshot=task)
    assert any("#publication_target = :grant_publication_target" in v["ConditionCheck"]["ConditionExpression"] for v in conditions)


@pytest.mark.parametrize("bad", ["persona", "repository", "original_task"])
def test_store_refuses_incompatible_destination(store, bad):
    fields = dict(persona="agent-task-gpt-developer", repository_binding=FROZEN, publication_target=deepcopy(TARGET))
    if bad == "persona":
        fields["persona"] = "agent-task-investigator"
    elif bad == "repository":
        fields["publication_target"]["repository_sha256"] = "f" * 64
    else:
        fields["task_id"] = PARENT
    with pytest.raises(TaskStoreError):
        store.accept(_request(**fields))


@pytest.mark.parametrize("fault", [None, "missing", "open", "active", "wrong_attempt", "count", "job", "digest", "grant"])
def test_only_closed_exact_native_validation_inventory_is_accepted(monkeypatch, fault):
    actor = SimpleNamespace(org_id="tenant", user_id="owner")
    identity = dict(
        task_id=PARENT, invocation_id="invocation", generation=1, runtime_attempt_id="attempt", tenant="tenant", canonical_principal="human:owner"
    )
    task = {k: identity[k] for k in ("task_id", "invocation_id", "generation", "runtime_attempt_id")}
    task["scope"] = {"tenant": "tenant", "canonical_principal": "human:owner"}
    grant = deepcopy(task)
    meta = {
        "scope": task["scope"],
        "generation": 1,
        "runtime_attempt_id": "attempt",
        "validation_closed_attempt": "attempt",
        "validation_operation_count": 1,
    }
    job = {"identity": identity, "phase": "completed", "request": {"check": "frozen"}}
    job["request_digest"] = repair.payload_digest({"identity": identity, "request": job["request"]})
    if fault == "missing":
        meta = {}
    elif fault == "open":
        meta.pop("validation_closed_attempt")
    elif fault == "active":
        meta["validation_active_operation"] = "running"
    elif fault == "wrong_attempt":
        meta["runtime_attempt_id"] = "other"
    elif fault == "count":
        meta["validation_operation_count"] = 2
    elif fault == "job":
        job["phase"] = "unknown"
    elif fault == "digest":
        job["request_digest"] = "bad"
    elif fault == "grant":
        grant["invocation_id"] = "other"
    repo = SimpleNamespace(_client=SimpleNamespace(get_item=Mock(return_value={"Item": _serialize(meta)})))
    monkeypatch.setenv("ADP_VALIDATION_TABLE", "test-validation")
    monkeypatch.setattr("src.agentauth.task_recovery_eligibility._inventory", lambda *a, **k: [job])
    if fault:
        with pytest.raises(HTTPException):
            repair.closed_validation(repo, task, grant, actor)
    else:
        assert len(repair.closed_validation(repo, task, grant, actor)) == 64
        assert repo._client.get_item.call_args.kwargs["ConsistentRead"] is True


@pytest.mark.parametrize("fault", [None, "key", "request", "superseded", "repo", "disabled", "source", "native_proof"])
async def test_freeze_only_exact_prepared_request_with_fresh_native_proof(monkeypatch, fault):
    from l5_services.models.evidence import AssessmentResult

    source = {"source": "original"}
    submit = {
        "persona": "agent-task-gpt-developer",
        "product_id": "product",
        "project_id": "project",
        "inputs": {
            "publication_repair": {"attempt_id": TARGET["attempt_id"]},
            "continuum_remediation": {"result_id": "result", "artifact_id": "patch", "source_ref": source},
        },
    }
    saved = {
        "attempt_kind": "ci_repair",
        "task_request": deepcopy(submit),
        "idempotency_key": "original-key",
        "state": "reviewed",
        "publication_target": deepcopy(TARGET),
    }
    root = SimpleNamespace(receipt={"task_id": PARENT, "task_request": {}})
    row = SimpleNamespace(attempt_id=TARGET["attempt_id"], receipt=saved)
    rows = [row]
    run = SimpleNamespace(product_id="product", project_id="project", input={"sources": [source]}, configuration_id="config")
    result = SimpleNamespace(run_id="run")
    db = SimpleNamespace(get=AsyncMock(side_effect=lambda model, *a, **kw: result if model is AssessmentResult else run))
    resolve = AsyncMock(side_effect=lambda *a, **kw: (root, row, rows))
    monkeypatch.setattr("l5_services.continuum_attempts.resolve_row", resolve)
    version = SimpleNamespace(settings={"enabled": True, "capabilities": ["vulnerability_remediation"]})
    monkeypatch.setattr("src.auth.l5_owner_delegation._owner", AsyncMock(return_value=(SimpleNamespace(configuration_id="config"), version)))
    monkeypatch.setattr("src.l5_continuum_task_source.owner_context", lambda *a: SimpleNamespace())
    monkeypatch.setattr("src.l5_integration.GatewayConfigurationBackend", lambda *a: SimpleNamespace())
    monkeypatch.setattr("src.l5_security_remediation.source_repository", AsyncMock(return_value=FROZEN["binding"]))
    proof = AsyncMock(return_value={k: TARGET[k] for k in ("source_completion_sha256", "repository_sha256", "publication")})
    monkeypatch.setattr(repair, "proof", proof)
    key = "original-key"
    if fault == "key":
        key = "other"
    elif fault == "request":
        submit["instructions"] = "edited"
    elif fault == "superseded":
        rows.append(SimpleNamespace())
    elif fault == "repo":
        saved["publication_target"]["repository_sha256"] = "f" * 64
    elif fault == "disabled":
        version.settings["enabled"] = False
    elif fault == "source":
        run.input = {"sources": [{"source": "other"}]}
    elif fault == "native_proof":
        proof.return_value = {**proof.return_value, "source_completion_sha256": "e" * 64}
    caller = SimpleNamespace(tenant_id="tenant", principal_id="human:owner")
    if fault:
        with pytest.raises(HTTPException):
            await repair.freeze_target(caller=caller, submit=submit, idempotency_key=key, frozen=FROZEN, db=db)
    else:
        assert await repair.freeze_target(caller=caller, submit=submit, idempotency_key=key, frozen=FROZEN, db=db) == TARGET
        proof.assert_awaited_once()


# The same Postgres lineage/operation locks protect an idle CI observer.
from tests.migrations.conftest_postgres import pg_server, pg_url  # noqa: E402, F401
from tests.products.test_l5_security_continuation import continuation  # noqa: E402, F401


@pytest.mark.parametrize(
    "state,reason,allowed",
    [
        ("complete", None, True),
        ("waiting", "required_check_failed", True),
        ("blocked", "owner_stop", False),
        ("unknown", "provider_unavailable", False),
        ("running", "required_check_failed", False),
        ("waiting", "remediation_continuation_expired", False),
    ],
)
async def test_only_idle_ci_reader_is_retired_in_same_transaction(continuation, state, reason, allowed):
    from l5_services.models.security_remediation import SecurityRemediation
    from sqlalchemy import update

    from src.l5_security_continuation import OPERATION
    from src.products.models import ProductOperation
    from tests.products.test_l5_security_continuation import KEY

    h = continuation
    h.owner.return_value = (
        SimpleNamespace(configuration_id="configuration"),
        SimpleNamespace(settings={"enabled": True, "capabilities": ["vulnerability_remediation"]}),
    )
    await h.change_receipt(task_request={"inputs": {"continuum_remediation": {"result_id": "result", "artifact_id": "patch"}}})
    await h.handoff()
    async with h.sessions() as db:
        await db.execute(
            update(ProductOperation)
            .where(ProductOperation.operation == OPERATION)
            .values(state=state, receipt={"stage": "waiting_ci", "reason_code": reason})
        )
        await db.commit()
    async with h.sessions() as db:
        row = await db.get(SecurityRemediation, KEY, with_for_update=True)
        before = deepcopy(row.receipt)
        if allowed:
            await repair.stop_ci_observer(h.Backend(db), h.original, row.receipt)
        else:
            with pytest.raises(HTTPException):
                await repair.stop_ci_observer(h.Backend(db), h.original, row.receipt)
        # No commit means no successor and no retirement; original Task/receipt
        # are never edited by this operation.
        assert row.receipt == before
        await db.rollback()
    _, jobs = await h.read()
    assert jobs[0].state == state


@pytest.mark.parametrize(
    "fault", [None, "pending_ci", "wrong_ci_head", "other_block", "cleanup", "artifact_owner", "artifact_digest", "manifest", "nested"]
)
async def test_native_proof_uses_owned_manifest_and_real_failed_current_head(monkeypatch, fault):
    import hashlib
    import json

    from src.agentauth.task_repository_publication import TaskChangeManifest

    actor = SimpleNamespace(org_id="tenant", user_id="owner")
    manifest = TaskChangeManifest.model_validate(
        {
            "schema_version": "1.0",
            "provider": "github",
            "repository_id": "1",
            "repository": "example/app",
            "source_revision": BASE,
            "local_head": "e" * 40,
            "base_tree": "0" * 40,
            "tree": "f" * 40,
            "changes": [{"path": "app.py", "mode": "100644", "deleted": False, "content_base64": "Zml4"}],
        }
    ).model_dump()
    raw = json.dumps(manifest).encode()
    record = SimpleNamespace(
        task_id=PARENT,
        tenant_id="tenant",
        owner_principal_id="human:owner",
        version=1,
        artifact_id="owned-artifact",
        content_type="application/json",
        content_length=len(raw),
        content_sha256=hashlib.sha256(raw).hexdigest(),
    )
    task = {
        "task_id": PARENT,
        "invocation_id": "invocation",
        "generation": 1,
        "state": "completed",
        "child_exit": {"confirmed": True},
        "queue_ack_status": "confirmed",
        "recovery_required": False,
        "terminal_event_id": "event",
        "finalize_digest": "digest",
        "task_board": {"items": []},
    }
    native = deepcopy(ORIGINAL)
    journal = {
        "operation_status": "confirmed",
        "result": native,
        "binding": {"artifact_id": record.artifact_id, "artifact_digest": record.content_sha256},
    }
    completion = {"receipt_id": "1" * 64, "result": {"status": "verified"}}
    ci = {"head_revision": OLD, "state": "blocked", "reason_codes": ["required_check_failed"]}
    if fault == "pending_ci":
        ci["state"] = "pending"
    elif fault == "wrong_ci_head":
        ci["head_revision"] = BASE
    elif fault == "other_block":
        ci["reason_codes"] = ["provider_unavailable"]
    elif fault == "cleanup":
        task["queue_ack_status"] = "pending"
    elif fault == "artifact_owner":
        record.owner_principal_id = "human:other"
    elif fault == "artifact_digest":
        raw += b" "
    elif fault == "manifest":
        native["tree"] = "a" * 40
    elif fault == "nested":
        native["repair_target"] = TARGET
    repository = SimpleNamespace(
        read_task=lambda _: task,
        _get_authority=lambda *a: {"execution_capacity_released": True, "repository_binding": FROZEN},
        _get=lambda _pk, sk: journal if sk == repair.PUBLICATION_KEY else completion,
    )
    artifacts = SimpleNamespace(repository=repository, load_artifact=lambda **_: record, read_artifact=lambda **_: raw)
    monkeypatch.setattr("src.tasks.routes.get_store", lambda: artifacts)
    monkeypatch.setattr(repair, "closed_validation", lambda *a: "f" * 64)
    public = {"head_revision": OLD, "number": 1}
    monkeypatch.setattr("src.l5_security_remediation.task_observation", AsyncMock(return_value={"state": "completed", "publication": public}))
    monkeypatch.setattr("src.l5_security_remediation.publication_ci", AsyncMock(return_value=ci))
    monkeypatch.setattr("src.l5_security_remediation._task_evidence", AsyncMock(return_value=({}, FROZEN, native, {})))
    if fault:
        with pytest.raises(HTTPException):
            await repair.proof(actor, SimpleNamespace(), {"task_id": PARENT, "task_request": {}, "publication": public}, db=None)
    else:
        result = await repair.proof(actor, SimpleNamespace(), {"task_id": PARENT, "task_request": {}, "publication": public}, db=None)
        assert result["checkpoint"]["manifest"] == manifest and result["checkpoint"]["ci"] == ci
        assert result["source_completion_sha256"] == completion["receipt_id"]
