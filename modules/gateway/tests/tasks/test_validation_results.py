"""Public projections require tool authority, exact attempt and immutable bytes."""

import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import rfc8785

from src.tasks import validation_results
from src.tasks.read_store import ArtifactRecord, TaskStoreError
from src.tasks.records import payload_digest
from src.tasks.store import _serialize

from .conftest import ARTIFACT, ATTEMPT, INVOCATION, OTHER_ATTEMPT, TASK, make_record


class Fixture:
    def __init__(self):
        self.record = make_record(latest_sequence=10)
        self.task = {
            "scope": {"tenant": self.record.tenant_id, "canonical_principal": self.record.owner_principal_id},
            "invocation_id": INVOCATION,
            "generation": 1,
            "runtime_attempt_id": ATTEMPT,
            "tool_grants": ["validation.run"],
        }
        self.rows, self.artifacts, self.bytes = [], {}, {}
        self.repository = SimpleNamespace(
            table_name="fixture",
            read_task=Mock(side_effect=lambda _: self.task),
            _client=SimpleNamespace(query=Mock(side_effect=lambda **_: {"Items": [_serialize(row) for row in self.rows]})),
        )
        self.load_artifact = Mock(side_effect=lambda *, artifact_id: self.artifacts.get(artifact_id))
        self.read_artifact = Mock(side_effect=lambda *, record: self.bytes[record.artifact_id])
        self.projection = validation_results.ValidationResults(self.repository, self)

    def add(self, status="failed", *, index=0, **outcome):
        artifact_id = ARTIFACT[:-12] + f"{index:012d}"
        result = {
            "check": "protocol",
            "commit": "a" * 40,
            "tree": "b" * 40,
            "status": status,
            "reason": "completed" if status == "passed" else "process_failed",
            "exitCode": 0 if status == "passed" else 1,
            "specificationDigest": "c" * 64,
            "environmentDigest": "d" * 64,
            "archiveSha256": "e" * 64,
            "output": "40 passed, 4 errors",
            **outcome,
        }
        content = rfc8785.dumps(result)
        digest = hashlib.sha256(content).hexdigest()
        artifact = {"artifact_id": artifact_id, "content_sha256": digest, "byte_length": len(content)}
        self.artifacts[artifact_id] = ArtifactRecord(
            artifact_id=artifact_id,
            version=1,
            task_id=TASK,
            tenant_id=self.record.tenant_id,
            owner_principal_id=self.record.owner_principal_id,
            content_type="application/json",
            content_sha256=digest,
            content_length=len(content),
            created_at="2026-01-01T00:00:00Z",
            expires_at="2027-01-01T00:00:00Z",
        )
        self.bytes[artifact_id] = content
        binding = {
            "turn_id": "5e7a9c31-4d6f-4813-ba25-9c1e3f5a7d40",
            "call_id": f"call-{index:03d}",
            "tool": "validation.run",
            "arguments_json": json.dumps({"check": "protocol", "commit": "a" * 40}),
            "invocation_id": INVOCATION,
            "generation": 1,
            "runtime_attempt_id": ATTEMPT,
        }
        row = {
            **binding,
            "request_digest": payload_digest(binding),
            "task_id": TASK,
            "scope": self.task["scope"],
            "operation_status": "confirmed",
            "automatic_replay_permitted": False,
            "is_error": False,
            "completed_at": "2026-01-01T00:00:00Z",
            "content": json.dumps({"result": result, "artifact": artifact}),
        }
        self.rows.append(row)
        return row, artifact_id

    def snapshot(self):
        return validation_results.snapshot(SimpleNamespace(read_validation_results=self.projection.read), self.record)


def test_failed_and_passed_checks_are_not_transport_status_or_stdout_counts(contract):
    fixture = Fixture()
    fixture.add("failed")
    fixture.add("passed", index=1)
    result = fixture.snapshot()
    assert result["status"] == "available"
    assert [item["status"] for item in result["items"]] == ["failed", "passed"]
    assert [item["exit_code"] for item in result["items"]] == [1, 0]
    assert all("output" not in item and "passed_count" not in item for item in result["items"])
    assert contract(result, "validation-results.schema.json#/$defs/snapshot") == []
    fixture.snapshot()
    assert fixture.read_artifact.call_count == 2, "Verified immutable bytes are reused, not re-fetched on every poll"
    assert fixture.load_artifact.call_count == 4, "Artifact binding remains a live metadata check"


@pytest.mark.parametrize("reason", ["timeout", "cancelled", "output_limit"])
def test_confirmed_stop_without_exit_preserves_failure_and_later_success(reason, contract):
    fixture = Fixture()
    fixture.add(reason=reason, exitCode=None, output="")
    fixture.add(index=1)
    fixture.add("passed", index=2)
    result = fixture.snapshot()
    assert result["status"] == "available"
    assert [item["status"] for item in result["items"]] == ["failed", "failed", "passed"]
    assert [item["exit_code"] for item in result["items"]] == [None, 1, 0]
    assert result["items"][0]["reason"] == reason
    assert contract(result, "validation-results.schema.json#/$defs/snapshot") == []


@pytest.mark.parametrize(
    "status,reason,code",
    [
        ("passed", "completed", None),
        ("failed", "process_failed", None),
        ("failed", "completed", None),
        ("failed", "unknown", None),
        ("failed", "timeout", False),
        ("failed", "timeout", "0"),
    ],
)
def test_missing_exit_does_not_establish_arbitrary_failure_or_success(status, reason, code, contract):
    fixture = Fixture()
    fixture.add(status, reason=reason, exitCode=code)
    assert fixture.snapshot()["status"] == "unavailable"
    valid = Fixture()
    valid.add()
    result = valid.snapshot()
    result["items"][0].update(status=status, reason=reason, exit_code=code)
    assert contract(result, "validation-results.schema.json#/$defs/snapshot")


@pytest.mark.parametrize("fault", ["scope", "task", "digest", "artifact_owner", "artifact_bytes", "arguments", "fake_success", "arbitrary_error"])
def test_spoofed_or_corrupt_receipts_are_unavailable_never_passed(fault):
    fixture = Fixture()
    row, artifact = fixture.add("passed")
    if fault == "scope":
        row["scope"] = {"tenant": "other", "canonical_principal": "other"}
    elif fault == "task":
        row["task_id"] = "foreign"
    elif fault == "digest":
        row["request_digest"] = "f" * 64
    elif fault == "artifact_owner":
        fixture.artifacts[artifact] = replace(fixture.artifacts[artifact], owner_principal_id="other")
    elif fault == "artifact_bytes":
        fixture.bytes[artifact] = b'{"status":"passed"}'
    elif fault == "arguments":
        row["arguments_json"] = '{"check":"different","commit":"' + "a" * 40 + '"}'
    elif fault == "fake_success":
        content = json.loads(row["content"])
        content["result"]["exitCode"] = 1
        row["content"] = json.dumps(content)
    else:
        row["is_error"] = True
    result = fixture.snapshot()
    assert result["status"] == "unavailable"
    assert result["items"] == []


def test_arbitrary_uploaded_json_and_unconfirmed_or_prior_attempt_tools_do_not_establish_success():
    fixture = Fixture()
    old, _ = fixture.add("passed")
    old["runtime_attempt_id"] = OTHER_ATTEMPT
    pending, _ = fixture.add("passed", index=1)
    pending["operation_status"] = "unknown"
    other, _ = fixture.add("passed", index=2)
    other["tool"] = "repository.read"
    assert fixture.snapshot()["items"] == []
    assert fixture.read_artifact.call_count == 0


def test_attempt_changed_during_artifact_read_is_unavailable():
    fixture = Fixture()
    fixture.add("passed")

    def changed(*, record):
        fixture.task["runtime_attempt_id"] = OTHER_ATTEMPT
        return fixture.bytes[record.artifact_id]

    fixture.read_artifact.side_effect = changed
    assert fixture.snapshot()["status"] == "unavailable"


def test_validation_not_admitted_omits_the_optional_surface_without_reading_artifacts():
    fixture = Fixture()
    fixture.task["tool_grants"] = []
    assert fixture.snapshot() is None
    fixture.repository._client.query.assert_not_called()
    fixture.read_artifact.assert_not_called()


def test_bounded_dynamo_pages_preserve_later_failure_and_reject_partial_or_repeated_pages():
    fixture = Fixture()
    fixture.add("passed")
    fixture.add("failed", index=1)
    cursor = {"event_id": {"S": "fixture"}, "arrived_at": {"S": "TOOL#1"}}
    fixture.repository._client.query.side_effect = [
        {"Items": [_serialize(fixture.rows[0])], "LastEvaluatedKey": cursor},
        {"Items": [_serialize(fixture.rows[1])]},
    ]
    assert [item["status"] for item in fixture.snapshot()["items"]] == ["passed", "failed"]
    assert fixture.repository._client.query.call_args.kwargs["ExclusiveStartKey"] == cursor
    fixture.repository._client.query.side_effect = lambda **_: {"Items": [], "LastEvaluatedKey": cursor}
    assert fixture.snapshot()["status"] == "unavailable"


def test_operation_and_display_limits_are_explicit(contract):
    fixture = Fixture()
    for index in range(33):
        fixture.add(index=index)
    result = fixture.snapshot()
    assert len(result["items"]) == 32 and result["omitted_count"] == 1
    assert contract(result, "validation-results.schema.json#/$defs/snapshot") == []
    fixture.rows *= 4
    assert fixture.snapshot()["status"] == "unavailable"


async def test_owner_snapshot_survives_validation_outage_and_never_serves_other_owner(client, store, caller, contract):
    fixture = Fixture()
    fixture.add()
    store.read_validation_results = fixture.projection.read
    response = await client.get(f"/v1/tasks/{TASK}")
    assert response.status_code == 200
    assert response.json()["validation_results"]["items"][0]["status"] == "failed"
    assert contract(response.json(), "public-api.schema.json#/$defs/task_snapshot") == []
    store.read_validation_results = Mock(side_effect=TaskStoreError("unavailable"))
    response = await client.get(f"/v1/tasks/{TASK}")
    assert response.status_code == 200 and response.json()["status"] == "running"
    assert response.json()["validation_results"]["status"] == "unavailable"
    from .conftest import OTHER_TENANT

    caller[0] = OTHER_TENANT
    store.read_validation_results.reset_mock()
    assert (await client.get(f"/v1/tasks/{TASK}")).status_code == 404
    store.read_validation_results.assert_not_called()


async def test_stream_snapshot_carries_verified_failure_without_advancing_cursor(contract):
    from .test_streaming import collect, make_request, make_store

    fixture = Fixture()
    fixture.add()
    store = make_store()
    store.read_validation_results = fixture.projection.read
    frames, _, _ = await collect(make_request(store), store, max_frames=1)
    raw = frames[0].decode()
    assert "id:" not in raw
    result = json.loads(raw.split("data: ")[1])
    assert result["validation_results"]["items"][0]["status"] == "failed"
    assert contract(result, "events.schema.json#/$defs/sse_snapshot_frame") == []


async def test_owner_revocation_during_projection_denies_response(client, store):
    fixture = Fixture()
    fixture.add("passed")

    def revoke(record):
        result = fixture.projection.read(record)
        store.tasks[TASK] = replace(record, owner_principal_id="other-owner")
        return result

    store.read_validation_results = revoke
    response = await client.get(f"/v1/tasks/{TASK}")
    assert response.status_code == 404


def test_later_task_attempt_cannot_inherit_an_earlier_projection():
    fixture = Fixture()
    fixture.add("passed")
    prior = fixture.snapshot()
    current = replace(fixture.record, runtime_attempt_id=OTHER_ATTEMPT, version=5)
    result = validation_results.for_record(prior, current)
    assert result["status"] == "unavailable" and result["items"] == []
    assert result["runtime_attempt_id"] == OTHER_ATTEMPT and result["task_version"] == 5


def test_journal_page_limit_is_explicit_and_duplicate_calls_are_not_two_results():
    fixture = Fixture()
    fixture.add()
    fixture.rows.append(fixture.rows[0])
    assert fixture.snapshot()["status"] == "unavailable"
    fixture.repository._client.query.side_effect = ({"Items": [], "LastEvaluatedKey": {"event_id": {"S": str(index)}}} for index in range(16))
    assert fixture.snapshot()["status"] == "unavailable"
