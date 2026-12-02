"""A cancelled validation permits a linked repair, never a replay or fake result."""

import hashlib
import json
from copy import deepcopy

import pytest
import rfc8785

from src.agentauth.task_tool_policy import codex_tool_name
from src.tasks.records import payload_digest, task_ops_partition, task_partition
from src.tasks.store import _serialize
from tests.agentauth.test_task_recovery_eligibility import IDENTITY, TASK, inspect, state  # noqa: F401

OPERATION = "10000000-0000-4000-8000-000000000004"
OWNER = "10000000-0000-4000-8000-000000000005"


@pytest.fixture
def cancelled(state):  # noqa: F811
    state.task["tool_grants"] = state.grant["tool_grants"] = ["validation.run"]
    state.grant["harness"] = {"tools": [{"permission": "validation.run", "definition": {"name": codex_tool_name("validation.run")}}]}
    state.grant["repository_binding"] = {
        "alias": "fixture",
        "binding": {
            "source_revision": "a" * 40,
            "validation_checks": [{"name": "regression", "image": "registry/check@sha256:" + "a" * 64, "timeout_seconds": 120}],
        },
    }
    arguments = rfc8785.dumps({"check": "regression", "commit": "b" * 40}).decode()
    state.operation["responses_response"] = {
        "output": [
            {
                "type": "function_call",
                "call_id": "call_one",
                "namespace": "mcp__adp",
                "name": codex_tool_name("validation.run"),
                "arguments": arguments,
            }
        ]
    }
    state.tool = {
        **IDENTITY,
        "scope": state.task["scope"],
        "event_id": task_ops_partition(TASK),
        "arrived_at": "TOOL#" + hashlib.sha256(b"call_one").hexdigest(),
        "record_type": "TASK_OPS",
        "schema_version": "1.0",
        "operation_status": "pending",
        "automatic_replay_permitted": False,
        "turn_id": "first",
        "call_id": "call_one",
        "tool": "validation.run",
        "arguments_json": arguments,
        "owner_token": OWNER,
    }
    state.tool["request_digest"] = payload_digest(
        {key: state.tool[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
    )
    binding = {"identity": IDENTITY, "repository_binding": state.grant["repository_binding"]}
    state.source = {
        "event_id": task_ops_partition(TASK),
        "arrived_at": "SOURCE#" + payload_digest(binding),
        "record_type": "TASK_SOURCE",
        "schema_version": "1.0",
        "binding": binding,
        "commit": "a" * 40,
    }
    state.client.delete_item(TableName="validation", Key=_serialize({"event_id": task_partition(TASK), "arrived_at": "VALIDATION#one"}))
    request = {"check": "regression", "artifact_id": "art_" + OWNER, "content_sha256": "d" * 64, "byte_length": 1234}
    state.job.clear()
    state.job.update(
        {
            "event_id": task_partition(TASK),
            "arrived_at": "VALIDATION#" + OPERATION,
            "operation_id": OPERATION,
            "identity": IDENTITY,
            "request": request,
            "request_digest": payload_digest({"identity": IDENTITY, "request": request}),
            "phase": "cancelled",
            "created_at": 100,
            "delivered_at": 101,
            "delivery_count": 1,
            "started_at": 102,
            "owner_token": OWNER,
            "settled_at": 120,
            "result": None,
            "result_digest": payload_digest(None),
        }
    )
    original_put = state.put

    def put():
        original_put()
        for row in (state.tool, state.source):
            state.client.put_item(TableName="requests", Item=_serialize(row))

    state.put = put
    state.put()
    return state


def inventories(case):
    return {name: case.client.scan(TableName=name)["Items"] for name in ("requests", "validation")}


async def test_cancelled_validation_can_repair_without_replaying_or_rewriting_history(cancelled):
    before = inventories(cancelled)
    result = await inspect(cancelled)
    assert result["allowed"] is True
    assert inventories(cancelled) == before
    assert cancelled.tool["operation_status"] == "pending" and "content" not in cancelled.tool
    assert cancelled.job["phase"] == "cancelled" and cancelled.job["result"] is None
    assert result["proof"]["priced_total_usd"] == "1.25"
    cancelled.budget.settle_admission.assert_not_called()
    cancelled.budget._initialize.assert_not_called()


@pytest.mark.parametrize(
    "fault",
    [
        "tool_unknown",
        "tool_result",
        "tool_replay",
        "tool_request",
        "tool_owner",
        "other_tool",
        "model_arguments",
        "model_tool",
        "parallel_model_call",
        "unadmitted",
        "mutable_image",
        "check_timeout",
        "check_boolean_timeout",
        "check_fractional_timeout",
        "source_commit",
        "missing_source",
        "job_unknown",
        "job_completed",
        "job_result",
        "missing_settlement",
        "bad_result_digest",
        "bad_request_digest",
        "bad_owner",
        "wrong_operation",
        "wrong_check",
        "foreign_job",
        "unstarted_job",
        "time_order",
        "bad_artifact",
        "bad_artifact_hash",
        "bad_artifact_length",
        "extra_job_field",
        "extra_validation_job",
        "extra_validation_tool",
        "active_job",
        "open_attempt",
        "unconfirmed_queue",
        "unreleased_capacity",
        "unpriced_model",
        "publication",
        "completion_preparation",
    ],
)
async def test_cancelled_job_never_bypasses_ownership_or_native_gates(cancelled, fault):
    s = cancelled
    if fault == "tool_unknown":
        s.tool["operation_status"] = "unknown"
    elif fault == "tool_result":
        s.tool["content"] = "untrusted result"
    elif fault == "tool_replay":
        s.tool["automatic_replay_permitted"] = True
    elif fault == "tool_request":
        s.tool["request_digest"] = "0" * 64
    elif fault == "tool_owner":
        s.tool["owner_token"] = "invalid"
    elif fault == "other_tool":
        s.tool["tool"] = "repository.publish"
    elif fault == "model_arguments":
        s.operation["responses_response"]["output"][0]["arguments"] = json.dumps({"check": "other", "commit": "b" * 40})
    elif fault == "model_tool":
        s.operation["responses_response"]["output"][0]["name"] = codex_tool_name("repository.write")
    elif fault == "parallel_model_call":
        s.operation["responses_response"]["output"].append(deepcopy(s.operation["responses_response"]["output"][0]))
    elif fault == "unadmitted":
        s.task["tool_grants"] = []
    elif fault == "mutable_image":
        s.grant["repository_binding"]["binding"]["validation_checks"][0]["image"] = "registry/check:latest"
    elif fault == "check_timeout":
        s.grant["repository_binding"]["binding"]["validation_checks"][0]["timeout_seconds"] = 121
    elif fault in {"check_boolean_timeout", "check_fractional_timeout"}:
        s.grant["repository_binding"]["binding"]["validation_checks"][0]["timeout_seconds"] = True if fault == "check_boolean_timeout" else 1.5
    elif fault == "source_commit":
        s.source["commit"] = "c" * 40
    elif fault == "job_unknown":
        s.job["phase"] = "unknown"
    elif fault == "job_completed":
        s.job["phase"] = "completed"
    elif fault == "job_result":
        s.job["result"] = {"passed": True}
    elif fault == "missing_settlement":
        del s.job["settled_at"]
    elif fault == "bad_result_digest":
        s.job["result_digest"] = "0" * 64
    elif fault == "bad_request_digest":
        s.job["request_digest"] = "0" * 64
    elif fault == "bad_owner":
        s.job["owner_token"] = "invalid"
    elif fault == "wrong_operation":
        s.job["operation_id"] = OWNER
    elif fault == "wrong_check":
        s.job["request"]["check"] = "other"
        s.job["request_digest"] = payload_digest({"identity": IDENTITY, "request": s.job["request"]})
    elif fault == "foreign_job":
        s.job["identity"] = {**IDENTITY, "runtime_attempt_id": OWNER}
    elif fault == "unstarted_job":
        del s.job["started_at"]
    elif fault == "time_order":
        s.job["settled_at"] = 99
    elif fault in {"bad_artifact", "bad_artifact_hash", "bad_artifact_length"}:
        field, value = {
            "bad_artifact": ("artifact_id", "art_invalid"),
            "bad_artifact_hash": ("content_sha256", "bad"),
            "bad_artifact_length": ("byte_length", 262145),
        }[fault]
        s.job["request"][field] = value
        s.job["request_digest"] = payload_digest({"identity": IDENTITY, "request": s.job["request"]})
    elif fault == "extra_job_field":
        s.job["external_effect"] = True
    elif fault == "extra_validation_job":
        s.native["validation_operation_count"] = 2
        s.client.put_item(TableName="validation", Item=_serialize({**s.job, "arrived_at": "VALIDATION#" + OWNER, "operation_id": OWNER}))
    elif fault == "extra_validation_tool":
        s.client.put_item(TableName="requests", Item=_serialize({**s.tool, "arrived_at": "TOOL#second", "operation_status": "confirmed"}))
    elif fault == "active_job":
        s.native["validation_active_operation"] = OPERATION
    elif fault == "open_attempt":
        del s.native["validation_closed_attempt"]
    elif fault == "unconfirmed_queue":
        s.task["queue_ack_status"] = "unknown"
    elif fault == "unreleased_capacity":
        s.grant["execution_capacity_released"] = False
    elif fault == "unpriced_model":
        s.operation["pricing_decision"]["confidence"] = "estimated"
    elif fault in {"publication", "completion_preparation"}:
        key = "PUBLICATION#v1" if fault == "publication" else "COMPLETION_PREPARATION#v1"
        s.client.put_item(TableName="requests", Item=_serialize({"event_id": task_ops_partition(TASK), "arrived_at": key}))
    s.put()
    if fault == "missing_source":
        s.client.delete_item(TableName="requests", Key=_serialize({key: s.source[key] for key in ("event_id", "arrived_at")}))
    before = inventories(s)
    result = await inspect(s)
    assert result["allowed"] is False and result["blocker"]
    assert inventories(s) == before
    s.budget.settle_admission.assert_not_called()


async def test_cancelled_validation_evidence_is_rechecked_after_ledger_reads(cancelled):
    def changed(*_):
        cancelled.job["settled_at"] = 121
        cancelled.put()

    cancelled.budget.verify_settlement.side_effect = changed
    result = await inspect(cancelled)
    assert result["allowed"] is False
    assert result["blocker"]["code"] == "task_recovery_changed"


def empty_unknown(case):
    case.tool.update(
        operation_status="unknown",
        content=None,
        is_error=False,
        claimed_at="1970-01-01T00:01:39Z",
        completed_at="1970-01-01T00:01:59Z",
    )


@pytest.fixture
def cancelled_after_timeout(cancelled):
    s = cancelled
    empty_unknown(s)
    result = {"check": "regression", "commit": "b" * 40, "status": "failed", "reason": "timeout", "output": "", "exitCode": None}
    artifact = {
        "artifact_id": "art_" + OWNER,
        "content_type": "application/json",
        "content_sha256": payload_digest(result),
        "byte_length": len(rfc8785.dumps(result)),
    }
    s.prior = {
        **s.tool,
        "arrived_at": "TOOL#" + hashlib.sha256(b"call_prior").hexdigest(),
        "call_id": "call_prior",
        "turn_id": "prior",
        "operation_status": "confirmed",
        "content": rfc8785.dumps({"artifact": artifact, "result": result}).decode(),
        "claimed_at": "1970-01-01T00:00:49Z",
        "completed_at": "1970-01-01T00:01:31Z",
    }
    s.prior["request_digest"] = payload_digest(
        {key: s.prior[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
    )
    s.prior_model = deepcopy(s.operation)
    s.prior_model.update(arrived_at="MODEL#prior", turn_id="prior")
    s.prior_model["responses_response"]["output"][0]["call_id"] = "call_prior"
    s.prior_job = {
        **deepcopy(s.job),
        "arrived_at": "VALIDATION#" + OWNER,
        "operation_id": OWNER,
        "phase": "completed",
        "created_at": 50,
        "delivered_at": 51,
        "started_at": 52,
        "settled_at": 90,
        "result": result,
        "result_digest": payload_digest(result),
    }
    s.native["validation_operation_count"] = 2
    original_put = s.put

    def put():
        original_put()
        for table, row in (("requests", s.prior), ("requests", s.prior_model), ("validation", s.prior_job)):
            s.client.put_item(TableName=table, Item=_serialize(row))

    s.put = put
    s.put()
    return s


async def test_empty_unknown_tool_requires_native_cancelled_settlement(cancelled):
    empty_unknown(cancelled)
    cancelled.put()
    before = inventories(cancelled)
    assert (await inspect(cancelled))["allowed"] is True
    assert inventories(cancelled) == before
    assert cancelled.tool["operation_status"] == "unknown" and cancelled.tool["content"] is None


async def test_prior_timeout_and_later_cancelled_check_can_continue_without_claiming_pass(cancelled_after_timeout):
    s = cancelled_after_timeout
    before = inventories(s)
    result = await inspect(s)
    assert result["allowed"] is True
    assert result["proof"]["priced_total_usd"] == "2.50"
    assert inventories(s) == before
    assert s.prior_job["result"]["status"] == "failed"
    assert s.job["result"] is None and s.tool["operation_status"] == "unknown"
    s.budget.settle_admission.assert_not_called()


@pytest.mark.parametrize("overlap", [False, True])
async def test_multiple_prior_checks_require_complete_serial_evidence(cancelled_after_timeout, overlap):
    s = cancelled_after_timeout
    operation_id = "10000000-0000-4000-8000-000000000006"
    content = json.loads(s.prior["content"])
    content["result"].update(reason="process_failed", exitCode=1)
    content["artifact"].update(content_sha256=payload_digest(content["result"]), byte_length=len(rfc8785.dumps(content["result"])))
    prior = {
        **s.prior,
        "arrived_at": "TOOL#" + hashlib.sha256(b"call_second").hexdigest(),
        "call_id": "call_second",
        "turn_id": "second",
        "content": rfc8785.dumps(content).decode(),
        "claimed_at": "1970-01-01T00:01:30Z" if overlap else "1970-01-01T00:01:31Z",
        "completed_at": "1970-01-01T00:01:38Z",
    }
    prior["request_digest"] = payload_digest(
        {key: prior[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
    )
    model = deepcopy(s.prior_model)
    model.update(arrived_at="MODEL#second", turn_id="second")
    model["responses_response"]["output"][0]["call_id"] = "call_second"
    job = {
        **s.prior_job,
        "arrived_at": "VALIDATION#" + operation_id,
        "operation_id": operation_id,
        "created_at": 92,
        "delivered_at": 93,
        "started_at": 94,
        "settled_at": 97,
        "result": content["result"],
        "result_digest": payload_digest(content["result"]),
    }
    s.native["validation_operation_count"] = 3
    s.put()
    for table, row in (("requests", prior), ("requests", model), ("validation", job)):
        s.client.put_item(TableName=table, Item=_serialize(row))
    before = inventories(s)
    assert (await inspect(s))["allowed"] is not overlap
    assert inventories(s) == before


@pytest.mark.parametrize(
    "fault",
    [
        "unknown_content",
        "unknown_error",
        "unknown_result",
        "unknown_time",
        "unknown_job_predates_call",
        "missing_unknown_field",
        "prior_pending",
        "prior_error",
        "prior_model",
        "prior_result",
        "prior_artifact",
        "prior_length",
        "prior_identity",
        "job_digest",
        "job_order",
        "prior_job_predates_call",
        "tool_order",
        "missing_job",
    ],
)
async def test_serial_recovery_rejects_ambiguous_or_unbound_evidence(cancelled_after_timeout, fault):
    s = cancelled_after_timeout
    if fault == "unknown_content":
        s.tool["content"] = "{}"
    elif fault == "unknown_error":
        s.tool["is_error"] = True
    elif fault == "unknown_result":
        s.tool["result"] = None
    elif fault == "unknown_time":
        s.tool["completed_at"] = "1970-01-01T00:02:01Z"
    elif fault == "unknown_job_predates_call":
        s.tool["claimed_at"] = "1970-01-01T00:01:41Z"
    elif fault == "missing_unknown_field":
        del s.tool["content"]
    elif fault == "prior_pending":
        s.prior["operation_status"] = "pending"
    elif fault == "prior_error":
        s.prior["is_error"] = True
    elif fault == "prior_model":
        s.prior_model["responses_response"]["output"][0]["call_id"] = "other"
    elif fault in {"prior_result", "prior_artifact", "prior_length"}:
        content = json.loads(s.prior["content"])
        if fault == "prior_result":
            content["result"]["status"] = "passed"
        elif fault == "prior_artifact":
            content["artifact"]["content_sha256"] = "0" * 64
        else:
            content["artifact"]["byte_length"] += 1
        s.prior["content"] = rfc8785.dumps(content).decode()
    elif fault == "prior_identity":
        s.prior["runtime_attempt_id"] = OWNER
    elif fault == "job_digest":
        s.prior_job["result_digest"] = "0" * 64
    elif fault == "job_order":
        s.prior_job["settled_at"] = 103
    elif fault == "prior_job_predates_call":
        s.prior["claimed_at"] = "1970-01-01T00:00:51Z"
    elif fault == "tool_order":
        s.prior["completed_at"] = "1970-01-01T00:01:50Z"
    s.put()
    if fault == "missing_job":
        s.client.delete_item(TableName="validation", Key=_serialize({k: s.prior_job[k] for k in ("event_id", "arrived_at")}))
    before = inventories(s)
    assert (await inspect(s))["allowed"] is False
    assert inventories(s) == before
    s.budget.settle_admission.assert_not_called()
