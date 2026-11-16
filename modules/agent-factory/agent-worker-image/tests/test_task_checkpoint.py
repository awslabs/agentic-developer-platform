"""Checkpoint continuation keeps the old tree and current write scope."""

import copy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lib.task_checkpoint import restore_checkpoint
from lib.codex_workspace import WorkspaceError
from tests.test_codex_validation_source import pair, change  # noqa: F401


@pytest.fixture
def checkpoint(pair):  # noqa: F811
    worker, service = pair
    manifest = change(worker)
    raw = json.dumps({"retained": {"manifest": manifest}}).encode()
    ref = {"artifact_id": "art_fixture", "content_sha256": hashlib.sha256(raw).hexdigest(),
           "byte_length": len(raw), "content_type": "application/json"}
    pointer = {"schema_version": "1.0", "artifact_id": ref["artifact_id"], "content_sha256": ref["content_sha256"],
               "pointer": "/retained/manifest", "tree": manifest["tree"]}
    attempt = {"run": {"task_id": "task", "invocation_id": "run", "generation": 1}, "runtime_attempt_id": "attempt"}
    binding = {"provider": "github", "repository": "org/repo", "repository_id": "123",
               "source_revision": "a" * 40, "path_prefixes": ["main.py", "new.py"]}
    tools = {"repository.write", "repository.commit"}
    authorization = {"schema_version": "1.0", "identity": {**attempt["run"], "runtime_attempt_id": "attempt"},
                     "task": {"tool_grants": list(tools), "repository_binding": {"binding": binding}}}
    client = SimpleNamespace(tool_authorize=Mock(return_value=authorization))
    args = dict(client=client, attempt=attempt, workspace=service, pointer=pointer, artifacts=[(ref, raw)], tools=tools)
    return SimpleNamespace(args=args, worker=worker, service=service, authorization=authorization)


def test_restores_exact_tree_before_agent_without_granting_checks(checkpoint):
    s = checkpoint
    state = restore_checkpoint(**s.args)
    assert state["clean"] and state["tree"] == s.worker.state()["tree"]
    assert s.service.read_file("unchanged.txt")["content"] == "preserved\n"
    assert s.args["client"].tool_authorize.call_count == 4


@pytest.mark.parametrize("kind", ["artifact", "digest", "tree", "pointer", "permission", "scope", "identity", "source"])
def test_checkpoint_refusals_preserve_original_workspace(checkpoint, kind):
    s = checkpoint
    before = s.service.state()
    if kind == "artifact":
        s.args["artifacts"] = []
    elif kind == "digest":
        s.args["pointer"]["content_sha256"] = "a" * 64
    elif kind == "tree":
        s.args["pointer"]["tree"] = "b" * 40
    elif kind == "pointer":
        s.args["pointer"]["pointer"] = "/missing"
    elif kind == "permission":
        s.args["tools"].remove("repository.write")
    elif kind == "scope":
        s.authorization["task"]["repository_binding"]["binding"]["path_prefixes"] = ["main.py"]
    elif kind == "identity":
        s.authorization["identity"]["task_id"] = "other"
    else:
        s.authorization["task"]["repository_binding"]["binding"]["source_revision"] = "b" * 40
    with pytest.raises(WorkspaceError):
        restore_checkpoint(**s.args)
    assert s.service.state() == before


def test_revoked_current_authority_prevents_successful_restoration_receipt(checkpoint):
    s = checkpoint
    revoked = copy.deepcopy(s.authorization)
    revoked["task"]["tool_grants"] = []
    s.args["client"].tool_authorize.side_effect = [s.authorization, s.authorization, revoked]
    with pytest.raises(WorkspaceError, match="authority"):
        restore_checkpoint(**s.args)
