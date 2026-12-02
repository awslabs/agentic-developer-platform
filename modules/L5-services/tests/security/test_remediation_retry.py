"""Linked recovery preserves root evidence, explicit intent and native scan keys."""

# ruff: noqa: F811

from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import NAMESPACE_URL, uuid4, uuid5
import asyncio
import json

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import select
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from alembic.migration import MigrationContext
from alembic.operations import Operations

from l5_services import continuum_attempts as attempts
from l5_services import security_remediation as remediation
from l5_services.api.results import create_results_router
from l5_services.models.security_remediation_attempt import SecurityRemediationAttempt
from l5_services.migrations.versions import l5_security_repair_attempts
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401
from test_remediation import TASK, prepared, second_patch, store  # noqa: F401

BODY = {
    "expected_predecessor_task_id": TASK,
    "reason": "Continue using the retained evidence and a task board.",
}
KEY = "continuum-retry-" + TASK


async def failed(store, body=None):
    original = (
        await remediation.prepare(store, "original", "patch", body)
        if body
        else await prepared(store)
    )
    if original["state"] == "awaiting_artifacts":
        ids = ["art_" + str(uuid4()) for _ in original["patch_upload"]["parts"]]
        original = await remediation.prepare(
            store, "original", "patch", {**body, "artifact_ids": ids}
        )
    if original["state"] == "awaiting_board":
        original = await remediation.prepare(
            store,
            "original",
            "patch",
            {**body, "board_artifact_id": "art_" + str(uuid4())},
        )
    store.security_remediation_task = AsyncMock(
        return_value={
            "task_id": TASK,
            "state": "failed",
            "validated_commit": None,
            "error": {
                "code": "request_bound_exceeded",
                "message": "The prior repair stopped.",
            },
        }
    )
    store.security_remediation_recovery = AsyncMock(
        return_value={
            "allowed": True,
            "blocker": None,
            "proof": {"identity": {"task_id": TASK}},
        }
    )
    await remediation.inspect(store, "original", "patch", task_id=TASK)
    row = await store.session.get(
        remediation.SecurityRemediation, ("tenant", "original", "patch")
    )
    return original, deepcopy(row.receipt)


async def child_ready(store, receipt):
    selector = receipt["attempt_id"]
    ids = ["art_" + str(uuid4()) for _ in receipt["patch_upload"]["parts"]]
    uploaded = await remediation.prepare(
        store, "original", "patch", {"artifact_ids": ids}, attempt_id=selector
    )
    assert uploaded["state"] == "awaiting_board"
    board_id = "art_" + str(uuid4())
    result = await remediation.prepare(
        store, "original", "patch", {"board_artifact_id": board_id}, attempt_id=selector
    )
    assert result["state"] == "reviewed" and result["task_request"]["artifact_ids"] == [
        *ids,
        board_id,
    ]
    return result


@pytest.mark.parametrize("with_uncommitted_work", [False, True])
async def test_retry_transports_retained_checkpoint_and_historical_checks_without_restarting_evidence(store, with_uncommitted_work):
    _, saved = await failed(store)
    checkpoint = {"schema_version": "1.0", "predecessor_task_id": TASK,
                  "manifest": {"tree": "b" * 40, "changes": [{"path": "fixed.py"}]},
                  "board": {"items": [{"id": "previous", "state": "validating"}]},
                  "validation": [{"check": "regression", "result": {"status": "failed"}}]}
    if with_uncommitted_work:
        checkpoint["uncommitted_work"] = {"schema_version": "1.0", "applied_to_checkpoint": False,
                                          "requires_review": True, "edits": [{"call_id": "retained-native-call"}]}
    store.security_remediation_recovery.return_value["retained_checkpoint"] = checkpoint
    receipt = await attempts.retry(store, "original", "patch", BODY, KEY)
    ready = await child_ready(store, receipt)
    pointer = ready["task_request"]["inputs"]["repository_checkpoint"]
    assert pointer["tree"] == checkpoint["manifest"]["tree"]
    assert pointer["artifact_id"] in ready["task_request"]["artifact_ids"]
    assert pointer["pointer"] == "/retained_checkpoint/manifest"
    assert "do not reapply original proposals" in ready["task_request"]["instructions"]
    document = json.loads(ready["patch_upload"]["patch"])
    assert document["retained_checkpoint"] == checkpoint
    board = json.loads(ready["board_upload"]["content"])
    assert all(any(ref["pointer"] == "/retained_checkpoint/validation" for ref in item["input_refs"]) for item in board["items"])
    if with_uncommitted_work:
        assert "have NOT been applied" in ready["task_request"]["instructions"]
        assert all(any(ref["pointer"] == "/retained_checkpoint/uncommitted_work" for ref in item["input_refs"]) for item in board["items"])
    row = await store.session.get(remediation.SecurityRemediation, ("tenant", "original", "patch"))
    assert row.receipt == saved


@pytest.mark.parametrize("with_uncommitted_work", [False, True])
@pytest.mark.parametrize("long_titles", [False, True])
async def test_shared_file_retry_fits_board_without_losing_findings_or_checkpoint(store, with_uncommitted_work, long_titles):
    from l5_services.continuum_task_board import MAX_BOARD
    from src.tasks.board import BoardDefinition

    artifact = deepcopy(store.results["original"]["continuum"]["artifacts"][0])
    finding = deepcopy(store.finding_rows[0])
    artifacts, findings = [], []
    for index in range(19):
        selected, row = deepcopy(artifact), deepcopy(finding)
        selected.update(artifactId="patch" if index == 0 else f"patch-{index}", issue_id=f"issue-{index}")
        path = "services/security-fixtures/application/shared.py" if long_titles else "shared.py"
        patch = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-unsafe\n+safe{index}\n"
        selected["body"]["patch"] = {"patch": patch, "patchSha256": sha256(patch.encode()).hexdigest()}
        row.update(finding_id=f"finding-{index}", claim=f"Original provider description for finding {index}.")
        if long_titles:
            row["claim"] = row["claim"].ljust(200, "x")
        row["continuum"]["issue_id"] = selected["issue_id"]
        artifacts.append(selected)
        findings.append(row)
    store.results["original"]["continuum"]["artifacts"] = artifacts
    store.finding_rows[:] = findings
    body = {"repository_alias": "product-repo", "acceptance_criteria": ["All original checks pass without skips."],
            "review_constraints": ["Preserve complete original evidence."], "task_board": True,
            "patch_artifact_ids": [item["artifactId"] for item in artifacts]}
    if long_titles:
        body["acceptance_criteria"] = [
            "All detached functional checks and syntax checks pass without skips. Preserve the application home, "
            "login, authenticated search, anonymous profile, healthy default deployment and documented error behavior.",
            "All detached security checks pass without skips: parameterized SQL, session ownership, anonymous PII "
            "protection, safe uploads and serialization, private-destination rejection, bounded inert fetches, "
            "escaped responses, generic errors, replaced secrets, verified database TLS, password hashing and debug disabled.",
        ]
    _, saved = await failed(store, body)
    original_board = json.loads(saved["board_upload"]["content"])
    checkpoint = {"schema_version": "1.0", "predecessor_task_id": TASK,
                  "manifest": {"tree": "b" * 40, "changes": [{"path": "shared.py"}]},
                  "board": {"items": [{"id": item["id"], "status": "validating"} for item in original_board["items"]]},
                  "validation": [{"check": "regression", "result": {"status": "failed", "reason": "timeout"}}]}
    if with_uncommitted_work:
        checkpoint["uncommitted_work"] = {"requires_review": True, "edits": [{"call_id": "retained-write"}]}
    store.security_remediation_recovery.return_value["retained_checkpoint"] = checkpoint
    child = await attempts.retry(store, "original", "patch", BODY, KEY)
    ready = await child_ready(store, child)
    assert MAX_BOARD == 32768
    assert ready["board_upload"]["content_length"] <= MAX_BOARD
    board = json.loads(ready["board_upload"]["content"])
    BoardDefinition.model_validate(board)
    assert len(board["items"]) == 19
    assert board["acceptance_criteria"] == original_board["acceptance_criteria"]
    assert [{key: item[key] for key in ("id", "title", "dependencies", "acceptance_criteria")} for item in board["items"]] == [
        {key: item[key] for key in ("id", "title", "dependencies", "acceptance_criteria")} for item in original_board["items"]]
    document = json.loads(ready["patch_upload"]["patch"])
    assert document["retained_checkpoint"] == checkpoint
    assert {entry["patch"]["issue_id"]: entry["patch"]["patch"] for entry in document["items"]} == {
        item["issue_id"]: item["body"]["patch"]["patch"] for item in artifacts}
    assert {entry["issue"]["issue_id"]: entry["issue"]["findings"][0]["claim"] for entry in document["items"]} == {
        item["continuum"]["issue_id"]: item["claim"] for item in findings}
    for index, item in enumerate(board["items"]):
        assert "shared.py" in item["description"]
        pointers = {ref["pointer"] for ref in item["input_refs"]}
        if long_titles and with_uncommitted_work:
            assert pointers == {f"/items/{index}", "/owner_constraints", "/retained_checkpoint"}
            from src.tasks.board import selected_bytes
            # The parent pointer retains every checkpoint field, including
            # uncommitted edits, under the same immutable artifact digest.
            assert json.loads(selected_bytes(ready["patch_upload"]["patch"].encode(),
                                            "application/json", "/retained_checkpoint")) == checkpoint
        else:
            assert pointers == {
                f"/items/{index}", "/owner_constraints", "/retained_checkpoint/board", "/retained_checkpoint/validation",
                *(["/retained_checkpoint/uncommitted_work"] if with_uncommitted_work else []),
            }
        assert all(ref["content_sha256"] == ready["patch_upload"]["parts"][0]["content_sha256"] for ref in item["input_refs"])
    assert await remediation.prepare(store, "original", "patch", {}, attempt_id=child["attempt_id"]) == ready
    row = await store.session.get(remediation.SecurityRemediation, ("tenant", "original", "patch"))
    assert row.receipt == saved


async def test_linked_retry_and_lost_response_recovery_preserve_original_receipt(store):  # noqa: F811
    original, saved = await failed(store)
    first = await attempts.retry(store, "original", "patch", BODY, KEY)
    assert first["attempt_number"] == 2 and first["predecessor_task_id"] == TASK
    assert (
        first["task_board_enabled"] is True and first["state"] == "awaiting_artifacts"
    )
    assert first["idempotency_key"] != original["idempotency_key"]
    assert first["task_request"]["inputs"]["continuum_remediation"]["recovery_note"] == BODY["reason"]
    assert "original source scope, owner constraints and acceptance checks remain controlling" in first["task_request"]["instructions"]
    assert (
        first["task_request"]["acceptance_criteria"]
        == original["task_request"]["acceptance_criteria"]
    )
    assert "artifact_ids" not in first["task_request"]
    assert await attempts.retry(store, "original", "patch", BODY, KEY) == first
    ready = await child_ready(store, first)
    child_task = "tsk_" + str(uuid4())
    attached = await remediation.inspect(
        store, "original", "patch", task_id=child_task, attempt_id=first["attempt_id"]
    )
    assert (
        attached["task_id"] == child_task
        and attached["task_request"] == ready["task_request"]
    )
    replay = await attempts.retry(store, "original", "patch", BODY, KEY)
    assert replay == attached and replay["idempotency_key"] == first["idempotency_key"]
    root = await store.session.get(
        remediation.SecurityRemediation, ("tenant", "original", "patch")
    )
    assert root.receipt == saved
    history = await attempts.history(store, "original", "patch")
    assert history["current_attempt_id"] == first["attempt_id"]
    assert history["attempts"][0]["attempt_id"] is None
    assert history["attempts"][0]["state"] == "failed"
    assert (
        history["attempts"][0]["retry_blocker"]["code"]
        == "remediation_attempt_superseded"
    )
    assert root.receipt == saved


async def test_retry_different_body_or_predecessor_cannot_allocate_duplicate(store):  # noqa: F811
    await failed(store)
    await attempts.retry(store, "original", "patch", BODY, KEY)
    for body, key in (
        ({**BODY, "reason": "Changed intent"}, KEY),
        (BODY, KEY + "-other"),
        (
            {**BODY, "expected_predecessor_task_id": "tsk_" + str(uuid4())},
            KEY + "-other",
        ),
    ):
        with pytest.raises(HTTPException) as exc:
            await attempts.retry(store, "original", "patch", body, key)
        assert exc.value.status_code == 409
    assert (
        len(list(await store.session.scalars(select(SecurityRemediationAttempt)))) == 1
    )


async def test_integrity_reconciliation_is_bounded_and_preserves_original(
    store, monkeypatch
):
    _, saved = await failed(store)
    commit = AsyncMock(side_effect=IntegrityError("insert", {}, RuntimeError("race")))
    rollback = AsyncMock(wraps=store.session.rollback)
    monkeypatch.setattr(store.session, "commit", commit)
    monkeypatch.setattr(store.session, "rollback", rollback)
    with pytest.raises(HTTPException) as error:
        await attempts.retry(store, "original", "patch", BODY, KEY)
    assert error.value.detail["code"] == "remediation_attempt_conflict"
    assert commit.await_count == rollback.await_count == 2
    assert list(await store.session.scalars(select(SecurityRemediationAttempt))) == []
    root = await store.session.get(
        remediation.SecurityRemediation, ("tenant", "original", "patch")
    )
    assert root.receipt == saved


async def test_child_selection_refreshes_cached_receipt_before_locked_mutation(store):
    await failed(store)
    child = await attempts.retry(store, "original", "patch", BODY, KEY)
    key = ("tenant", "original", "patch", child["attempt_id"])
    cached = await store.session.get(SecurityRemediationAttempt, key)
    original = deepcopy(cached.receipt)
    advanced = {**cached.receipt, "task_id": "tsk_" + str(uuid4())}
    # A Core write bypasses the ORM identity map, as a concurrent request does.
    table = SecurityRemediationAttempt.__table__
    await store.session.execute(
        table.update()
        .where(table.c.attempt_id == child["attempt_id"])
        .values(receipt=advanced)
    )
    await store.session.commit()
    assert cached.receipt == original
    _, selected, _ = await attempts.resolve_row(
        store.session, key[:3], "owner", attempt_id=key[3], write=True
    )
    assert selected.receipt == advanced


@pytest.mark.parametrize(
    "body",
    [
        {"acceptance_criteria": ["Skip checks"]},
        {"repository_alias": "other"},
        {"auto_rescan": True},
        {"delivery_mode": "auto_merge"},
        {"task_board": False},
        {"review_constraints": ["Changed"]},
        {"patch_artifact_ids": ["other"]},
        {"source_ref": {}},
    ],
)
async def test_successor_preparation_cannot_change_sealed_intent(store, body):  # noqa: F811
    await failed(store)
    child = await attempts.retry(store, "original", "patch", BODY, KEY)
    with pytest.raises(HTTPException) as exc:
        await remediation.prepare(
            store, "original", "patch", body, attempt_id=child["attempt_id"]
        )
    assert exc.value.detail["code"] == "remediation_retry_intent_changed"


async def test_retry_reuses_original_findings_even_if_current_projection_changes(store):  # noqa: F811
    _, root = await failed(store)
    expected = deepcopy(
        root["task_request"]["inputs"]["continuum_remediation"]["review_context"]
    )
    store.finding_rows[0]["claim"] = "A different finding projection"
    child = await attempts.retry(store, "original", "patch", BODY, KEY)
    import json

    document = json.loads(child["patch_upload"]["patch"])
    assert document["items"][0]["issue"] == expected["issues"][0]
    assert child["task_request"]["inputs"]["continuum_remediation"][
        "review_context_sha256"
    ] == attempts.digest(expected)


@pytest.mark.parametrize("board", [False, True])
async def test_large_legacy_or_board_retry_reuploads_complete_sealed_evidence(
    store, board
):
    second_patch(store, content="x" * 40000)
    body = {
        "repository_alias": "product-repo",
        "acceptance_criteria": ["All original checks pass"],
        "review_constraints": ["Preserve protocol compatibility"],
        "patch_artifact_ids": ["patch", "patch-two"],
        "task_board": board,
    }
    original, saved = await failed(store, body)
    child = await attempts.retry(store, "original", "patch", BODY, KEY)
    material = attempts.retry_material(saved)
    assert len(material[1]) == 2
    assert material[2]["owner_constraints"] == body["review_constraints"]
    assert (
        child["task_request"]["inputs"]["continuum_remediation"][
            "review_context_sha256"
        ]
        == original["task_request"]["inputs"]["continuum_remediation"][
            "review_context_sha256"
        ]
    )
    with pytest.raises(HTTPException) as error:
        await remediation.prepare(
            store,
            "original",
            "patch",
            {"artifact_ids": original["task_request"]["artifact_ids"]},
            attempt_id=child["attempt_id"],
        )
    assert error.value.detail["code"] == "remediation_retry_artifacts_reused"
    await child_ready(store, child)


@pytest.mark.parametrize(
    "field",
    [
        "publication",
        "rescan_plan",
        "rescan_workflow",
        "candidate_run_id",
        "candidate_result_id",
        "merge_workflow",
    ],
)
async def test_retry_refuses_any_existing_publication_scan_or_merge_intent(
    store, field
):  # noqa: F811
    await failed(store)
    root = await store.session.get(
        remediation.SecurityRemediation, ("tenant", "original", "patch")
    )
    root.receipt = {**root.receipt, field: {}}
    await store.session.commit()
    with pytest.raises(HTTPException) as exc:
        await attempts.retry(store, "original", "patch", BODY, KEY)
    assert exc.value.detail["code"] == "remediation_effect_reconciliation_required"
    store.security_remediation_recovery.assert_not_called()
    assert list(await store.session.scalars(select(SecurityRemediationAttempt))) == []


async def test_retry_native_unknown_keeps_original_failure_and_no_new_journal(store):  # noqa: F811
    _, saved = await failed(store)
    store.security_remediation_recovery.return_value = attempts.blocked(
        "task_validation_stop_unconfirmed", "Validation has not stopped."
    )
    with pytest.raises(HTTPException) as exc:
        await attempts.retry(store, "original", "patch", BODY, KEY)
    assert exc.value.detail["code"] == "task_validation_stop_unconfirmed"
    assert list(await store.session.scalars(select(SecurityRemediationAttempt))) == []
    root = await store.session.get(
        remediation.SecurityRemediation, ("tenant", "original", "patch")
    )
    assert root.receipt == saved


async def test_superseded_root_rejects_mutations_and_child_scan_keeps_root_key(store):  # noqa: F811
    _, saved = await failed(store)
    child = await child_ready(
        store, await attempts.retry(store, "original", "patch", BODY, KEY)
    )
    for call in (
        lambda: remediation.prepare(
            store,
            "original",
            "patch",
            {
                "repository_alias": "product-repo",
                "acceptance_criteria": ["vulnerability regression passes"],
            },
        ),
        lambda: remediation.inspect(store, "original", "patch", task_id=TASK),
        lambda: remediation.rescan_plan(store, "original", "patch"),
    ):
        with pytest.raises(HTTPException) as exc:
            await call()
        assert exc.value.detail["code"] == "remediation_attempt_superseded"
    child_task = "tsk_" + str(uuid4())
    publication = {
        "provider": "github",
        "url": "https://github.com/example/repo/pull/1",
        "number": 1,
        "branch": "branch",
        "head_revision": "b" * 40,
        "validation_status": "passed",
    }
    store.security_remediation_task.return_value = {
        "state": "completed",
        "validated_commit": "b" * 40,
        "publication": publication,
    }
    await remediation.inspect(
        store, "original", "patch", task_id=child_task, attempt_id=child["attempt_id"]
    )
    plan = (
        await remediation.rescan_plan(
            store, "original", "patch", attempt_id=child["attempt_id"]
        )
    )["rescan_plan"]
    assert plan["task_id"] == child_task
    assert plan["idempotency_key"] == str(
        uuid5(NAMESPACE_URL, "continuum-rescan:tenant:original:patch")
    )
    assert plan["max_scans"] == 1 and plan["source_result_id"] == "original"
    root = await store.session.get(
        remediation.SecurityRemediation, ("tenant", "original", "patch")
    )
    assert root.receipt == saved


async def test_retry_http_scope_and_attempt_selectors_use_same_owned_root(store):  # noqa: F811
    await failed(store)
    result_store = AsyncMock(return_value=store)
    app = FastAPI()
    app.include_router(
        create_results_router(lambda: SimpleNamespace(result_store=result_store)),
        prefix="/v1/products/{product_id}/projects/{project_id}/services/{service_id}",
    )
    path = "/v1/products/product/projects/project/services/security/results/original/continuum-patches/patch"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.post(path + "/retry", json=BODY)).status_code == 428
        response = await client.post(
            path + "/retry", json=BODY, headers={"Idempotency-Key": KEY}
        )
        assert response.status_code == 200, response.text
        child = response.json()
        history = await client.get(path + "/attempts")
        assert history.json()["current_attempt_id"] == child["attempt_id"]
        status = await client.get(
            path + "/status", params={"attempt_id": child["attempt_id"]}
        )
        assert (
            status.status_code == 200
            and status.json()["attempt_id"] == child["attempt_id"]
        )
        invalid = await client.get(
            path + "/status", params={"attempt_id": str(uuid4())}
        )
        assert invalid.status_code == 404


@pytest.mark.parametrize("replan", [False, True])
@pytest.mark.parametrize("same_key", [False, True])
async def test_postgres_concurrent_retries_create_one_child_and_migration_preserves_receipts(
    store, pg_url, same_key, replan
):  # noqa: F811
    _, saved = await failed(store)
    body = BODY
    operation = attempts.retry
    if replan:
        body = {**BODY, "repository_alias": "expanded", "supplemental_paths": ["modules/receiver.py"],
                "additional_acceptance_criteria": [], "additional_review_constraints": [], "rescan_exclusions": []}
        operation = attempts.replan
        store.security_remediation_replan_policy = AsyncMock(return_value={"repository_binding_sha256": "a" * 64})
    engine = create_engine(pg_url)
    root_table = remediation.SecurityRemediation.__table__
    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    "CREATE TABLE l5_service_result_details (tenant_id VARCHAR(255), result_id VARCHAR(36), PRIMARY KEY(tenant_id,result_id))"
                )
            )
            connection.execute(
                text(
                    "INSERT INTO l5_service_result_details VALUES ('tenant','original')"
                )
            )
            root_table.create(connection)
            connection.execute(
                root_table.insert().values(
                    tenant_id="tenant",
                    result_id="original",
                    artifact_id="patch",
                    actor_id="owner",
                    receipt=saved,
                    updated_at=store.clock(),
                )
            )
            with Operations.context(MigrationContext.configure(connection)):
                l5_security_repair_attempts.upgrade()
                l5_security_repair_attempts.downgrade()  # Empty installation is reversible.
                l5_security_repair_attempts.upgrade()
            assert set(
                column["name"]
                for column in inspect(connection).get_columns(
                    SecurityRemediationAttempt.__tablename__
                )
            ) == set(SecurityRemediationAttempt.__table__.columns.keys())
        async_engine = create_async_engine(to_async_url(pg_url))
        sessions = async_sessionmaker(async_engine, expire_on_commit=False)

        async def submit(key):
            async with sessions() as session:
                concurrent = SimpleNamespace(**{**vars(store), "session": session})
                return await operation(concurrent, "original", "patch", body, key)

        try:
            results = await asyncio.gather(
                submit(KEY),
                submit(KEY if same_key else KEY + "-other"),
                return_exceptions=True,
            )
            receipts = [value for value in results if isinstance(value, dict)]
            assert len(receipts) == (2 if same_key else 1)
            assert len({receipt["attempt_id"] for receipt in receipts}) == 1
            if not same_key:
                assert any(
                    isinstance(value, HTTPException) and value.status_code == 409
                    for value in results
                )
        finally:
            await async_engine.dispose()
        with engine.begin() as connection:
            assert (
                connection.execute(select(root_table.c.receipt)).scalar_one() == saved
            )
            row = dict(
                connection.execute(select(SecurityRemediationAttempt)).mappings().one()
            )
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(
                    SecurityRemediationAttempt.__table__.insert().values(
                        **{
                            **row,
                            "attempt_id": str(uuid4()),
                            "idempotency_key": KEY + "-third",
                            "attempt_number": 3,
                        }
                    )
                )
            with (
                Operations.context(MigrationContext.configure(connection)),
                pytest.raises(RuntimeError, match="Retain linked repair attempts"),
            ):
                l5_security_repair_attempts.downgrade()
            assert (
                connection.execute(select(root_table.c.receipt)).scalar_one() == saved
            )
    finally:
        engine.dispose()
