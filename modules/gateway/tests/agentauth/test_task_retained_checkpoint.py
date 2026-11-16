"""Checkpoint bytes must be owned and tied to the latest native committed tree."""

import base64
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import rfc8785

from src.agentauth.task_retained_checkpoint import retained_checkpoint
from src.tasks.records import payload_digest
from src.tasks.store import _serialize
from tests.agentauth.test_task_recovery_eligibility import IDENTITY, TASK, inspect, state  # noqa: F401


@pytest.fixture
async def checkpoint(state):  # noqa: F811
    s = state
    binding = {"provider": "github", "repository": "org/repo", "repository_id": "123", "source_revision": "a" * 40}
    s.grant["repository_binding"] = {"alias": "repo", "binding": binding}
    manifest = {**binding, "schema_version": "1.0", "tree": "b" * 40, "local_head": "c" * 40, "base_tree": "d" * 40, "changes": []}
    raw = json.dumps(manifest).encode()
    ref = SimpleNamespace(
        artifact_id="art_fixture",
        task_id=TASK,
        tenant_id="tenant",
        owner_principal_id="human:owner",
        content_type="application/json",
        content_length=len(raw),
        content_sha256=hashlib.sha256(raw).hexdigest(),
    )
    artifacts = SimpleNamespace(load_artifact=Mock(return_value=ref), read_artifact=Mock(return_value=raw))
    s.job.update(
        phase="completed",
        request={"check": "check", "artifact_id": ref.artifact_id, "byte_length": len(raw), "content_sha256": ref.content_sha256},
        result={"commit": manifest["local_head"], "tree": manifest["tree"], "status": "failed"},
    )
    s.job["request_digest"] = payload_digest({"identity": IDENTITY, "request": s.job["request"]})
    s.put()
    commit = {
        **s.operation,
        "arrived_at": "TOOL#commit",
        "tool": "repository.commit",
        "claimed_at": "2026-01-01T00:59:59Z",
        "completed_at": "2026-01-01T01:00:00Z",
        "content": json.dumps({"result": {"status": "completed", "clean": True, "localHead": manifest["local_head"], "tree": manifest["tree"]}}),
    }
    s.client.put_item(TableName="requests", Item=_serialize(commit))
    proof = (await inspect(s))["proof"]
    args = dict(
        repository=s.repository,
        artifacts=artifacts,
        task_id=TASK,
        tenant="tenant",
        principal="human:owner",
        validation_table="validation",
        proof=proof,
    )
    return SimpleNamespace(base=s, args=args, ref=ref, manifest=manifest, commit=commit)


@pytest.mark.asyncio
async def test_failed_check_still_retains_tree_without_certifying_new_validation(checkpoint):
    s = checkpoint
    result = retained_checkpoint(**s.args)
    assert result["manifest"] == s.manifest
    assert result["validation"][0]["result"]["status"] == "failed"
    assert result["predecessor_task_id"] == TASK


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["owner", "task", "bytes", "proof", "later_write", "race"])
async def test_checkpoint_scope_and_inventory_changes_refuse(checkpoint, change):
    s = checkpoint
    if change == "owner":
        s.ref.owner_principal_id = "human:other"
    elif change == "task":
        s.ref.task_id = "other"
    elif change == "bytes":
        s.args["artifacts"].read_artifact.return_value = b"{}"
    elif change == "proof":
        s.args["proof"]["task_version"] += 1
    elif change == "later_write":
        s.base.client.put_item(
            TableName="requests",
            Item=_serialize({**s.commit, "arrived_at": "TOOL#write", "tool": "repository.write", "completed_at": "2026-01-01T01:01:00Z"}),
        )
        s.args["proof"] = (await inspect(s.base))["proof"]
    else:
        raw = s.args["artifacts"].read_artifact.return_value

        def mutate(**kwargs):
            s.base.task["version"] += 1
            return raw

        s.args["artifacts"].read_artifact.side_effect = mutate
    with pytest.raises(ValueError):
        retained_checkpoint(**s.args)


async def add_uncommitted_edit(s, *, old_text="original", replacement="repaired"):
    before = b"original code\n"
    s.manifest["changes"] = [{"path": "repair.py", "mode": "100644", "deleted": False, "content_base64": base64.b64encode(before).decode()}]
    raw = json.dumps(s.manifest).encode()
    s.ref.content_length, s.ref.content_sha256 = len(raw), hashlib.sha256(raw).hexdigest()
    s.args["artifacts"].read_artifact.return_value = raw
    s.base.job["request"].update(byte_length=len(raw), content_sha256=s.ref.content_sha256)
    s.base.job["request_digest"] = payload_digest({"identity": IDENTITY, "request": s.base.job["request"]})
    s.base.put()
    arguments = {"path": "repair.py", "content": replacement, "expected_sha256": hashlib.sha256(before).hexdigest()}
    if old_text is not None:
        arguments["old_text"] = old_text
    binding = {
        "turn_id": "first",
        "call_id": "native-write",
        "tool": "repository.write",
        "arguments_json": rfc8785.dumps(arguments).decode(),
        **{key: IDENTITY[key] for key in ("invocation_id", "generation", "runtime_attempt_id")},
    }
    after = before.decode().replace(old_text, replacement, 1).encode() if old_text is not None else replacement.encode()
    row = {
        **s.commit,
        **binding,
        "arrived_at": "TOOL#write",
        "is_error": False,
        "request_digest": payload_digest(binding),
        "claimed_at": "2026-01-01T01:00:01Z",
        "completed_at": "2026-01-01T01:00:02Z",
        "content": json.dumps({"result": {"path": "repair.py", "status": "completed", "sha256": hashlib.sha256(after).hexdigest()}}),
    }
    s.base.client.put_item(TableName="requests", Item=_serialize(row))
    s.args["proof"] = (await inspect(s.base))["proof"]
    return row


@pytest.mark.asyncio
@pytest.mark.parametrize("old_text", ["original", None])
async def test_confirmed_uncommitted_edit_is_retained_for_review_not_restored(checkpoint, old_text):
    s = checkpoint
    row = await add_uncommitted_edit(s, old_text=old_text)
    result = retained_checkpoint(**s.args)
    assert result["manifest"] == s.manifest
    assert base64.b64decode(result["manifest"]["changes"][0]["content_base64"]) == b"original code\n"
    assert result["validation"][0]["result"]["commit"] == s.manifest["local_head"]
    tail = result["uncommitted_work"]
    assert tail["applied_to_checkpoint"] is False and tail["requires_review"] is True
    assert tail["edits"] == [
        {
            "call_id": row["call_id"],
            "operation_sha256": payload_digest(row),
            "arguments": json.loads(row["arguments_json"]),
            "result": json.loads(row["content"])["result"],
        }
    ]


@pytest.mark.asyncio
async def test_multiple_confirmed_edits_preserve_the_original_tree_and_order(checkpoint):
    s = checkpoint
    first = await add_uncommitted_edit(s)
    arguments = {
        "path": "repair.py",
        "content": "finished",
        "old_text": "repaired",
        "expected_sha256": json.loads(first["content"])["result"]["sha256"],
    }
    second = {
        **first,
        "arrived_at": "TOOL#second-write",
        "call_id": "second-write",
        "arguments_json": rfc8785.dumps(arguments).decode(),
        "claimed_at": "2026-01-01T01:00:03Z",
        "completed_at": "2026-01-01T01:00:04Z",
        "content": json.dumps({"result": {"path": "repair.py", "status": "completed", "sha256": hashlib.sha256(b"finished code\n").hexdigest()}}),
    }
    second["request_digest"] = payload_digest(
        {key: second[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
    )
    s.base.client.put_item(TableName="requests", Item=_serialize(second))
    s.args["proof"] = (await inspect(s.base))["proof"]
    result = retained_checkpoint(**s.args)
    assert result["manifest"] == s.manifest
    assert [edit["call_id"] for edit in result["uncommitted_work"]["edits"]] == [first["call_id"], second["call_id"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["missing_source", "stale_hash", "result_hash", "request_digest", "ambiguous_text", "overlap", "unknown", "error"])
async def test_uncommitted_edit_requires_exact_source_order_and_confirmed_bytes(checkpoint, change):
    s = checkpoint
    row = await add_uncommitted_edit(s)
    arguments = json.loads(row["arguments_json"])
    if change == "missing_source":
        arguments["path"] = "unretained.py"
    elif change == "stale_hash":
        arguments["expected_sha256"] = "0" * 64
    elif change == "ambiguous_text":
        arguments["old_text"] = "i"
    elif change == "result_hash":
        value = json.loads(row["content"])
        value["result"]["sha256"] = "0" * 64
        row["content"] = json.dumps(value)
    elif change == "overlap":
        row["claimed_at"] = s.commit["claimed_at"]
    elif change == "unknown":
        row["operation_status"] = "unknown"
    elif change == "error":
        row["is_error"] = True
    row["arguments_json"] = rfc8785.dumps(arguments).decode()
    row["request_digest"] = (
        payload_digest(
            {key: row[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
        )
        if change != "request_digest"
        else "0" * 64
    )
    s.base.client.put_item(TableName="requests", Item=_serialize(row))
    result = await inspect(s.base)
    if result.get("allowed"):
        s.args["proof"] = result["proof"]
    with pytest.raises(ValueError):
        retained_checkpoint(**s.args)
