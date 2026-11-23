"""Exact canceled-message acknowledgment against a real local SQS emulator."""

import copy
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock
import uuid

import boto3
from moto import mock_aws
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import producer


@pytest.fixture
def retirement(monkeypatch):
    with mock_aws():
        sqs = boto3.client("sqs", region_name="us-east-1")
        url = sqs.create_queue(QueueName="owned.fifo", Attributes={"FifoQueue": "true"})["QueueUrl"]
        arn = sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
        b = {"instance": "https://gitlab.example.test", "project_id": 2, "human_id": 12, "issue_iid": 1,
             "tenant_id": "tenant", "product_id": "product", "adp_project_id": "project", "repo": "group/repo",
             "run_nonce": "0123456789abcdef", "run_id": "fixture-owned", "queue_url": url, "queue_arn": arn,
             "kube_context": "original", "gateway_origin": "https://gateway.example.test/api", "adp_token_file": "private"}
        invocation = str(uuid.uuid5(uuid.NAMESPACE_URL, b["instance"] + "#2:note:1"))
        command = str(uuid.uuid4())
        text = "native note\n<!-- adp-qualification:0123456789abcdef -->"
        body = {"message_id": invocation, "tenant_id": "tenant", "channel": "gitlab", "product_id": "product", "project_id": "project",
                "arrived_at": "2026-11-23T20:00:00+00:00", "actor": {"user_id": "human", "is_bot": False},
                "correlation": {"correlation_id": invocation, "root_human_id": "human", "is_human_rooted": True},
                "source_ref": {"repo": "group/repo", "issue": 1},
                "payload": {"source": {"instance": b["instance"], "project_id": 2, "issue_iid": 1}, "content": {"body": text}}}
        receipt = {"schema_version": "1.0", "run_id": invocation, "command_id": command, "status": "cancelled_before_bootstrap",
                   "tenant_id": "tenant", "human_id": "human", "product_id": "product", "project_id": "project", "provider": "gitlab",
                   "provider_instance": b["instance"], "provider_project_id": 2, "provider_human_id": "12", "repo": "group/repo", "issue_number": 1,
                   "attempt": 1, "bootstrap_fenced": True, "runtime_authority_issued": False, "queue_settled": False, "workload_absence_verified": False,
                   "arrived_at": body["arrived_at"], "completed_at": "2026-11-23T20:01:00+00:00", "body_digest": "a" * 64,
                   "envelope_digest": hashlib.sha256(producer.canonical(body).encode()).hexdigest()}
        life = object.__new__(producer.Lifecycle)
        life.b, life.env = b, {}
        life.owned = {"hook": None, "note_id": 1, "note_body_sha256": hashlib.sha256(b"native note").hexdigest()}
        life.cloud, life.initialize, life.state, life.live_fixture = Mock(), Mock(), Mock(), Mock()
        life.record = lambda **values: life.owned.update(values)
        native = SimpleNamespace(call=Mock(return_value={"id": 1, "author": {"id": 12}, "body": text}), pages=Mock(return_value=[]))
        life.native = Mock(return_value=native)
        api = SimpleNamespace(call=Mock(side_effect=lambda *args: copy.deepcopy(receipt)))
        monkeypatch.setattr(producer, "Native", lambda *args: api)
        monkeypatch.setattr(producer, "private_token", lambda *args: "synthetic-local-session")
        monkeypatch.setattr(producer, "run", Mock(return_value=b'{"items":[]}'))
        lam = SimpleNamespace(list_event_source_mappings=Mock(return_value={"EventSourceMappings": []}))
        life.session = SimpleNamespace(client=lambda name: sqs if name == "sqs" else lam)
        def publish(value=None):
            return sqs.send_message(QueueUrl=url, MessageBody=producer.canonical(body if value is None else value),
                MessageGroupId="owned-group", MessageDeduplicationId=invocation)["MessageId"]
        yield SimpleNamespace(life=life, sqs=sqs, url=url, body=body, receipt=receipt, invocation=invocation, command=command,
                              publish=publish, api=api, native=native, lam=lam)


def execute(case):
    return case.life.retire_cancelled_message(case.invocation, case.command)


def counts(case):
    return case.sqs.get_queue_attributes(QueueUrl=case.url, AttributeNames=["All"])["Attributes"]


def test_exact_envelope_deleted_once_and_replay_reauthenticates(retirement):
    message = retirement.publish()
    result = execute(retirement)
    assert result["status"] == "settled" and result["message_id"] == message and result["delete_acknowledged"] is True
    assert counts(retirement)["ApproximateNumberOfMessages"] == "0"
    assert execute(retirement)["status"] == "settled"
    retirement.api.call.side_effect = producer.Refused("session revoked")
    with pytest.raises(producer.Refused):
        execute(retirement)
    assert all(call.args[0] == "GET" for call in retirement.native.call.call_args_list)
    retirement.life.state.assert_called()


@pytest.mark.parametrize("changes", [{"message_id": "foreign"}, {"tenant_id": "other"}, {"product_id": "other"}, {"channel": "github"}])
def test_foreign_or_tampered_message_stays_unacknowledged(retirement, changes):
    retirement.publish({**retirement.body, **changes})
    with pytest.raises(producer.Refused):
        execute(retirement)
    assert counts(retirement)["ApproximateNumberOfMessagesNotVisible"] == "1"
    assert retirement.life.owned["queue_retirement"]["status"] == "receive_pending"


@pytest.mark.parametrize("field,value", [("bootstrap_fenced", False), ("runtime_authority_issued", True),
    ("provider_human_id", "99"), ("command_id", "other"), ("project_id", "other"), ("attempt", True)])
def test_invalid_cancellation_receipt_never_receives(retirement, field, value):
    retirement.publish()
    retirement.receipt[field] = value
    with pytest.raises(producer.Refused):
        execute(retirement)
    assert counts(retirement)["ApproximateNumberOfMessages"] == "1"
    assert "queue_retirement" not in retirement.life.owned


def empty_polls(case, monkeypatch, before_receive=None):
    receive = case.sqs.receive_message
    calls = []
    def bounded(**kwargs):
        assert kwargs["WaitTimeSeconds"] == 20 and kwargs["MaxNumberOfMessages"] == 1 and kwargs["VisibilityTimeout"] == 30
        intent = case.life.owned["queue_retirement"]
        assert intent["status"] == "absence_observation_pending"
        assert "message_id" not in intent and "received_at" not in intent
        calls.append(kwargs)
        if before_receive:
            before_receive(len(calls))
        return receive(**{**kwargs, "WaitTimeSeconds": 0})
    monkeypatch.setattr(case.sqs, "receive_message", bounded)
    return calls


def test_empty_queue_records_only_bounded_absence_and_replay_reauthenticates(retirement, monkeypatch):
    polls = empty_polls(retirement, monkeypatch)
    delete = Mock()
    monkeypatch.setattr(retirement.sqs, "delete_message", delete)
    result = execute(retirement)
    assert result["status"] == "empty_observed_without_verified_receive"
    assert result["delete_attempted"] is False and result["delete_acknowledged"] is False
    assert result["deletion_outcome"] == "not_attempted" and result["absence_cause"] == "unknown"
    assert result["queue_empty_observed"] is True and result["bootstrap_fenced"] is True
    assert "message_id" not in result and "received_at" not in result
    assert "queue_settled" not in result and "workload_absence_verified" not in result
    assert len(polls) == result["empty_long_polls"] == 2 and result["quiescent_snapshots"] == 3
    assert retirement.native.pages.call_count == retirement.lam.list_event_source_mappings.call_count == 3
    assert retirement.api.call.call_count == 4  # Initial authorization and each complete quiescence snapshot.
    delete.assert_not_called()
    assert execute(retirement) == result and len(polls) == 2
    retirement.api.call.side_effect = producer.Refused("session revoked")
    with pytest.raises(producer.Refused, match="revoked"):
        execute(retirement)


@pytest.mark.parametrize("poll", [1, 2])
def test_exact_delivery_encountered_during_absence_uses_original_envelope_verifier(retirement, monkeypatch, poll):
    published = []
    polls = empty_polls(retirement, monkeypatch,
                        lambda number: published.append(retirement.publish()) if number == poll else None)
    result = execute(retirement)
    assert len(polls) == poll
    assert result["status"] == "settled" and result["delete_acknowledged"] is True and result["message_id"] == published[0]
    assert counts(retirement)["ApproximateNumberOfMessages"] == "0"


@pytest.mark.parametrize("poll", [1, 2])
def test_unknown_delivery_during_absence_stays_unacknowledged_with_durable_blocker(retirement, monkeypatch, poll):
    polls = empty_polls(retirement, monkeypatch,
                        lambda number: retirement.publish({**retirement.body, "tenant_id": "foreign"}) if number == poll else None)
    delete = Mock()
    monkeypatch.setattr(retirement.sqs, "delete_message", delete)
    with pytest.raises(producer.Refused, match="exact cancelled"):
        execute(retirement)
    assert len(polls) == poll and counts(retirement)["ApproximateNumberOfMessagesNotVisible"] == "1"
    intent = retirement.life.owned["queue_retirement"]
    assert intent["status"] == "absence_observation_pending" and "message_id" not in intent and "received_at" not in intent
    with pytest.raises(producer.Refused):
        execute(retirement)
    assert len(polls) == poll
    delete.assert_not_called()


@pytest.mark.parametrize("message_received", [False, True])
def test_failed_absence_receive_cannot_be_retried_as_clean_absence(retirement, monkeypatch, message_received):
    receive = retirement.sqs.receive_message
    calls = []
    def unknown(**kwargs):
        calls.append(kwargs)
        assert retirement.life.owned["queue_retirement"]["status"] == "absence_observation_pending"
        if message_received:
            retirement.publish()
            receive(**{**kwargs, "WaitTimeSeconds": 0})
        raise RuntimeError("receive response unavailable")
    monkeypatch.setattr(retirement.sqs, "receive_message", unknown)
    with pytest.raises(RuntimeError, match="unavailable"):
        execute(retirement)
    intent = retirement.life.owned["queue_retirement"]
    assert intent["status"] == "absence_observation_pending" and intent["delete_attempted"] is False
    assert "message_id" not in intent and "received_at" not in intent
    with pytest.raises(producer.Refused):
        execute(retirement)
    assert len(calls) == 1


@pytest.mark.parametrize("prior_status", ["absence_observation_pending", "receive_pending"])
def test_interrupted_unverified_intent_is_not_rewritten_as_absence(retirement, monkeypatch, prior_status):
    polls = empty_polls(retirement, monkeypatch)
    complete = execute(retirement)
    retirement.life.owned["queue_retirement"] = {k: complete[k] for k in
        ("invocation_id", "command_id", "run_nonce", "cancellation_sha256", "envelope_digest")}
    retirement.life.owned["queue_retirement"]["status"] = prior_status
    with pytest.raises(producer.Refused, match="review|history"):
        execute(retirement)
    assert len(polls) == 2
    assert retirement.life.owned["queue_retirement"]["status"] == prior_status


@pytest.mark.parametrize("change", ["receipt", "ownership", "consumer", "visible_delivery"])
def test_absence_requires_unchanged_full_quiescence_after_each_empty_poll(retirement, monkeypatch, change):
    polls = empty_polls(retirement, monkeypatch)
    receive = retirement.sqs.receive_message
    def changed(**kwargs):
        result = receive(**kwargs)
        if change == "receipt":
            retirement.receipt["completed_at"] = "changed"
        elif change == "ownership":
            retirement.life.live_fixture.side_effect = producer.Refused("fixture ownership changed")
        elif change == "consumer":
            retirement.lam.list_event_source_mappings.return_value = {"EventSourceMappings": [{"UUID": "new-consumer"}]}
        else:
            retirement.publish()
        return result
    monkeypatch.setattr(retirement.sqs, "receive_message", changed)
    with pytest.raises(producer.Refused):
        execute(retirement)
    assert len(polls) == 1 and retirement.life.owned["queue_retirement"]["status"] == "absence_observation_pending"


def test_late_delivery_after_absence_observation_requires_review_without_receive(retirement, monkeypatch):
    polls = empty_polls(retirement, monkeypatch)
    original = execute(retirement)
    retirement.publish()
    with pytest.raises(producer.Refused, match="late delivery"):
        execute(retirement)
    assert len(polls) == 2 and retirement.life.owned["queue_retirement"] == original
    assert counts(retirement)["ApproximateNumberOfMessages"] == "1"


def test_retained_hook_or_consumer_blocks_receive(retirement):
    retirement.publish()
    retirement.native.pages.return_value = [{"id": 99, "note_events": True}]
    with pytest.raises(producer.Refused, match="hook"):
        execute(retirement)
    retirement.native.pages.return_value = []
    retirement.lam.list_event_source_mappings.return_value = {"EventSourceMappings": [{"UUID": "consumer"}]}
    with pytest.raises(producer.Refused, match="consumer"):
        execute(retirement)
    assert counts(retirement)["ApproximateNumberOfMessages"] == "1"


def test_owned_job_absence_comes_from_full_api_not_empty_ledger(retirement, monkeypatch):
    retirement.publish()
    monkeypatch.setattr(producer, "run", lambda *a, **k: json.dumps({"items": [{"metadata": {"name": "worker", "labels": {"run": "fixture-owned"}}}]}).encode())
    with pytest.raises(producer.Refused, match="worker"):
        execute(retirement)
    assert counts(retirement)["ApproximateNumberOfMessages"] == "1"


def test_lost_delete_response_reconciles_recorded_exact_receive_without_replay(retirement, monkeypatch):
    retirement.publish()
    original = retirement.sqs.delete_message
    def ambiguous(**kwargs):
        original(**kwargs)
        raise RuntimeError("response lost")
    monkeypatch.setattr(retirement.sqs, "delete_message", ambiguous)
    with pytest.raises(RuntimeError):
        execute(retirement)
    assert retirement.life.owned["queue_retirement"]["status"] == "delete_pending"
    with pytest.raises(producer.Refused, match="visibility window"):
        execute(retirement)
    retirement.life.owned["queue_retirement"]["received_at"] -= 33
    receive = retirement.sqs.receive_message
    def no_real_wait(**kwargs):
        assert kwargs["WaitTimeSeconds"] == 20
        return receive(**{**kwargs, "WaitTimeSeconds": 0})
    monkeypatch.setattr(retirement.sqs, "receive_message", no_real_wait)
    result = execute(retirement)
    assert result["status"] == "empty_observed_after_verified_receive" and result["delete_acknowledged"] is False
    assert result["deletion_outcome"] == "unconfirmed" and result["empty_long_poll_seconds"] == 20
    assert result["queue_empty_observed"] is True
