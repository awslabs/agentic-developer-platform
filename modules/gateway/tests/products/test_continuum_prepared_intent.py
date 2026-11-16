"""Retained prepared intent correction with real SQL rollback and native key guard."""

# ruff: noqa: F811

import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from jsonschema import Draft202012Validator
from l5_services.api.results import create_results_router
from l5_services.continuum_attempts import digest, resolve_row, retry_material
from l5_services.models.base import Base
from l5_services.models.security_remediation import SecurityRemediation
from l5_services.models.security_remediation_attempt import SecurityRemediationAttempt
from l5_services.security_remediation import prepare, public_receipt
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src import l5_security_prepared_intent as api
from src.tasks.records import idempotency_partition, payload_digest
from src.tasks.store import TaskStoreError
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401
from tests.tasks import test_store as native

OPERATION = "prepared-intent-correction-01"


def conforms(name, value):
    schema_path = Path(__file__).resolve().parents[4] / "docs/l5-services/contracts/v1/schemas.json"
    schema = json.loads(schema_path.read_text())
    Draft202012Validator({**schema, "$ref": "#/$defs/" + name}).validate(value)


@pytest.fixture
def native_store():
    for client in native.client.__wrapped__():
        yield native.store.__wrapped__(client)


@pytest.fixture
async def prepared():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    source = {
        "tenant_id": "tenant",
        "project_id": "project",
        "source_connection_id": "git",
        "record_type": "repository_commit",
        "record_id": "repo",
        "record_revision": "a" * 40,
    }
    run = SimpleNamespace(
        tenant_id="tenant",
        product_id="product",
        project_id="project",
        service_id="security",
        run_id="original",
        input={"capability": "vulnerability_remediation", "sources": [source]},
        admission={"scope": {"owner_id": "owner"}},
        configuration_id="configuration",
    )
    patch = "diff --git a/main.py b/main.py\n--- a/main.py\n+++ b/main.py\n@@ -1 +1 @@\n-broken\n+fixed\n"
    result = {
        "run_id": "original",
        "continuum": {
            "artifacts": [
                {
                    "artifactId": "patch",
                    "artifactType": "PATCH",
                    "issue_id": "issue",
                    "body": {"patch": {"patch": patch, "patchSha256": sha256(patch.encode()).hexdigest()}},
                }
            ]
        },
    }
    finding = {
        "finding_id": "finding",
        "claim": "Original vulnerability description.",
        "source_refs": [source],
        "locations": [{"filePath": "main.py", "lineStart": 1}],
        "continuum": {"issue_id": "issue"},
    }
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        store = SimpleNamespace(
            session=session,
            actor_id="owner",
            runs={"original": run},
            get=AsyncMock(return_value=result),
            findings=AsyncMock(return_value=[finding]),
            clock=lambda: datetime.now(UTC),
            security_remediation_defaults=AsyncMock(return_value={"auto_merge_allowed": True}),
        )
        owner = SimpleNamespace(account_type="human", user_id="owner", org_id="tenant")
        backend = SimpleNamespace(db=session, actor=owner, result_store=AsyncMock(return_value=store))
        old_body = {
            "repository_alias": "product-repo",
            "acceptance_criteria": ["Original trusted checks pass."],
            "review_constraints": ["Retain protocol.", "Require clean Continuum rescan."],
            "auto_rescan": True,
            "delivery_mode": "auto_merge",
            "task_board": True,
        }
        await prepare(store, "original", "patch", old_body)
        await prepare(store, "original", "patch", {**old_body, "artifact_ids": ["art_" + str(uuid4())]})
        await prepare(store, "original", "patch", {**old_body, "board_artifact_id": "art_" + str(uuid4())})
        row = await session.get(SecurityRemediation, ("tenant", "original", "patch"))
        original = deepcopy(row.receipt)
        body = {
            "expected_receipt_sha256": digest(original),
            "expected_task_request_sha256": payload_digest(original["task_request"]),
            "reason": "Owner selected one repair Task and CI without another scan.",
            "auto_rescan": False,
            "delivery_mode": "auto_merge",
            "review_constraints": ["Retain protocol.", "Review within the same repair Task and require CI."],
        }
        authority = AsyncMock()

        async def invoke(**changes):
            return await api.start(
                backend,
                "product",
                "project",
                "original",
                "patch",
                changes.pop("body", body),
                changes.pop("key", OPERATION),
                authority=authority,
                **changes,
            )

        yield SimpleNamespace(
            backend=backend,
            store=store,
            row=row,
            original=original,
            body=body,
            invoke=invoke,
            authority=authority,
            old_body=old_body,
            finding=finding,
            run=run,
        )
    await engine.dispose()


async def test_revision_preserves_original_inventory_and_rebuilds_same_root(prepared, native_store):
    p = prepared
    p.finding["claim"] = "Newly returned evidence must not replace the retained finding."
    reads = p.store.findings.await_count
    result = await p.invoke(repository=native_store)
    conforms("ContinuumRemediationReceipt", result)
    row = await p.backend.db.get(SecurityRemediation, ("tenant", "original", "patch"), populate_existing=True)
    assert row.receipt["prepared_intent"]["original_receipt"] == p.original
    assert digest(row.receipt["prepared_intent"]["original_receipt"]) == p.body["expected_receipt_sha256"]
    assert p.store.findings.await_count == reads
    old_request, old_patches, old_context = retry_material(p.original)
    request, patches, context = retry_material(row.receipt)
    assert patches == old_patches and context["issues"] == old_context["issues"]
    assert context["owner_constraints"] == p.body["review_constraints"]
    assert request["acceptance_criteria"] == old_request["acceptance_criteria"]
    assert request["inputs"]["continuum_remediation"]["source_ref"] == p.run.input["sources"][0]
    assert result["auto_rescan"] is False and result["fixed"] is False and result["state"] == "awaiting_artifacts"
    assert result["idempotency_key"] != p.original["idempotency_key"]
    assert "original_receipt" not in result["prepared_intent"]
    assert not {"task_id", "candidate_run_id", "rescan_plan", "merge_workflow"} & row.receipt.keys()
    assert await p.invoke(repository=native_store) == result
    with pytest.raises(HTTPException) as error:
        await p.invoke(repository=native_store, body={**p.body, "reason": "Different request"})
    assert error.value.status_code == 409

    new_body = {**p.old_body, "auto_rescan": False, "review_constraints": p.body["review_constraints"]}
    with pytest.raises(HTTPException):
        await prepare(p.store, "original", "patch", {**new_body, "artifact_ids": p.original["evidence_artifact_ids"]})
    await prepare(p.store, "original", "patch", {**new_body, "artifact_ids": ["art_" + str(uuid4())]})
    complete = await prepare(p.store, "original", "patch", {**new_body, "board_artifact_id": "art_" + str(uuid4())})
    conforms("ContinuumRemediationReceipt", complete)
    assert complete["state"] == "reviewed" and complete["auto_rescan"] is False
    assert await prepare(p.store, "original", "patch", new_body) == complete
    successor = deepcopy(row.receipt)
    successor.pop("prepared_intent")  # Linked receipts retain the marker, not the root archive.
    successor_request, _, _ = retry_material(successor)
    assert "This repair does not authorize a Continuum rescan." in successor_request["instructions"]
    assert "review your combined final change" in successor_request["instructions"]


async def test_sql_failure_after_guard_retains_pending_and_replays(prepared, native_store, monkeypatch):
    p = prepared
    commit = p.backend.db.commit
    calls = 0

    async def failed():
        nonlocal calls
        calls += 1
        if calls == 2:
            await p.backend.db.rollback()
            raise RuntimeError("injected final SQL failure")
        await commit()

    monkeypatch.setattr(p.backend.db, "commit", failed)
    with pytest.raises(RuntimeError, match="injected"):
        await p.invoke(repository=native_store)
    await p.backend.db.rollback()
    row = await p.backend.db.get(SecurityRemediation, ("tenant", "original", "patch"), populate_existing=True)
    assert row.receipt["prepared_intent_correction"]["state"] == "pending"
    conforms("ContinuumRemediationReceipt", public_receipt(row.receipt))
    with pytest.raises(HTTPException) as error:
        await resolve_row(p.backend.db, ("tenant", "original", "patch"), "owner", write=True)
    assert error.value.detail["code"] == "remediation_prepared_intent_pending"
    marker = native_store._read_idempotency(
        idempotency_partition(tenant="tenant", canonical_principal="human:owner", idempotency_key=p.original["idempotency_key"])
    )
    assert marker["record_type"] == "TASK_IDEMP" and marker["idempotency_state"] == "superseded"
    monkeypatch.setattr(p.backend.db, "commit", commit)
    result = await p.invoke(repository=native_store)
    assert result["auto_rescan"] is False


async def test_lost_guard_read_stays_pending_until_same_correction_reconciles(prepared, native_store, monkeypatch):
    read = native_store._read_idempotency

    def unavailable(*args):
        raise TaskStoreError("injected consistent read failure")

    monkeypatch.setattr(native_store, "_read_idempotency", unavailable)
    with pytest.raises(HTTPException) as error:
        await prepared.invoke(repository=native_store)
    assert error.value.status_code == 503
    await prepared.backend.db.rollback()
    monkeypatch.setattr(native_store, "_read_idempotency", read)
    assert (await prepared.invoke(repository=native_store))["auto_rescan"] is False


@pytest.mark.parametrize("field,value", [("task_id", "tsk-existing"), ("rescan_plan", {}), ("publication", {}), ("continuation", {})])
async def test_existing_effect_is_refused_before_guard(prepared, native_store, field, value):
    prepared.row.receipt = {**prepared.original, field: value}
    await prepared.backend.db.commit()
    body = {**prepared.body, "expected_receipt_sha256": digest(prepared.row.receipt)}
    with pytest.raises(HTTPException) as error:
        await prepared.invoke(repository=native_store, body=body)
    assert error.value.detail["code"] == "remediation_prepared_effect_exists"
    assert (
        native_store._read_idempotency(
            idempotency_partition(tenant="tenant", canonical_principal="human:owner", idempotency_key=prepared.original["idempotency_key"])
        )
        is None
    )


async def test_revocation_after_guard_does_not_activate_new_intent(prepared, native_store):
    prepared.authority.side_effect = [None, None, HTTPException(404)]
    with pytest.raises(HTTPException) as error:
        await prepared.invoke(repository=native_store)
    assert error.value.status_code == 404
    await prepared.backend.db.rollback()
    row = await prepared.backend.db.get(SecurityRemediation, ("tenant", "original", "patch"), populate_existing=True)
    assert row.receipt["prepared_intent_correction"]["state"] == "pending"
    assert "prepared_intent" not in row.receipt


async def test_preview_returns_authoritative_digests_and_other_owner_cannot_correct(prepared, native_store):
    preview = await api.preview(prepared.backend, "product", "project", "original", "patch")
    conforms("ContinuumPreparedIntentPreview", preview)
    assert preview["expected_receipt_sha256"] == prepared.body["expected_receipt_sha256"]
    assert preview["expected_task_request_sha256"] == prepared.body["expected_task_request_sha256"]
    prepared.backend.actor.user_id = "other-owner"
    with pytest.raises(HTTPException) as error:
        await prepared.invoke(repository=native_store)
    assert error.value.status_code == 404
    with pytest.raises(HTTPException) as error:
        await api.preview(prepared.backend, "product", "project", "original", "patch")
    assert error.value.status_code == 404


async def test_http_correction_requires_key_and_security_scope(prepared, native_store):
    backend = prepared.backend

    async def operation(product, project, result, artifact, body=None, idempotency_key=None):
        if body is None:
            return await api.preview(backend, product, project, result, artifact)
        return await api.start(
            backend, product, project, result, artifact, body, idempotency_key, repository=native_store, authority=prepared.authority
        )

    backend.security_remediation_prepared_intent = operation
    app = FastAPI()
    app.include_router(create_results_router(lambda: backend), prefix="/v1/products/{product_id}/projects/{project_id}/services/{service_id}")
    path = "/v1/products/product/projects/project/services/security/results/original/continuum-patches/patch/prepared-intent"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(path, json=prepared.body)).status_code == 428
        assert (await client.get(path.replace("/security/", "/finops/"))).status_code == 404
        read = await client.get(path)
        assert read.status_code == 200 and read.headers["cache-control"] == "no-store"
        conforms("ContinuumPreparedIntentPreview", read.json())
        for changes in ({"auto_rescan": 0}, {"delivery_mode": []}, {"review_constraints": {}}, {"reason": " "}, {"source_ref": {}}):
            rejected = await client.post(path, json={**prepared.body, **changes}, headers={"Idempotency-Key": OPERATION})
            assert rejected.status_code == 422
        revised = await client.post(path, json=prepared.body, headers={"Idempotency-Key": OPERATION})
        assert revised.status_code == 200 and revised.headers["cache-control"] == "no-store"
        conforms("ContinuumRemediationReceipt", revised.json())
        read = await client.get(path)
        assert read.json()["revision"] == 2 and read.json()["correction_state"] == "complete"


async def test_initial_journal_commit_failure_cannot_retire_original_key(prepared, native_store, monkeypatch):
    async def fail():
        await prepared.backend.db.rollback()
        raise RuntimeError("journal unavailable")

    monkeypatch.setattr(prepared.backend.db, "commit", fail)
    with pytest.raises(RuntimeError, match="journal unavailable"):
        await prepared.invoke(repository=native_store)
    row = await prepared.backend.db.get(SecurityRemediation, ("tenant", "original", "patch"), populate_existing=True)
    assert row.receipt == prepared.original
    assert (
        native_store._read_idempotency(
            idempotency_partition(
                tenant="tenant",
                canonical_principal="human:owner",
                idempotency_key=prepared.original["idempotency_key"],
            )
        )
        is None
    )


async def test_original_task_acceptance_wins_without_blocking_its_reconciliation(prepared, native_store):
    from src.tasks.records import task_authority_partition, task_policy_sort_key

    native_store._client.put_item(
        TableName=native.AUTHORITY_TABLE,
        Item={
            "pk": {"S": task_authority_partition("tenant")},
            "sk": {"S": task_policy_sort_key("human:owner")},
            "status": {"S": "active"},
            "version": {"N": "1"},
            "personas": {"SS": ["agent-task-gpt-developer"]},
        },
    )
    payload = prepared.original["task_request"]
    artifacts = []
    for artifact_id in payload["artifact_ids"]:
        native_store.create_artifact_binding(
            artifact_id=artifact_id,
            tenant="tenant",
            canonical_principal="human:owner",
            version=1,
            content_sha256="c" * 64,
            content_type="application/json",
            size_bytes=128,
        )
        artifacts.append({"artifact_id": artifact_id, "version": 1, "content_sha256": "c" * 64, "content_type": "application/json"})
    input_ref = {
        "record_type": "TASK",
        "input_digest": payload_digest(payload),
        "artifact_refs": [{key: value for key, value in artifact.items() if key != "content_type"} for artifact in artifacts],
    }
    immutable = {key: payload[key] for key in ("instructions", "inputs", "acceptance_criteria")}
    immutable.update(
        input_digest=payload_digest(payload),
        artifacts=artifacts,
        work_scope={"tenant_id": "tenant", "product_id": "product", "project_id": "project", "relationship_revision": 1},
    )
    request = native._request(
        tenant="tenant",
        canonical_principal="human:owner",
        persona="agent-task-gpt-developer",
        idempotency_key=prepared.original["idempotency_key"],
        request_payload=payload,
        immutable_input=immutable,
        input_reference=input_ref,
        artifact_ids=tuple(payload["artifact_ids"]),
    )
    accepted = native_store.accept(request)
    with pytest.raises(HTTPException) as error:
        await prepared.invoke(repository=native_store)
    assert error.value.detail["code"] == "remediation_task_already_admitted"
    _, row, _ = await resolve_row(prepared.backend.db, ("tenant", "original", "patch"), "owner", write=True)
    assert row.receipt["prepared_intent_correction"]["state"] == "refused"
    assert row.receipt["task_request"] == prepared.original["task_request"]
    assert row.receipt["auto_rescan"] is True and "prepared_intent" not in row.receipt
    assert native_store.accept(request).task_id == accepted.task_id
    conforms("ContinuumRemediationReceipt", public_receipt(row.receipt))


async def test_authority_requires_current_repository_source_checks_and_merge_enrollment(prepared, monkeypatch):
    p = prepared
    monkeypatch.setattr(api, "_owner", AsyncMock(return_value=(SimpleNamespace(configuration_id="configuration"), None)))
    monkeypatch.setattr(p.backend.db, "scalar", AsyncMock(return_value=None))
    expected = {"provider": "github", "connection_id": "connection", "repository_id": "123", "repository": "example/product"}
    criterion = p.original["task_request"]["acceptance_criteria"][0]
    binding = {
        **expected,
        "base_branch": "main",
        "source_revision": "a" * 40,
        "path_prefixes": ["main.py"],
        "validation_checks": [{"name": "protocol", "image": "sha256:" + "b" * 64, "argv": ["/opt/adp-checks/protocol"]}],
        "acceptance_checks": {sha256(("0\0" + criterion).encode()).hexdigest(): "protocol"},
        "remediation_auto_merge": True,
    }
    policy = {
        "status": "active",
        "allowed_personas": ["agent-task-gpt-developer"],
        "task_scopes": ["submit", "read", "artifacts"],
        "repositories": {"product-repo": binding},
    }

    async def authorize(value):
        await api.authorize(
            p.backend,
            p.run,
            p.original["task_request"],
            "auto_merge",
            policies=SimpleNamespace(get=lambda **kwargs: value),
            repository_reader=AsyncMock(return_value=expected),
        )

    await authorize(policy)
    for change in (
        {"source_revision": "b" * 40},
        {"repository_id": "456"},
        {"remediation_auto_merge": False},
        {"acceptance_checks": {}},
        {"validation_checks": []},
    ):
        with pytest.raises(HTTPException) as error:
            await authorize({**policy, "repositories": {"product-repo": {**binding, **change}}})
        assert error.value.detail["code"] == "remediation_prepared_policy_unconfirmed"
    for change in ({"status": "revoked"}, {"allowed_personas": []}, {"task_scopes": ["submit"]}):
        with pytest.raises(HTTPException):
            await authorize({**policy, **change})
    p.backend.db.scalar.return_value = "existing-controller"
    with pytest.raises(HTTPException) as error:
        await authorize(policy)
    assert error.value.detail["code"] == "remediation_prepared_effect_exists"


@pytest.mark.parametrize("same_request", [True, False])
async def test_postgres_competing_corrections_preserve_one_revision(prepared, native_store, pg_url, same_request):
    # Use real row locks. Pause the first caller after its durable journal commit
    # so a concurrent identical recovery (or changed correction) overtakes it.
    engine = create_engine(pg_url)
    root = SecurityRemediation.__table__
    with engine.begin() as connection:
        connection.execute(
            text("CREATE TABLE l5_service_result_details (tenant_id VARCHAR(255), result_id VARCHAR(36), PRIMARY KEY(tenant_id,result_id))")
        )
        connection.execute(text("INSERT INTO l5_service_result_details VALUES ('tenant','original')"))
        root.create(connection)
        SecurityRemediationAttempt.__table__.create(connection)
        connection.execute(
            root.insert().values(
                tenant_id="tenant",
                result_id="original",
                artifact_id="patch",
                actor_id="owner",
                receipt=prepared.original,
                updated_at=prepared.store.clock(),
            )
        )
    async_engine = create_async_engine(to_async_url(pg_url))
    sessions = async_sessionmaker(async_engine, expire_on_commit=False)
    journaled, resume = asyncio.Event(), asyncio.Event()

    async def submit(first):
        async with sessions() as session:
            store = SimpleNamespace(**{**vars(prepared.store), "session": session})
            backend = SimpleNamespace(db=session, actor=prepared.backend.actor, result_store=AsyncMock(return_value=store))
            if first:
                original_commit = session.commit

                async def commit():
                    await original_commit()
                    if not journaled.is_set():
                        journaled.set()
                        await resume.wait()

                session.commit = commit
            body = prepared.body if first or same_request else {**prepared.body, "reason": "A different correction"}
            return await api.start(
                backend, "product", "project", "original", "patch", body, OPERATION, repository=native_store, authority=prepared.authority
            )

    first = asyncio.create_task(submit(True))
    try:
        await asyncio.wait_for(journaled.wait(), 10)
        if same_request:
            second = await asyncio.wait_for(submit(False), 10)
        else:
            with pytest.raises(HTTPException) as error:
                await asyncio.wait_for(submit(False), 10)
            assert error.value.detail["code"] == "remediation_prepared_intent_changed"
        resume.set()
        result = await asyncio.wait_for(first, 10)
        if same_request:
            assert result == second
        async with sessions() as session:
            row = await session.get(SecurityRemediation, ("tenant", "original", "patch"))
            assert row.receipt["prepared_intent"]["original_receipt"] == prepared.original
            assert row.receipt["idempotency_key"] == result["idempotency_key"]
    finally:
        resume.set()
        if not first.done():
            first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        await async_engine.dispose()
        engine.dispose()
