"""No-effect board corrections cannot count as validation or hide other failures."""

import hashlib
import json
import uuid
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import rfc8785

from src.agentauth.task_validation_evidence import TaskValidationEvidence
from src.tasks.records import payload_digest
from src.tasks.store import TaskStoreError, _serialize

COMMIT = "a" * 40
TREE = "b" * 40


def correction():
    return {
        "schema_version": "1.0",
        "status": "blocked",
        "code": "task_board_update_required",
        "tool": "validation.run",
        "operation_started": False,
        "board_revision": 2,
        "required_status": "validating",
        "message": "Report the items being validated before requesting a new call.",
    }


def validation(*, status="passed"):
    return {
        "check": "acceptance",
        "commit": COMMIT,
        "tree": TREE,
        "status": status,
        "specificationDigest": "c" * 64,
        "environmentDigest": "d" * 64,
        "archiveSha256": "e" * 64,
        "exitCode": 0 if status == "passed" else 1,
        "reason": "completed",
    }


class Evidence:
    def __init__(self):
        self.identity = SimpleNamespace(
            task_id="tsk_" + str(uuid.uuid4()),
            invocation_id=str(uuid.uuid4()),
            generation=1,
            runtime_attempt_id=str(uuid.uuid4()),
            tenant="fixture",
            canonical_principal="fixture-owner",
        )
        self.rows, self.records, self.contents = [], {}, {}
        self.repository = SimpleNamespace(
            table_name="fixture", _client=SimpleNamespace(query=Mock(side_effect=lambda **kwargs: {"Items": [_serialize(row) for row in self.rows]}))
        )
        self.authorize = Mock()
        self.reader = TaskValidationEvidence(self.repository, artifacts=self, authorize=self.authorize)

    def add(self, result, *, is_error=False):
        identifier = "art_" + str(uuid.uuid4())
        encoded = rfc8785.dumps(result)
        digest = hashlib.sha256(encoded).hexdigest()
        artifact = {"artifact_id": identifier, "content_sha256": digest, "byte_length": len(encoded)}
        self.records[identifier] = SimpleNamespace(
            task_id=self.identity.task_id,
            tenant_id=self.identity.tenant,
            owner_principal_id=self.identity.canonical_principal,
            version=1,
            content_type="application/json",
            content_sha256=digest,
        )
        self.contents[identifier] = encoded
        binding = {
            "turn_id": str(uuid.uuid4()),
            "call_id": str(uuid.uuid4()),
            "tool": "validation.run",
            "arguments_json": json.dumps({"check": "acceptance", "commit": COMMIT}),
            "invocation_id": self.identity.invocation_id,
            "generation": self.identity.generation,
            "runtime_attempt_id": self.identity.runtime_attempt_id,
        }
        row = {
            **binding,
            "task_id": self.identity.task_id,
            "scope": {"tenant": self.identity.tenant, "canonical_principal": self.identity.canonical_principal},
            "request_digest": payload_digest(binding),
            "operation_status": "confirmed",
            "automatic_replay_permitted": False,
            "is_error": is_error,
            "content": json.dumps({"result": result, "artifact": artifact}),
        }
        self.rows.append(row)
        return row, identifier

    def load_artifact(self, *, artifact_id):
        self.selected = artifact_id
        return self.records.get(artifact_id)

    def read_artifact(self, *, record):
        assert self.records[self.selected] is record
        return self.contents[self.selected]

    def read(self, **kwargs):
        return self.reader.read(identity=self.identity, commit=COMMIT, **kwargs)


def test_verified_no_effect_correction_is_not_evidence_and_does_not_poison_later_validation():
    evidence = Evidence()
    evidence.add(correction(), is_error=True)
    assert evidence.read() == [], "A correction alone must never satisfy an acceptance check"
    _, artifact = evidence.add(validation())
    result = evidence.read(tree=TREE)
    assert result == [
        {
            "check": "acceptance",
            "commit": COMMIT,
            "specificationDigest": "c" * 64,
            "environmentDigest": "d" * 64,
            "status": "passed",
            "receipt": artifact,
        }
    ]
    assert evidence.authorize.call_count == 4


@pytest.mark.parametrize(
    "changed",
    [
        {"code": "arbitrary_error"},
        {"operation_started": True},
        {"operation_started": 0},
        {"tool": "repository.write"},
        {"required_status": "in_progress"},
        {"board_revision": True},
        {"board_revision": 0},
        {"board_revision": "2"},
        {"schema_version": "2.0"},
        {"status": "failed"},
        {"message": ""},
        {"unexpected": True},
    ],
)
def test_unknown_or_fabricated_corrective_result_still_blocks(changed):
    evidence = Evidence()
    evidence.add({**correction(), **changed}, is_error=True)
    evidence.add(validation())
    with pytest.raises(TaskStoreError, match="receipt is invalid"):
        evidence.read()


@pytest.mark.parametrize(
    "changed",
    [
        {"operation_status": "unknown"},
        {"operation_status": "pending"},
        {"is_error": False},
        {"is_error": 1},
        {"automatic_replay_permitted": True},
        {"runtime_attempt_id": str(uuid.uuid4())},
        {"request_digest": "f" * 64},
        {"arguments_json": "{}"},
        {"scope": {"tenant": "other", "canonical_principal": "fixture-owner"}},
    ],
)
def test_corrective_outcome_still_requires_original_confirmed_identity_and_binding(changed):
    evidence = Evidence()
    row, _ = evidence.add(correction(), is_error=True)
    row.update(changed)
    with pytest.raises(TaskStoreError):
        evidence.read()


@pytest.mark.parametrize("fault", ["missing", "bytes", "owner", "type", "digest", "content_binding"])
def test_corrective_artifact_must_be_stored_owned_and_identical(fault):
    evidence = Evidence()
    row, artifact = evidence.add(correction(), is_error=True)
    if fault == "missing":
        del evidence.records[artifact]
    elif fault == "bytes":
        evidence.contents[artifact] += b" "
    elif fault == "owner":
        evidence.records[artifact].owner_principal_id = "other-owner"
    elif fault == "type":
        evidence.records[artifact].content_type = "text/plain"
    elif fault == "digest":
        evidence.records[artifact].content_sha256 = "f" * 64
    else:
        content = json.loads(row["content"])
        content["result"]["message"] = "changed after publishing"
        row["content"] = json.dumps(content)
    with pytest.raises(TaskStoreError):
        evidence.read()


def test_failed_execution_remains_failed_evidence_and_tree_gate_is_preserved():
    evidence = Evidence()
    evidence.add(correction(), is_error=True)
    evidence.add(validation(status="failed"))
    assert [result["status"] for result in evidence.read(tree=TREE)] == ["failed"]
    with pytest.raises(TaskStoreError, match="tree differs"):
        evidence.read(tree="f" * 40)


def test_success_shaped_tool_error_does_not_become_validation_evidence():
    evidence = Evidence()
    evidence.add(validation(), is_error=True)
    with pytest.raises(TaskStoreError, match="receipt is invalid"):
        evidence.read()


@pytest.mark.parametrize("fault", [None, "digest", "started", "commit", "artifact"])
def test_unknown_check_correction_never_counts_as_validation(fault):
    from adp_platform_common.task_validation import check_rejection

    evidence = Evidence()
    attempt = {
        "run": {key: getattr(evidence.identity, key) for key in ("task_id", "invocation_id", "generation")},
        "runtime_attempt_id": evidence.identity.runtime_attempt_id,
    }
    rejection = check_rejection(attempt=attempt, payload={"check": "acceptance", "commit": COMMIT}, allowed_checks=["enrolled"])
    if fault == "digest":
        rejection["request_digest"] = "0" * 64
    elif fault == "started":
        rejection["operation_started"] = True
    elif fault == "commit":
        rejection = check_rejection(attempt=attempt, payload={"check": "acceptance", "commit": "f" * 40}, allowed_checks=["enrolled"])
    _, ref = evidence.add(rejection, is_error=True)
    if fault == "artifact":
        evidence.contents[ref] = b"{}"
    if fault:
        with pytest.raises(TaskStoreError):
            evidence.read()
    else:
        assert evidence.read() == []
        evidence.add(validation())
        assert len(evidence.read(tree=TREE)) == 1
