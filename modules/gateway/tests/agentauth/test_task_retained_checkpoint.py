"""Checkpoint bytes must be owned and tied to the latest native committed tree."""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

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
