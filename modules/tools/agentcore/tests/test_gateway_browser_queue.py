"""The Gateway browser claim and FIFO consumer use owned operation/view fences."""

import base64
import hashlib
import json
import os

import boto3
import pytest
from fastapi import HTTPException
from moto import mock_aws

from agentcore_tools.browser_http import BrowserConsumer
from agentcore_tools.gateway_browser import GatewayBrowser, GatewayBrowserConsumer, GatewayBrowserProvider
from agentcore_tools.mcp_adapter import dispatch_stateful

EXECUTION = "00000000-0000-4000-8000-000000000101"
START_ID = "00000000-0000-4000-8000-000000000102"
STEP_ID = "00000000-0000-4000-8000-000000000103"
SESSION = "a" * 64
CLAIMS = {"principal": {"tenant_id": "tenant-one", "user_id": "user-one", "team_id": "team-one"},
          "receipt_id": "start-receipt"}
START = {"execution_id": EXECUTION, "request_id": START_ID, "url": "https://example.com"}
STEP = {"execution_id": EXECUTION, "request_id": STEP_ID, "session_id": SESSION,
        "view_id": "view-one", "action": "screenshot"}


@pytest.fixture
def browser(monkeypatch):
    with mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
        table = dynamodb.create_table(TableName="browser-operations", BillingMode="PAY_PER_REQUEST",
            KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"},
                       {"AttributeName": "arrived_at", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "event_id", "AttributeType": "S"},
                                  {"AttributeName": "arrived_at", "AttributeType": "S"}])
        queue = boto3.client("sqs", region_name="us-east-1")
        url = queue.create_queue(QueueName="browser.fifo", Attributes={"FifoQueue": "true"})["QueueUrl"]
        monkeypatch.setenv("AWS_REGION", "us-east-1")
        monkeypatch.setenv("BROWSER_QUEUE_URL", url)
        monkeypatch.setenv("BROWSER_OPERATIONS_TABLE", table.name)
        yield GatewayBrowser(table=table, queue=queue, clock=lambda: 1000)


def submit(browser, operation, arguments, claims=CLAIMS):
    return browser.submit(operation, arguments, claims, lambda: (claims, arguments, "browser", operation),
                          "signed-original")


def receive(browser):
    response = browser.queue.receive_message(QueueUrl=os.environ["BROWSER_QUEUE_URL"])
    assert len(response.get("Messages", [])) == 1
    message = response["Messages"][0]
    browser.queue.delete_message(QueueUrl=os.environ["BROWSER_QUEUE_URL"],
                                 ReceiptHandle=message["ReceiptHandle"])
    return message["Body"]


def test_owner_view_and_generation_flow_through_fifo_after_restart(browser):
    queued = submit(browser, "start", START)
    assert queued["status"] == "pending" and queued["generation"] == 1
    message = receive(browser)
    assert json.loads(message)["generation"] == 1
    restarted = GatewayBrowser(table=browser.table, queue=browser.queue, clock=lambda: 1000)
    dispatched = []

    def dispatch(operation, arguments, claims):
        dispatched.append((operation, arguments, claims))
        return {"status": "confirmed", "session_id": SESSION,
                "view_id": "view-one" if operation == "start" else "view-two"}

    consumer = GatewayBrowserConsumer(restarted, lambda envelope: envelope["claims"], dispatch)
    consumer.consume(message)
    consumer.consume(message)
    assert len(dispatched) == 1
    assert submit(restarted, "start", START)["status"] == "confirmed"
    foreign = {**CLAIMS, "principal": {**CLAIMS["principal"], "user_id": "user-two"}}
    with pytest.raises(HTTPException) as missing:
        submit(restarted, "step", STEP, foreign)
    assert missing.value.status_code == 404
    with pytest.raises(HTTPException) as conflict:
        submit(restarted, "start", {**START, "url": "https://example.org"})
    assert conflict.value.status_code == 409
    step = submit(restarted, "step", STEP)
    assert step["generation"] == 1
    step_message = receive(restarted)
    consumer.consume(step_message)
    assert len(dispatched) == 2
    assert submit(restarted, "step", STEP)["status"] == "confirmed"
    with pytest.raises(HTTPException) as stale:
        submit(restarted, "inspect", {**STEP, "request_id": "00000000-0000-4000-8000-000000000104"})
    assert stale.value.status_code == 404
    assert restarted._read(restarted._partition(CLAIMS, EXECUTION), "SESSION")["generation"] == 2


def test_tampered_queue_and_revocation_cannot_dispatch(browser):
    submit(browser, "start", START)
    message = receive(browser)
    dispatched = []
    consumer = GatewayBrowserConsumer(browser, lambda envelope: {"principal": {"user_id": "revoked"}},
                                       lambda *args: dispatched.append(args))
    tampered = json.loads(message)
    tampered["arguments"]["url"] = "https://other.example"
    tampered["generation"] = 9
    consumer.reauthorize = lambda envelope: envelope["claims"]
    consumer.consume(json.dumps(tampered))
    assert dispatched == []
    assert browser._read(browser._partition(CLAIMS, EXECUTION), "OP#" + START_ID)["state"] == "queued"
    def revoked(envelope):
        raise HTTPException(403, "grant revoked")

    consumer.reauthorize = revoked
    consumer.consume(message)
    assert dispatched == []
    assert browser._read(browser._partition(CLAIMS, EXECUTION), "OP#" + START_ID)["state"] == "failed"


def test_lost_consumer_response_does_not_repeat_uncertain_navigation(browser):
    submit(browser, "start", START)
    start_message = receive(browser)
    consumer = GatewayBrowserConsumer(browser, lambda envelope: envelope["claims"],
        lambda *args: {"status": "confirmed", "session_id": SESSION, "view_id": "view-one"})
    consumer.consume(start_message)
    submit(browser, "step", STEP)
    message = receive(browser)
    called = []

    def navigation(*args):
        called.append(args)
        raise TimeoutError("response lost after navigation")

    consumer.dispatch = navigation
    consumer.consume(message)
    consumer.consume(message)
    assert len(called) == 1
    assert submit(browser, "step", STEP)["status"] == "unknown"
    with pytest.raises(HTTPException) as duplicate:
        submit(browser, "step", {**STEP, "request_id": "00000000-0000-4000-8000-000000000106"})
    assert duplicate.value.status_code == 409
    assert browser._read(browser._partition(CLAIMS, EXECUTION), "SESSION")["view_id"] == "view-one"


def test_stale_queued_view_is_rejected_without_second_action(browser):
    submit(browser, "start", START)
    consumer = GatewayBrowserConsumer(browser, lambda envelope: envelope["claims"],
        lambda operation, *args: {"status": "confirmed", "session_id": SESSION,
                                  "view_id": "view-one" if operation == "start" else "view-two"})
    consumer.consume(receive(browser))
    submit(browser, "step", STEP)
    another = {**STEP, "request_id": "00000000-0000-4000-8000-000000000105",
               "action": "back"}
    submit(browser, "step", another)
    consumer.consume(receive(browser))
    consumer.consume(receive(browser))
    assert submit(browser, "step", another)["status"] == "failed"
    assert browser._read(browser._partition(CLAIMS, EXECUTION), "SESSION")["view_id"] == "view-two"


def test_actual_browser_consumer_routes_gateway_envelopes_only_with_reauthorization(browser):
    submit(browser, "start", START)
    message = receive(browser)
    direct = BrowserConsumer(browser.table)
    with pytest.raises(HTTPException) as unavailable:
        direct.consume(message)
    assert unavailable.value.status_code == 503
    calls = []
    authorized = GatewayBrowserConsumer(browser, lambda envelope: envelope["claims"],
        lambda operation, args, claims: (calls.append(operation) or
            {"status": "confirmed", "session_id": SESSION, "view_id": "view-one"}))
    direct.gateway_consumer = authorized
    direct.consume(message)
    direct.consume(message)
    assert calls == ["start"]
    assert submit(browser, "start", START)["status"] == "confirmed"


def test_actual_queue_provider_evidence_restart_and_owned_close(browser):
    calls = []

    def request(operation, payload):
        calls.append(operation)
        if operation == "start":
            return {"session_token": "private-token", "view_id": "view-one",
                    "manifest": {"session_id": "private-provider"}, "observations": [{"title": "Example"}]}
        assert payload["session_token"] == "private-token"
        if operation == "step":
            assert payload["view_id"] == "view-one"
            return {"view_id": "view-two", "observations": [{"text": "Example Domain"}]}
        return {"cleanup_status": "stopped", "session_open": False}

    consumer = BrowserConsumer(browser.table, gateway_consumer=GatewayBrowserConsumer(browser,
        lambda envelope: envelope["claims"], GatewayBrowserProvider(browser, request=request)))
    submit(browser, "start", START)
    consumer.consume(receive(browser))
    started = browser.operation_get({"execution_id": EXECUTION, "request_id": START_ID}, CLAIMS)
    assert started["status"] == "confirmed"
    handle = started["result"]["session_id"]
    assert len(handle) == 64
    restarted = GatewayBrowser(table=browser.table, queue=browser.queue, clock=lambda: 1000)
    step = {**STEP, "session_id": handle}
    submit(restarted, "step", step)
    restarted_consumer = BrowserConsumer(browser.table, gateway_consumer=GatewayBrowserConsumer(restarted,
        lambda envelope: envelope["claims"], GatewayBrowserProvider(restarted, request=request)))
    restarted_consumer.consume(receive(restarted))
    receipt = restarted.operation_get({"execution_id": EXECUTION, "request_id": STEP_ID}, CLAIMS)
    assert receipt["status"] == "confirmed" and receipt["result"]["view_id"] == "view-two"
    artifact = restarted.artifact_read({"execution_id": EXECUTION, "artifact_id": STEP_ID}, CLAIMS)
    content = base64.b64decode(artifact["data_base64"])
    assert hashlib.sha256(content).hexdigest() == artifact["sha256"] == receipt["result"]["artifact"]["content_sha256"]
    foreign = {**CLAIMS, "principal": {**CLAIMS["principal"], "user_id": "foreign"}}
    with pytest.raises(HTTPException) as denied:
        restarted.artifact_read({"execution_id": EXECUTION, "artifact_id": STEP_ID}, foreign)
    assert denied.value.status_code == 404
    close_id = "00000000-0000-4000-8000-000000000107"
    submit(restarted, "close", {"execution_id": EXECUTION, "request_id": close_id,
                                 "session_id": handle})
    restarted_consumer.consume(receive(restarted))
    closed = restarted._read(restarted._partition(CLAIMS, EXECUTION), "OP#" + close_id)
    assert closed["state"] == "confirmed" and closed["result"]["termination_confirmed"] is True
    assert calls == ["start", "step", "close"]


def test_gateway_dispatch_refuses_until_consumer_ready_then_queues_signed_identity(browser, monkeypatch):
    def revalidate():
        return CLAIMS, START, "browser", "start"

    with pytest.raises(HTTPException) as unavailable:
        dispatch_stateful("browser", "start", START, CLAIMS, revalidate, "signed-original")
    assert unavailable.value.status_code == 503
    assert browser._read(browser._partition(CLAIMS, EXECUTION), "OP#" + START_ID) is None
    monkeypatch.setenv("ADP_GATEWAY_BROWSER_READY", "true")
    result = dispatch_stateful("browser", "start", START, CLAIMS, revalidate, "signed-original")
    assert result["status"] == "pending" and result["request_id"] == START_ID
    envelope = json.loads(receive(browser))
    assert envelope["arguments"] == START and envelope["assertion"] == "signed-original"
    operation = dispatch_stateful("browser", "operation_get",
        {"execution_id": EXECUTION, "request_id": START_ID}, CLAIMS, lambda: None)
    assert operation["status"] == "pending" and operation["receipt_id"] == CLAIMS["receipt_id"]


def cleanup_index(browser):
    browser.table.meta.client.update_table(TableName=browser.table.name,
        AttributeDefinitions=[{"AttributeName": "cleanup_partition", "AttributeType": "S"},
                              {"AttributeName": "next_cleanup_at", "AttributeType": "N"}],
        GlobalSecondaryIndexUpdates=[{"Create": {"IndexName": "cleanup-due",
            "KeySchema": [{"AttributeName": "cleanup_partition", "KeyType": "HASH"},
                          {"AttributeName": "next_cleanup_at", "KeyType": "RANGE"}],
            "Projection": {"ProjectionType": "ALL"}}}])


def test_expired_browser_session_reconciles_only_confirmed_provider_stop(browser):
    from agentcore_tools.gateway_browser import GatewayBrowserReconciler

    cleanup_index(browser)
    calls = []
    def request(operation, arguments):
        calls.append(operation)
        if operation == "start":
            return {"session_token": "owned-token", "manifest": {"session_id": "provider-one"},
                    "view_id": "view-one", "observations": []}
        return {"cleanup_status": "stopped", "session_open": False}

    provider = GatewayBrowserProvider(browser, request=request)
    original = {**CLAIMS, "run_expires_at": 1002}
    submit(browser, "start", START, original)
    GatewayBrowserConsumer(browser, lambda envelope: envelope["claims"], provider).consume(receive(browser))
    partition = browser._partition(original, EXECUTION)
    assert browser._read(partition, "SESSION")["state"] == "active"
    restarted = GatewayBrowser(table=browser.table, queue=browser.queue, clock=lambda: 1003)
    reconciler = GatewayBrowserReconciler(restarted, request)
    reconciler.run_once()
    reconciler.run_once()
    session = restarted._read(partition, "SESSION")
    assert session["state"] == "closed" and session["cleanup_status"] == "confirmed"
    assert calls == ["start", "close"]
    with pytest.raises(HTTPException) as fenced:
        submit(restarted, "step", STEP, original)
    assert fenced.value.status_code == 404


def test_ambiguous_browser_start_stays_unknown_when_cleanup_cannot_identify_provider(browser):
    from agentcore_tools.gateway_browser import GatewayBrowserReconciler

    cleanup_index(browser)
    claims = {**CLAIMS, "run_expires_at": 1002}
    submit(browser, "start", START, claims)
    def lose_start(operation, arguments, owner):
        raise RuntimeError("response lost")

    GatewayBrowserConsumer(browser, lambda envelope: envelope["claims"], lose_start).consume(receive(browser))
    restarted = GatewayBrowser(table=browser.table, queue=browser.queue, clock=lambda: 1003)
    calls = []
    GatewayBrowserReconciler(restarted, lambda operation, arguments: calls.append(operation)).run_once()
    session = restarted._read(restarted._partition(claims, EXECUTION), "SESSION")
    assert session["state"] == "closing" and "cleanup_status" not in session
    assert restarted.operation_get({"execution_id": EXECUTION, "request_id": START_ID}, claims)["status"] == "unknown"
    assert calls == []
