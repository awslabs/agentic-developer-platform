"""Intrinsic board tools retain live owner, frozen grant and artifact bindings."""

import hashlib
import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from src.agentauth.task_tool_routes import authorize_tool
from src.tasks.errors import TaskApiError
from src.tasks.internal_board import execute
from src.tasks.read_store import ArtifactRecord, TaskStoreError
from src.tasks.store import _protected_grant_digest
from tests.agentauth.test_task_tool_authorization import authority  # noqa: F401
from tests.tasks.test_board import ARTIFACT, NOW, initial


@pytest.mark.parametrize("fault", [None, "unfrozen", "unvalidated", "foreign_ref", "revoked", "cancelled"])
def test_own_board_tools_are_frozen_not_selected_by_task_text(authority, fault):  # noqa: F811
    a = authority
    board = initial()
    a.task.update(
        task_board=board,
        artifact_ids=[ARTIFACT],
        input_payload={"inputs": {"task_board": {"artifact_id": ARTIFACT, "content_sha256": board["content_sha256"], "version": 1}}},
    )
    a.task["tool_grants"] = ["task_board.read"]
    a.grant["tool_grants"] = ["task_board.read"]
    a.task["grant_digest"] = _protected_grant_digest(a.grant)
    if fault == "unfrozen":
        a.task["tool_grants"] = []
    elif fault == "unvalidated":
        del a.task["task_board"]
    elif fault == "foreign_ref":
        a.task["input_payload"]["inputs"]["task_board"]["content_sha256"] = "b" * 64
    elif fault == "revoked":
        a.policy["status"] = "revoked"
    elif fault == "cancelled":
        a.task["state"] = "cancel_requested"
    if fault:
        with pytest.raises(HTTPException):
            authorize_tool(a.repo, a.policies, a.identity, "task_board.read", env=a.env)
    else:
        assert authorize_tool(a.repo, a.policies, a.identity, "task_board.read", env=a.env)["identity"]["task_id"] == a.identity.task_id
        with pytest.raises(HTTPException):
            authorize_tool(a.repo, a.policies, a.identity, "repository.write", env=a.env)


def fixture():
    identity = SimpleNamespace(
        task_id="tsk_10000000-0000-4000-8000-000000000001",
        tenant="tenant",
        canonical_principal="owner",
        invocation_id="10000000-0000-4000-8000-000000000003",
        generation=1,
        runtime_attempt_id="10000000-0000-4000-8000-000000000005",
    )
    data = json.dumps({"findings": [{"description": "x" * 100000}, {"description": "another"}]}).encode()
    record = ArtifactRecord(
        artifact_id=ARTIFACT,
        version=1,
        tenant_id=identity.tenant,
        owner_principal_id=identity.canonical_principal,
        content_type="application/json",
        content_sha256=hashlib.sha256(data).hexdigest(),
        content_length=len(data),
        created_at=NOW,
        expires_at="",
        task_id=identity.task_id,
    )
    task = {
        "scope": {"tenant": identity.tenant, "canonical_principal": identity.canonical_principal},
        "artifact_ids": [ARTIFACT],
        "task_board": initial(),
    }
    store = SimpleNamespace(
        repository=SimpleNamespace(read_task=Mock(return_value=task), _get=Mock(return_value=None)),
        load_artifact=Mock(return_value=record),
        read_artifact=Mock(return_value=data),
    )
    run = {"task_id": identity.task_id, "invocation_id": identity.invocation_id, "generation": 1}
    body = {
        "schema_version": "1.0",
        "operation": "read_range",
        "run": run,
        "artifact_id": ARTIFACT,
        "content_sha256": record.content_sha256,
        "pointer": "/findings/0/description",
        "offset": 0,
        "limit": 12288,
    }
    return store, identity, body


def test_large_artifact_is_read_incrementally_without_inlining_other_findings(contract):
    store, identity, body = fixture()
    chunks = []
    while True:
        result = execute(store, identity, body)
        assert contract(body, "internal-adapters.schema.json#/$defs/artifact_request") == []
        assert contract(result, "internal-adapters.schema.json#/$defs/artifact_response") == []
        assert result["content_sha256"] == body["content_sha256"]
        assert result["version"] == 1
        assert result["selected_byte_length"] == 100000
        assert "another" not in result["content"]
        chunks.append(result["content"])
        if result["next_offset"] is None:
            break
        body["offset"] = result["next_offset"]
    assert "".join(chunks) == "x" * 100000


@pytest.mark.parametrize("fault", ["unattached", "foreign_owner", "foreign_task", "corrupt_bytes", "malformed_json"])
def test_artifact_read_has_no_cross_scope_or_digest_fallback(fault):
    store, identity, body = fixture()
    if fault == "unattached":
        store.repository.read_task.return_value["artifact_ids"] = []
    elif fault == "foreign_owner":
        store.load_artifact.return_value = replace(store.load_artifact.return_value, owner_principal_id="other")
    elif fault == "foreign_task":
        store.load_artifact.return_value = replace(store.load_artifact.return_value, task_id="other")
    elif fault == "corrupt_bytes":
        store.read_artifact.return_value = b"corrupt"
    elif fault == "malformed_json":
        content = b"{"
        digest = hashlib.sha256(content).hexdigest()
        store.read_artifact.return_value = content
        store.load_artifact.return_value = replace(store.load_artifact.return_value, content_sha256=digest, content_length=len(content))
        body["content_sha256"] = digest
    with pytest.raises((TaskApiError, TaskStoreError)):
        execute(store, identity, body)


@pytest.mark.parametrize("fault", ["wrong_digest", "malformed_digest", "missing_pointer", "out_of_range"])
def test_read_input_refusal_can_be_corrected_without_weakening_integrity(contract, fault):
    from src.tasks.records import payload_digest

    store, identity, original = fixture()
    body = deepcopy(original)
    if fault == "wrong_digest":
        body["content_sha256"] = "b" * 64
    elif fault == "malformed_digest":
        body["content_sha256"] += body["content_sha256"][16:32]
    elif fault == "missing_pointer":
        body["pointer"] = "/missing"
    else:
        body["offset"] = 100001
    before = deepcopy(store.repository.read_task.return_value)
    result = execute(store, identity, body)
    assert result["status"] == "rejected" and result["code"] == "task_artifact_read_rejected"
    assert result["operation_started"] is False and result["request_digest"] == payload_digest(body)
    assert "content" not in result and "content_sha256" not in result
    assert contract(result, "internal-adapters.schema.json#/$defs/artifact_response") == []
    assert store.repository.read_task.return_value == before
    if "digest" in fault:
        store.read_artifact.assert_not_called()
    assert execute(store, identity, original)["content"] == "x" * 12288


def test_board_page_uses_snapshot_not_user_overwrite():
    store, identity, body = fixture()
    task = store.repository.read_task.return_value
    saved = deepcopy(task["task_board"])
    result = execute(store, identity, {"schema_version": "1.0", "operation": "board_read", "run": body["run"], "offset": 0, "limit": 1})
    assert result["task_board"]["items"] == saved["items"][:1]
    assert result["task_board"]["next_offset"] == 1
    assert task["task_board"] == saved


def test_artifact_inventory_paginates_without_omitting_input_or_result_evidence(contract):
    store, identity, body = fixture()
    records = {
        f"art_10000000-0000-4000-8000-{number:012d}": replace(
            store.load_artifact.return_value, artifact_id=f"art_10000000-0000-4000-8000-{number:012d}"
        )
        for number in range(70)
    }
    identifiers = list(records)
    task = store.repository.read_task.return_value
    task.update(artifact_ids=identifiers[:4], result_artifact_ids=identifiers[4:])
    store.load_artifact.side_effect = lambda *, artifact_id: records[artifact_id]
    request = {"schema_version": "1.0", "operation": "list", "run": body["run"], "offset": 0, "limit": 32}
    collected = []
    page_sizes = []
    while True:
        result = execute(store, identity, request)
        assert contract(request, "internal-adapters.schema.json#/$defs/artifact_request") == []
        assert contract(result, "internal-adapters.schema.json#/$defs/artifact_response") == []
        assert result["offset"] == len(collected)
        assert len(json.dumps(result, separators=(",", ":")).encode()) <= 24576
        collected.extend(item["artifact_id"] for item in result["artifacts"])
        page_sizes.append(len(result["artifacts"]))
        if result["next_offset"] is None:
            break
        request["offset"] = result["next_offset"]
    assert collected == identifiers
    assert page_sizes == [32, 32, 6]


@pytest.mark.parametrize(("offset", "limit"), [(True, 1), (0, True), (-1, 1), (2, 1), (0, 0), (0, 33)])
def test_artifact_inventory_refuses_invalid_bounds(offset, limit):
    store, identity, body = fixture()
    with pytest.raises(TaskApiError):
        execute(store, identity, {"schema_version": "1.0", "operation": "list", "run": body["run"], "offset": offset, "limit": limit})


def test_missing_evidence_pointer_refuses_entire_batch_before_store_commit():
    store, identity, body = fixture()
    store.repository.append_report = Mock()
    reference = {"artifact_id": ARTIFACT, "content_sha256": body["content_sha256"], "pointer": "/findings/0"}
    changes = [
        {"item_id": "first", "status": "in_progress", "activity": "First update", "evidence_refs": [reference]},
        {"item_id": "second", "status": "in_progress", "activity": "Invalid evidence", "evidence_refs": [{**reference, "pointer": "/missing"}]},
    ]
    rejected = execute(
        store,
        identity,
        {
            "schema_version": "1.0",
            "operation": "board_update",
            "run": body["run"],
            "report_id": "10000000-0000-4000-8000-000000000008",
            "expected_revision": 1,
            "updates": changes,
        },
    )
    assert rejected["status"] == "rejected" and rejected["operation_started"] is False
    store.repository.append_report.assert_not_called()


@pytest.mark.parametrize("failure", ["prior_report", "read_failure", "corrupt_board", "post_commit_failure", "corrupt_artifact"])
def test_preflight_refusal_never_hides_native_uncertainty(failure):
    store, identity, body = fixture()
    ref = {"artifact_id": ARTIFACT, "content_sha256": "a" * 60}
    request = {
        "schema_version": "1.0",
        "operation": "board_update",
        "run": body["run"],
        "report_id": "10000000-0000-4000-8000-000000000008",
        "expected_revision": 1,
        "updates": [{"item_id": "first", "status": "in_progress", "activity": "Starting", "evidence_refs": [ref]}],
    }
    store.repository.append_report = Mock()
    if failure == "prior_report":
        store.repository._get.return_value = {"sequence": 2}
    elif failure == "read_failure":
        store.repository._get.side_effect = TaskStoreError("read unavailable")
    elif failure == "corrupt_board":
        store.repository.read_task.return_value["task_board"]["revision"] = "bad"
    else:
        ref["content_sha256"] = body["content_sha256"]
        if failure == "post_commit_failure":
            store.repository.append_report.return_value = {"sequence": 2}
            store.repository.read_events = Mock(side_effect=ValueError("stored event cannot be decoded"))
        else:
            ref["pointer"] = "/findings"
            store.read_artifact.return_value = b"corrupt"
    with pytest.raises((TaskApiError, TaskStoreError)):
        execute(store, identity, request)
    if failure == "post_commit_failure":
        store.repository.append_report.assert_called_once()
    else:
        store.repository.append_report.assert_not_called()
