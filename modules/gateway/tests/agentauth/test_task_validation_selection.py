"""Retries preserve failed history and require trusted, unambiguous turn order."""

import hashlib
import json
from copy import deepcopy

import pytest

from src.agentauth.task_tool_policy import codex_tool_name
from src.tasks.records import model_operation_sort_key, payload_digest, task_ops_partition, task_turns_partition, turn_sort_key
from src.tasks.store import TaskStoreError, _serialize
from tests.agentauth.test_task_publication_service import client, publication, store  # noqa: F401
from tests.agentauth.test_task_validation_evidence import COMMIT, TREE, Evidence, correction, validation


class OrderedEvidence(Evidence):
    def __init__(self):
        super().__init__()
        self.turns, self.models = [], {}
        self.repository.read_task = lambda _: {
            "scope": {"tenant": self.identity.tenant},
            "invocation_id": self.identity.invocation_id,
            "generation": self.identity.generation,
        }
        self.repository._get_authority = lambda *args: {"limits": {"max_turns": 128}}
        self.repository._get = lambda partition, key: self.models.get(key)
        self.repository._client.query.side_effect = self.query

    def query(self, **kwargs):
        partition = kwargs["ExpressionAttributeValues"][":partition"]["S"]
        rows = self.turns if partition == task_turns_partition(self.identity.task_id) else self.rows
        return {"Items": [_serialize(row) for row in rows]}

    def add(self, result, *, is_error=False):
        row, artifact = super().add(result, is_error=is_error)
        number = len(self.turns) + 1
        row.update(
            event_id=task_ops_partition(self.identity.task_id),
            arrived_at="TOOL#" + hashlib.sha256(row["call_id"].encode()).hexdigest(),
            record_type="TASK_OPS",
            completed_at="2026-01-01T00:00:00Z",
        )
        row["arguments_json"] = json.dumps({"check": result.get("check", "acceptance"), "commit": result.get("commit", COMMIT)})
        self.rebind(row)
        identity = {key: row[key] for key in ("task_id", "invocation_id", "generation", "runtime_attempt_id", "scope")}
        self.turns.append(
            {
                **identity,
                "event_id": task_turns_partition(self.identity.task_id),
                "arrived_at": turn_sort_key(number),
                "record_type": "TASK_TURNS",
                "turn_id": row["turn_id"],
                "turn_number": number,
                "transcript_version": number + 1,
            }
        )
        key = model_operation_sort_key(row["turn_id"])
        self.models[key] = {
            **identity,
            "event_id": task_ops_partition(self.identity.task_id),
            "arrived_at": key,
            "record_type": "TASK_OPS",
            "turn_id": row["turn_id"],
            "operation_status": "confirmed",
            "automatic_replay_permitted": False,
            "responses_response": {
                "output": [
                    {
                        "type": "function_call",
                        "namespace": "mcp__adp",
                        "name": codex_tool_name("validation.run"),
                        "call_id": row["call_id"],
                        "arguments": row["arguments_json"],
                    }
                ]
            },
        }
        return row, artifact

    @staticmethod
    def rebind(row):
        row["request_digest"] = payload_digest(
            {key: row[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
        )

    def latest(self):
        return self.reader.read_latest(identity=self.identity, commit=COMMIT, tree=TREE)


@pytest.mark.parametrize("statuses", [("failed", "passed"), ("passed", "failed")])
def test_latest_canonical_turn_wins_with_shuffled_tools_and_tied_timestamps_without_changing_history(statuses):
    evidence = OrderedEvidence()
    for status in statuses:
        evidence.add(validation(status=status))
    expected_receipt = next(reversed(evidence.records))
    evidence.rows.reverse()
    evidence.turns.reverse()
    before = deepcopy(evidence.rows)
    assert [row["status"] for row in evidence.latest()] == [statuses[-1]]
    assert evidence.latest()[0]["receipt"] == expected_receipt
    assert [row["status"] for row in evidence.read()] == list(reversed(statuses))
    assert evidence.rows == before


def test_environment_change_can_pass_a_retry_without_changing_check_specification():
    evidence = OrderedEvidence()
    evidence.add(validation(status="failed"))
    evidence.add({**validation(), "environmentDigest": "f" * 64})
    assert evidence.latest()[0]["status"] == "passed"
    assert evidence.latest()[0]["environmentDigest"] == "f" * 64


@pytest.mark.parametrize("field,value", [("check", "other"), ("specificationDigest", "f" * 64), ("commit", "f" * 40)])
def test_a_different_check_specification_or_commit_never_supersedes_a_failure(field, value):
    evidence = OrderedEvidence()
    evidence.add(validation(status="failed"))
    evidence.add({**validation(), field: value})
    matching = [row for row in evidence.latest() if row["check"] == "acceptance" and row["specificationDigest"] == "c" * 64]
    assert len(matching) == 1 and matching[0]["status"] == "failed"


def test_a_different_tree_is_rejected_even_if_another_receipt_passed():
    evidence = OrderedEvidence()
    evidence.add(validation())
    evidence.add({**validation(), "tree": "f" * 40})
    with pytest.raises(TaskStoreError, match="tree differs"):
        evidence.latest()


@pytest.mark.parametrize("status", ["pending", "unknown", "rejected"])
@pytest.mark.parametrize("index", [0, 1])
def test_unresolved_validation_cannot_be_hidden_by_a_completed_result(status, index):
    evidence = OrderedEvidence()
    evidence.add(validation(status="failed"))
    evidence.add(validation())
    evidence.rows[index]["operation_status"] = status
    with pytest.raises(TaskStoreError, match="not confirmed"):
        evidence.latest()


def test_verified_no_operation_correction_never_supersedes_a_real_failure():
    evidence = OrderedEvidence()
    evidence.add(validation(status="failed"))
    evidence.add(correction(), is_error=True)
    assert [row["status"] for row in evidence.latest()] == ["failed"]


def test_later_pass_cannot_hide_corrupted_historical_artifact():
    evidence = OrderedEvidence()
    _, artifact = evidence.add(validation(status="failed"))
    evidence.add(validation())
    evidence.contents[artifact] += b" "
    with pytest.raises(TaskStoreError, match="artifact is unavailable or differs"):
        evidence.latest()


def test_unknown_outcome_on_another_commit_still_blocks():
    evidence = OrderedEvidence()
    row, _ = evidence.add({**validation(status="failed"), "commit": "f" * 40})
    row["operation_status"] = "unknown"
    evidence.add(validation())
    with pytest.raises(TaskStoreError, match="not confirmed"):
        evidence.latest()


@pytest.mark.parametrize(
    "fault",
    [
        "missing_turn",
        "duplicate_turn",
        "duplicate_number",
        "gap",
        "boolean_number",
        "fractional_number",
        "turn_key",
        "turn_scope",
        "turn_attempt",
        "tool_attempt",
        "tool_key",
        "duplicate_tool",
        "missing_model",
        "model_attempt",
        "model_scope",
        "model_turn",
        "model_key",
        "model_unknown",
        "model_pending",
        "model_replay",
        "missing_call",
        "parallel_calls",
        "call_id",
        "namespace",
        "tool_name",
        "arguments",
    ],
)
def test_missing_ambiguous_or_invalid_journal_order_cannot_certify_a_retry(fault):
    evidence = OrderedEvidence()
    evidence.add(validation(status="failed"))
    evidence.add(validation())
    row, turn = evidence.rows[-1], evidence.turns[-1]
    model = evidence.models[model_operation_sort_key(row["turn_id"])]
    call = model["responses_response"]["output"][0]
    if fault == "missing_turn":
        evidence.turns.pop()
    elif fault == "duplicate_turn":
        turn["turn_id"] = evidence.turns[0]["turn_id"]
    elif fault == "duplicate_number":
        turn.update(turn_number=1, arrived_at=turn_sort_key(1), transcript_version=2)
    elif fault == "gap":
        turn.update(turn_number=3, arrived_at=turn_sort_key(3), transcript_version=4)
    elif fault in {"boolean_number", "fractional_number"}:
        turn["turn_number"] = True if fault == "boolean_number" else 1.5
    elif fault == "turn_key":
        turn["arrived_at"] = turn_sort_key(3)
    elif fault in {"turn_scope", "model_scope"}:
        (turn if fault == "turn_scope" else model)["scope"] = {"tenant": "foreign", "canonical_principal": evidence.identity.canonical_principal}
    elif fault in {"turn_attempt", "tool_attempt", "model_attempt"}:
        {"turn_attempt": turn, "tool_attempt": row, "model_attempt": model}[fault]["runtime_attempt_id"] = "foreign"
    elif fault == "tool_key":
        row["arrived_at"] = "TOOL#" + "f" * 64
    elif fault == "duplicate_tool":
        evidence.rows.append(deepcopy(row))
    elif fault == "missing_model":
        evidence.models.pop(model_operation_sort_key(row["turn_id"]))
    elif fault == "model_turn":
        model["turn_id"] = evidence.rows[0]["turn_id"]
    elif fault == "model_key":
        model["arrived_at"] = model_operation_sort_key(evidence.rows[0]["turn_id"])
    elif fault in {"model_unknown", "model_pending"}:
        model["operation_status"] = fault.removeprefix("model_")
    elif fault == "model_replay":
        model["automatic_replay_permitted"] = True
    elif fault == "missing_call":
        model["responses_response"]["output"].clear()
    elif fault == "parallel_calls":
        model["responses_response"]["output"].append(deepcopy(call))
    elif fault == "arguments":
        call["arguments"] = json.dumps({"check": "different", "commit": COMMIT})
    else:
        call[{"call_id": "call_id", "namespace": "namespace", "tool_name": "name"}[fault]] = "foreign"
    with pytest.raises(TaskStoreError):
        evidence.latest()


@pytest.mark.parametrize("statuses", [("failed", "passed"), ("passed", "failed")])
@pytest.mark.asyncio
async def test_publication_uses_latest_verified_result_and_keeps_failed_history(publication, statuses):  # noqa: F811
    s = publication
    evidence = OrderedEvidence()
    evidence.identity = s.identity
    for status in statuses:
        evidence.add(
            {
                **validation(status=status),
                "check": "unit",
                "commit": s.arguments["commit"],
                "tree": s.result["tree"],
                "specificationDigest": s.evidence[0]["specificationDigest"],
            }
        )
    s.service.validations = evidence.reader
    if statuses[-1] == "passed":
        actual = await s.service.execute(s.identity, **s.arguments)
        assert actual == {**s.result, "receipt_id": s.service.read(s.identity)["request_digest"]}
        s.publisher.assert_awaited_once()
    else:
        with pytest.raises(TaskStoreError, match="lacks passed"):
            await s.service.execute(s.identity, **s.arguments)
        s.publisher.assert_not_awaited()
        assert s.service.read(s.identity) is None
    history = evidence.reader.read(identity=s.identity, commit=s.arguments["commit"], tree=s.result["tree"])
    assert [row["status"] for row in history] == list(statuses)
