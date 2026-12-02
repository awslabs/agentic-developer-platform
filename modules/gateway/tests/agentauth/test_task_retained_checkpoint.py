"""Checkpoint bytes must be owned and tied to the latest native committed tree."""

import base64
import hashlib
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import rfc8785

from src.agentauth.task_retained_checkpoint import _replay_writes, retained_checkpoint
from src.tasks.records import payload_digest
from src.tasks.store import _serialize
from tests.agentauth.test_task_recovery_eligibility import IDENTITY, TASK, inspect, state  # noqa: F401


def refused_write(base, *, reason="Workspace file exceeds edit bound"):
    arguments = {"path": "src/app.js", "content": "replacement", "old_text": "original", "expected_sha256": "a" * 64}
    binding = {
        "turn_id": "turn",
        "call_id": "refused-write",
        "tool": "repository.write",
        "arguments_json": rfc8785.dumps(arguments).decode(),
        **{key: IDENTITY[key] for key in ("invocation_id", "generation", "runtime_attempt_id")},
    }
    return {
        **base.operation,
        **binding,
        "arrived_at": "TOOL#refused-write",
        "operation_status": "confirmed",
        "is_error": False,
        "request_digest": payload_digest(binding),
        "claimed_at": "2026-01-01T01:00:01Z",
        "completed_at": "2026-01-01T01:00:02Z",
        "content": json.dumps({"result": {"status": "rejected", "reason": reason}}),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "post_write_refusal", "unknown_reason", "completed", "extra_result", "digest", "is_error", "commit"])
async def test_pre_write_refusal_needs_no_checkpoint_but_unknown_effects_stay_blocked(state, fault):  # noqa: F811
    row = refused_write(state)
    if fault in {"post_write_refusal", "unknown_reason"}:
        row["content"] = json.dumps(
            {"result": {"status": "rejected", "reason": "workspace_result_exceeds_bound" if fault == "post_write_refusal" else "unknown"}}
        )
    elif fault == "completed":
        row["content"] = json.dumps({"result": {"status": "completed", "reason": "Workspace file exceeds edit bound"}})
    elif fault == "extra_result":
        row["content"] = json.dumps({"result": {"status": "rejected", "reason": "Workspace file exceeds edit bound", "partial_write": True}})
    elif fault == "digest":
        row["request_digest"] = "0" * 64
    elif fault == "is_error":
        row["is_error"] = True
    elif fault == "commit":
        row["tool"] = "repository.commit"
    state.client.put_item(TableName="requests", Item=_serialize(row))
    proof = (await inspect(state))["proof"]
    before = state.client.scan(TableName="requests")["Items"]
    artifacts = Mock()
    args = dict(
        repository=state.repository,
        artifacts=artifacts,
        task_id=TASK,
        tenant="tenant",
        principal="human:owner",
        validation_table="validation",
        proof=proof,
    )
    if fault is None:
        assert retained_checkpoint(**args) is None
    else:
        with pytest.raises((ValueError, KeyError, TypeError)):
            retained_checkpoint(**args)
    assert state.client.scan(TableName="requests")["Items"] == before
    artifacts.load_artifact.assert_not_called()
    state.budget.settle_admission.assert_not_called()


def test_large_file_fragment_retention_requires_exact_native_digest():
    before = b"x" * 50000 + b"original"
    after = b"x" * 50000 + b"fixed"
    manifest = {"changes": [{"path": "large.py", "deleted": False, "mode": "100644", "content_base64": base64.b64encode(before).decode()}]}
    args = {"path": "large.py", "old_text": "original", "content": "fixed", "expected_sha256": hashlib.sha256(before).hexdigest()}
    binding = {
        "tool": "repository.write",
        "arguments_json": rfc8785.dumps(args).decode(),
        "turn_id": "turn",
        "call_id": "call",
        "invocation_id": "invocation",
        "generation": 1,
        "runtime_attempt_id": "attempt",
    }
    row = {
        **binding,
        "operation_status": "confirmed",
        "is_error": False,
        "request_digest": payload_digest(binding),
        "content": json.dumps({"result": {"status": "completed", "path": "large.py", "sha256": hashlib.sha256(after).hexdigest()}}),
    }
    files, evidence = _replay_writes(manifest, [row])
    assert files == {"large.py": after} and evidence["requires_review"] is True
    row["content"] = json.dumps({"result": {"status": "completed", "path": "large.py", "sha256": "0" * 64}})
    with pytest.raises(ValueError, match="confirmed bytes"):
        _replay_writes(manifest, [row])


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
async def test_refused_write_after_a_commit_keeps_the_confirmed_checkpoint(checkpoint):
    s = checkpoint
    s.base.client.put_item(TableName="requests", Item=_serialize(refused_write(s.base)))
    s.args["proof"] = (await inspect(s.base))["proof"]
    result = retained_checkpoint(**s.args)
    assert result["manifest"] == s.manifest
    assert "uncommitted_work" not in result
    assert result["validation"][0]["result"]["status"] == "failed"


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


def seal_operation(row, *, arguments=None, result=None):
    if arguments is not None:
        row["arguments_json"] = rfc8785.dumps(arguments).decode()
    if result is not None:
        row["content"] = json.dumps({"result": result})
    row["request_digest"] = payload_digest(
        {key: row[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
    )
    return row


def seal_input(s):
    raw = json.dumps(s.document).encode()
    s.ref.content_length, s.ref.content_sha256 = len(raw), hashlib.sha256(raw).hexdigest()
    s.args["artifacts"].read_artifact.return_value = raw
    pointer = {
        "schema_version": "1.0",
        "artifact_id": s.ref.artifact_id,
        "content_sha256": s.ref.content_sha256,
        "pointer": "/retained_checkpoint/manifest",
        "tree": s.manifest["tree"],
    }
    request = {
        "instructions": "Continue the retained repair and run every enrolled check.",
        "inputs": {"repository_binding": "repo", "repository_checkpoint": pointer},
        "artifact_ids": [s.ref.artifact_id],
        "acceptance_criteria": ["All checks pass on the final tree"],
    }
    digest = payload_digest(request)
    ref = {"artifact_id": s.ref.artifact_id, "content_sha256": s.ref.content_sha256, "version": 1}
    s.base.task.update(
        input_payload=request,
        input_reference={"record_type": "TASK", "input_digest": digest, "artifact_refs": [ref]},
        artifact_ids=[s.ref.artifact_id],
        request_digest=digest,
    )
    s.base.grant.update(
        input={
            **deepcopy({key: request[key] for key in ("instructions", "inputs", "acceptance_criteria")}),
            "artifacts": [ref | {"content_type": "application/json"}],
            "input_digest": digest,
        },
        request_digest=digest,
    )


async def refresh_derived(s):
    for row in (s.write, s.commit, s.witness, s.source):
        s.base.client.put_item(TableName="requests", Item=_serialize(row))
    observed = await inspect(s.base)
    if observed.get("allowed"):
        s.args["proof"] = observed["proof"]


@pytest.fixture
async def restored(checkpoint):  # noqa: F811
    s = checkpoint
    s.write = await add_uncommitted_edit(s)
    s.manifest["changes"].extend(
        [
            {"path": "removed.txt", "mode": "100644", "deleted": True, "content_base64": None},
            {"path": "script.sh", "mode": "100755", "deleted": False, "content_base64": base64.b64encode(b"echo retained\n").decode()},
        ]
    )
    s.history = [{"check": "regression", "result": deepcopy(s.base.job["result"])}]
    s.document = {"retained_checkpoint": {"manifest": s.manifest, "validation": s.history}}
    s.ref.version = 1
    seal_input(s)
    result = {
        "status": "completed",
        "clean": True,
        "provider": "github",
        "repository": "org/repo",
        "sourceRevision": "a" * 40,
        "localHead": "e" * 40,
        "tree": "f" * 40,
    }
    s.commit = seal_operation(
        {
            **s.write,
            "arrived_at": "TOOL#commit",
            "tool": "repository.commit",
            "call_id": "native-commit",
            "claimed_at": "2026-01-01T01:00:03Z",
            "completed_at": "2026-01-01T01:00:04Z",
        },
        arguments={"message": "Finish retained repair"},
        result=result,
    )
    s.witness = seal_operation(
        {
            **s.write,
            "arrived_at": "TOOL#state",
            "tool": "repository.state",
            "call_id": "restored-state",
            "claimed_at": "2026-01-01T00:59:58Z",
            "completed_at": "2026-01-01T00:59:59Z",
        },
        arguments={},
        # A restore creates a new local commit with exactly the ancestor tree.
        result=result | {"localHead": "9" * 40, "tree": s.manifest["tree"]},
    )
    binding = {"identity": deepcopy(IDENTITY), "repository_binding": deepcopy(s.base.grant["repository_binding"])}
    s.source = {
        "event_id": s.commit["event_id"],
        "arrived_at": "SOURCE#" + payload_digest(binding),
        "record_type": "TASK_SOURCE",
        "schema_version": "1.0",
        "binding": binding,
        "commit": "a" * 40,
    }
    s.base.client.delete_item(TableName="validation", Key=_serialize({key: s.base.job[key] for key in ("event_id", "arrived_at")}))
    s.base.native["validation_operation_count"] = 0
    s.base.client.put_item(TableName="validation", Item=_serialize(s.base.native))
    await refresh_derived(s)
    return s


@pytest.mark.asyncio
async def test_restored_then_committed_bytes_survive_failure_before_fresh_validation(restored):
    s = restored
    original = s.args["artifacts"].read_artifact.return_value
    result = retained_checkpoint(**s.args)
    manifest = result["manifest"]
    assert base64.b64decode(manifest["changes"][0]["content_base64"]) == b"repaired code\n"
    assert manifest["changes"][1:] == s.manifest["changes"][1:]
    assert manifest["base_tree"] == s.manifest["base_tree"]
    assert manifest["local_head"] == "e" * 40 and manifest["tree"] == "f" * 40
    assert result["validation"] == [s.history[0] | {"historical": True}]
    assert result["requires_fresh_validation"] is True
    assert "artifact_id" not in result and "content_sha256" not in result
    provenance = result["provenance"]
    assert provenance["ancestor"] == s.base.grant["input"]["inputs"]["repository_checkpoint"] | {
        "byte_length": len(original),
        "manifest_sha256": payload_digest(s.manifest),
    }
    assert provenance["restored_state"]["operation_sha256"] == payload_digest(s.witness)
    assert provenance["commits"][0]["operation_sha256"] == payload_digest(s.commit)
    assert provenance["edits"][0]["operation_sha256"] == payload_digest(s.write)
    assert provenance["manifest_sha256"] == payload_digest(manifest)
    assert "uncommitted_work" not in result
    assert s.args["artifacts"].read_artifact.return_value == original
    assert base64.b64decode(s.manifest["changes"][0]["content_base64"]) == b"original code\n"


@pytest.mark.asyncio
async def test_read_only_artifact_inventory_preserves_checkpoint_recovery(restored):
    s = restored
    inventory = seal_operation(
        {**s.witness, "arrived_at": "TOOL#artifacts-list", "call_id": "artifacts-list", "tool": "task_artifacts.list"},
        arguments={},
        result={"artifacts": []},
    )
    s.base.client.put_item(TableName="requests", Item=_serialize(inventory))
    await refresh_derived(s)
    assert retained_checkpoint(**s.args)["manifest"]["tree"] == "f" * 40


@pytest.mark.asyncio
async def test_derived_checkpoint_keeps_later_uncommitted_work_separate(restored):
    s = restored
    arguments = json.loads(s.write["arguments_json"])
    arguments.update(old_text="repaired", content="finished", expected_sha256=hashlib.sha256(b"repaired code\n").hexdigest())
    tail = seal_operation(
        {**s.write, "arrived_at": "TOOL#tail", "call_id": "tail", "claimed_at": "2026-01-01T01:00:05Z", "completed_at": "2026-01-01T01:00:06Z"},
        arguments=arguments,
        result={"status": "completed", "path": "repair.py", "sha256": hashlib.sha256(b"finished code\n").hexdigest()},
    )
    s.base.client.put_item(TableName="requests", Item=_serialize(tail))
    await refresh_derived(s)
    result = retained_checkpoint(**s.args)
    assert base64.b64decode(result["manifest"]["changes"][0]["content_base64"]) == b"repaired code\n"
    assert result["uncommitted_work"]["applied_to_checkpoint"] is False
    assert result["uncommitted_work"]["edits"][0]["operation_sha256"] == payload_digest(tail)
    assert len(result["provenance"]["edits"]) == 1


@pytest.mark.asyncio
async def test_derived_checkpoint_replays_multiple_committed_edits_in_order(restored):
    s = restored
    arguments = json.loads(s.write["arguments_json"])
    arguments.update(old_text="repaired", content="finished", expected_sha256=hashlib.sha256(b"repaired code\n").hexdigest())
    second_write = seal_operation(
        {
            **s.write,
            "arrived_at": "TOOL#second-write",
            "call_id": "second-write",
            "claimed_at": "2026-01-01T01:00:05Z",
            "completed_at": "2026-01-01T01:00:06Z",
        },
        arguments=arguments,
        result={"status": "completed", "path": "repair.py", "sha256": hashlib.sha256(b"finished code\n").hexdigest()},
    )
    second_commit = seal_operation(
        {
            **s.commit,
            "arrived_at": "TOOL#second-commit",
            "call_id": "second-commit",
            "claimed_at": "2026-01-01T01:00:07Z",
            "completed_at": "2026-01-01T01:00:08Z",
        },
        result=json.loads(s.commit["content"])["result"] | {"tree": "2" * 40, "localHead": "1" * 40},
    )
    for row in (second_write, second_commit):
        s.base.client.put_item(TableName="requests", Item=_serialize(row))
    await refresh_derived(s)
    result = retained_checkpoint(**s.args)
    assert base64.b64decode(result["manifest"]["changes"][0]["content_base64"]) == b"finished code\n"
    assert result["manifest"]["tree"] == "2" * 40
    assert [edit["call_id"] for edit in result["provenance"]["edits"]] == [s.write["call_id"], second_write["call_id"]]
    assert [commit["call_id"] for commit in result["provenance"]["commits"]] == [s.commit["call_id"], second_commit["call_id"]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    ["owner", "task", "tenant", "version", "bytes", "input_digest", "grant_input", "attachment", "reference", "pointer", "source", "source_binding"],
)
async def test_derived_checkpoint_requires_exact_owned_input_and_source(restored, fault):
    s = restored
    if fault in {"owner", "task", "tenant", "version"}:
        setattr(s.ref, {"owner": "owner_principal_id", "task": "task_id", "tenant": "tenant_id", "version": "version"}[fault], "other")
    elif fault == "bytes":
        s.args["artifacts"].read_artifact.return_value = b"{}"
    elif fault == "input_digest":
        s.base.task["request_digest"] = "0" * 64
    elif fault == "grant_input":
        s.base.grant["input"]["inputs"]["repository_checkpoint"]["tree"] = "0" * 40
    elif fault == "attachment":
        s.base.task["artifact_ids"] = []
    elif fault == "reference":
        s.base.task["input_reference"]["artifact_refs"] = []
    elif fault == "pointer":
        # Re-seal the admitted request to test pointer/manifest binding itself.
        s.base.task["input_payload"]["inputs"]["repository_checkpoint"]["tree"] = "0" * 40
        s.base.grant["input"]["inputs"] = deepcopy(s.base.task["input_payload"]["inputs"])
        digest = payload_digest(s.base.task["input_payload"])
        s.base.task["request_digest"] = s.base.grant["request_digest"] = digest
        s.base.grant["input"]["input_digest"] = s.base.task["input_reference"]["input_digest"] = digest
    elif fault == "source":
        s.source["commit"] = "0" * 40
    else:
        s.source["binding"]["identity"]["runtime_attempt_id"] = "other"
    await refresh_derived(s)
    with pytest.raises(ValueError):
        retained_checkpoint(**s.args)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "witness_missing",
        "witness_dirty",
        "witness_tree",
        "witness_source",
        "witness_digest",
        "witness_arguments",
        "witness_late",
        "commit_digest",
        "commit_error",
        "commit_source",
        "commit_tree",
        "commit_message",
        "overlap",
        "backwards",
        "unknown_effect",
    ],
)
async def test_derived_checkpoint_requires_native_witness_and_ordered_commit(restored, fault):
    s = restored
    if fault.startswith("witness_"):
        result = json.loads(s.witness["content"])["result"]
        if fault == "witness_missing":
            s.witness["tool"] = "repository.read"
        elif fault == "witness_dirty":
            result["clean"] = False
        elif fault == "witness_tree":
            result["tree"] = "0" * 40
        elif fault == "witness_source":
            result["sourceRevision"] = "0" * 40
        elif fault == "witness_digest":
            s.witness["request_digest"] = "0" * 64
        elif fault == "witness_arguments":
            seal_operation(s.witness, arguments={"unexpected": True})
        else:
            s.witness.update(claimed_at="2026-01-01T01:00:05Z", completed_at="2026-01-01T01:00:06Z")
        s.witness["content"] = json.dumps({"result": result})
    elif fault.startswith("commit_"):
        result = json.loads(s.commit["content"])["result"]
        if fault == "commit_digest":
            s.commit["request_digest"] = "0" * 64
        elif fault == "commit_error":
            s.commit["is_error"] = True
        elif fault == "commit_source":
            result["repository"] = "other/repo"
        elif fault == "commit_tree":
            result["tree"] = "malformed"
        else:
            seal_operation(s.commit, arguments={"message": ""})
        s.commit["content"] = json.dumps({"result": result})
    elif fault == "overlap":
        s.commit["claimed_at"] = s.write["claimed_at"]
    elif fault == "backwards":
        s.write["claimed_at"] = s.write["completed_at"]
    else:
        extra = {**s.write, "arrived_at": "TOOL#unknown", "tool": "repository.shell"}
        s.base.client.put_item(TableName="requests", Item=_serialize(extra))
    await refresh_derived(s)
    with pytest.raises(ValueError):
        retained_checkpoint(**s.args)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    ["unretained_path", "stale_hash", "receipt_hash", "digest", "unknown", "error", "ambiguous", "unknown_argument", "noncanonical"],
)
async def test_derived_checkpoint_rejects_unconfirmed_or_ambiguous_writes(restored, fault):
    s = restored
    arguments = json.loads(s.write["arguments_json"])
    result = json.loads(s.write["content"])["result"]
    if fault == "unretained_path":
        arguments["path"] = "missing.py"
    elif fault == "stale_hash":
        arguments["expected_sha256"] = "0" * 64
    elif fault == "receipt_hash":
        result["sha256"] = "0" * 64
    elif fault == "unknown":
        s.write["operation_status"] = "unknown"
    elif fault == "error":
        s.write["is_error"] = True
    elif fault == "ambiguous":
        arguments["old_text"] = "i"
    elif fault == "unknown_argument":
        arguments["shell"] = "anything"
    seal_operation(s.write, arguments=arguments, result=result)
    if fault == "digest":
        s.write["request_digest"] = "0" * 64
    elif fault == "noncanonical":
        s.write["arguments_json"] = json.dumps(arguments)
        seal_operation(s.write)
    await refresh_derived(s)
    with pytest.raises(ValueError):
        retained_checkpoint(**s.args)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["duplicate", "incomplete", "encoding", "path", "mode", "deleted", "source", "scope"])
async def test_derived_checkpoint_requires_complete_unambiguous_ancestor_bytes(restored, fault):
    s = restored
    entry = s.manifest["changes"][0]
    if fault == "duplicate":
        s.manifest["changes"].append(deepcopy(entry))
    elif fault == "incomplete":
        del entry["content_base64"]
    elif fault == "encoding":
        entry["content_base64"] = "!"
    elif fault == "path":
        entry["path"] = "../repair.py"
    elif fault == "mode":
        entry["mode"] = "100755"
    elif fault == "deleted":
        entry.update(deleted=True, content_base64=None)
    elif fault == "source":
        s.manifest["repository_id"] = "other"
    else:
        s.base.client.delete_item(TableName="requests", Key=_serialize({key: s.source[key] for key in ("event_id", "arrived_at")}))
        s.base.grant["repository_binding"]["binding"]["path_prefixes"] = ["different.py"]
        s.source["binding"]["repository_binding"] = deepcopy(s.base.grant["repository_binding"])
        s.source["arrived_at"] = "SOURCE#" + payload_digest(s.source["binding"])
    seal_input(s)
    await refresh_derived(s)
    with pytest.raises(ValueError):
        retained_checkpoint(**s.args)


@pytest.mark.asyncio
async def test_derived_checkpoint_rechecks_the_whole_inventory_after_artifact_access(restored):
    s = restored
    raw = s.args["artifacts"].read_artifact.return_value

    def mutate(**kwargs):
        s.base.task["version"] += 1
        return raw

    s.args["artifacts"].read_artifact.side_effect = mutate
    with pytest.raises(ValueError, match="changed during read"):
        retained_checkpoint(**s.args)


def native_archive(files):
    import io
    import tarfile

    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for path, (mode, content) in files.items():
            entry = tarfile.TarInfo("source/" + path)
            entry.size, entry.mode = len(content), int(mode, 8)
            archive.addfile(entry, io.BytesIO(content))
    return data.getvalue()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [None, "bytes", "chunk", "key", "source_tree", "commit_tree", "write_hash", "unknown_tool"])
async def test_original_source_and_native_edits_retain_exact_pre_validation_commit(restored, fault):
    import io

    from src.agentauth.task_retained_source import tree

    s = restored
    files = {"repair.py": ("100644", b"original code\n"), "untouched.txt": ("100644", b"keep\n")}
    raw = native_archive(files)
    base = tree(files)
    final = tree({**files, "repair.py": ("100644", b"repaired code\n")})
    s.base.grant["input"]["inputs"].pop("repository_checkpoint")
    s.base.task["input_payload"]["inputs"].pop("repository_checkpoint")
    s.witness = seal_operation(s.witness, result=json.loads(s.witness["content"])["result"] | {"tree": base})
    s.commit = seal_operation(s.commit, result=json.loads(s.commit["content"])["result"] | {"tree": final})
    sha = hashlib.sha256(raw).hexdigest()
    s.source.update(
        archive_sha256=sha,
        byte_length=len(raw),
        chunk_bytes=512 * 1024,
        chunk_sha256=[sha],
        object_key="tasks/sources/" + payload_digest(s.source["binding"]) + "/" + sha,
    )
    reader = SimpleNamespace(bucket="fixture", s3=SimpleNamespace(get_object=Mock(side_effect=lambda **kw: {"Body": io.BytesIO(raw)})))
    s.args["artifacts"] = reader
    if fault == "bytes":
        raw = b"changed"
    elif fault == "chunk":
        s.source["chunk_sha256"] = ["0" * 64]
    elif fault == "key":
        s.source["object_key"] = "tasks/sources/other"
    elif fault == "source_tree":
        s.witness = seal_operation(s.witness, result=json.loads(s.witness["content"])["result"] | {"tree": "0" * 40})
    elif fault == "commit_tree":
        s.commit = seal_operation(s.commit, result=json.loads(s.commit["content"])["result"] | {"tree": "0" * 40})
    elif fault == "write_hash":
        s.write = seal_operation(s.write, arguments=json.loads(s.write["arguments_json"]) | {"expected_sha256": "0" * 64})
    elif fault == "unknown_tool":
        s.base.client.put_item(TableName="requests", Item=_serialize(s.write | {"arrived_at": "TOOL#shell", "tool": "shell.run"}))
    await refresh_derived(s)
    if fault:
        with pytest.raises(ValueError):
            retained_checkpoint(**s.args)
    else:
        result = retained_checkpoint(**s.args)
        assert result["manifest"]["tree"] == final and result["manifest"]["base_tree"] == base
        assert result["requires_fresh_validation"] is True and result["validation"] == []
        assert result["provenance"]["ancestor"]["kind"] == "retained_source_archive"
        assert [item["path"] for item in result["manifest"]["changes"]] == ["repair.py"]
        assert base64.b64decode(result["manifest"]["changes"][0]["content_base64"]) == b"repaired code\n"
