"""AWS evidence must identify one bounded request; partial inventories refuse."""

import gzip
import io
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

from src.agentauth.task_logged_response_evidence import AwsLoggedMessagesEvidence, AwsLoggedResponseEvidence
from src.agentauth.task_model_binding import TASK_REQUEST_SHAPE
from tests.agentauth.test_task_logged_messages_recovery import native_response
from tests.agentauth.test_task_logged_response_recovery import logged

REQUEST = "72ed4849-2e94-4ac5-88c2-d1cd156c0702"
ACCOUNT = "123456789012"
REGION = "us-east-1"


@pytest.fixture
def evidence():
    operation = {"model_id": "openai.gpt-6-sol", "claimed_at": "2026-01-01T09:59:58Z"}
    event, request = logged(operation)
    event["requestId"] = REQUEST
    key = f"large-data/AWSLogs/{ACCOUNT}/BedrockModelInvocationLogs/{REGION}/2026/01/01/09/data/{REQUEST}_input.json.gz"
    event["input"]["inputBodyS3Path"] = "s3://fixture-logs/" + key
    clients = {name: Mock() for name in ("sts", "logs", "s3")}
    clients["sts"].get_caller_identity.return_value = {"Account": ACCOUNT}
    clients["logs"].filter_log_events.return_value = {"events": [{"eventId": "event", "message": json.dumps(event)}]}
    body = io.BytesIO(gzip.compress(json.dumps(request).encode()))
    clients["s3"].get_object.return_value = {"Body": body, "VersionId": "version"}
    session = Mock()
    session.client.side_effect = lambda name, **kwargs: clients[name]
    return SimpleNamespace(
        reader=AwsLoggedResponseEvidence(
            session, account=ACCOUNT, region=REGION, log_group="logs", input_bucket="fixture-logs", provider_request_id=REQUEST
        ),
        clients=clients,
        operation=operation,
        grant={"model_binding": {"model_id": operation["model_id"], "transport": "openai_responses"}},
        event=event,
        key=key,
        body=body,
    )


@pytest.mark.asyncio
async def test_exact_aws_reads_bind_digest_and_discard_partial_output(evidence):
    s = evidence
    proof = await s.reader.read(s.operation, s.grant)
    assert proof["response"]["output"] == []
    assert proof["request_digest"] == s.operation["request_digest"]
    assert proof["provenance"]["input_version"] == "version"
    assert s.body.closed
    s.clients["s3"].get_object.assert_called_once_with(Bucket="fixture-logs", Key=s.key)
    args = s.clients["logs"].filter_log_events.call_args.kwargs
    assert args["endTime"] - args["startTime"] == 122000
    assert args["limit"] == 20 and REQUEST in args["filterPattern"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind", ["account", "missing", "duplicate", "pagination", "wrong_request", "bucket", "key", "compressed", "decoded", "digest", "denied"]
)
async def test_untrusted_or_incomplete_aws_evidence_refuses(evidence, kind):
    s = evidence
    event = deepcopy(s.event)
    if kind == "account":
        s.clients["sts"].get_caller_identity.return_value = {"Account": "other"}
    elif kind == "missing":
        s.clients["logs"].filter_log_events.return_value = {"events": []}
    elif kind == "duplicate":
        page = s.clients["logs"].filter_log_events.return_value
        page["events"] *= 2
    elif kind == "pagination":
        s.clients["logs"].filter_log_events.return_value = {"events": [], "nextToken": "repeated"}
    elif kind in {"wrong_request", "bucket", "key"}:
        if kind == "wrong_request":
            event["requestId"] = "other"
        elif kind == "bucket":
            event["input"]["inputBodyS3Path"] = "s3://other/" + s.key
        else:
            event["input"]["inputBodyS3Path"] = "s3://fixture-logs/" + s.key.replace(REQUEST, "other")
        s.clients["logs"].filter_log_events.return_value = {"events": [{"eventId": "event", "message": json.dumps(event)}]}
    elif kind in {"compressed", "decoded"}:
        raw = b"x" * 1048577
        s.clients["s3"].get_object.return_value = {"Body": io.BytesIO(raw if kind == "compressed" else gzip.compress(raw))}
    elif kind == "digest":
        s.operation["request_digest"] = "a" * 64
    else:
        s.clients["s3"].get_object.side_effect = ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
    with pytest.raises((ValueError, ClientError)):
        await s.reader.read(s.operation, s.grant)


@pytest.fixture
def inline_messages(evidence):
    s = evidence
    event, request = native_response(s.operation)
    event["requestId"] = REQUEST
    event["input"]["inputBodyJson"] = request
    s.event = event
    s.grant = {"model_binding": {"model_id": s.operation["model_id"], "transport": "anthropic_messages", "request_shape_version": TASK_REQUEST_SHAPE}}
    s.reader = AwsLoggedMessagesEvidence(
        s.reader.session, account=ACCOUNT, region=REGION, log_group="logs", input_bucket="fixture-logs", provider_request_id=REQUEST
    )
    return s


@pytest.mark.asyncio
async def test_messages_inline_input_requires_complete_inventory_without_s3_read(inline_messages):
    s = inline_messages
    s.clients["logs"].filter_log_events.side_effect = [
        {"events": [{"eventId": "event", "message": json.dumps(s.event)}], "nextToken": "finish-inventory"},
        {"events": []},
    ]
    proof = await s.reader.read(s.operation, s.grant)
    assert proof["request_digest"] == s.operation["request_digest"]
    assert proof["response"]["content"] == [{"type": "text", "text": "{}"}]
    assert proof["response"]["usage"]["output_tokens"] == 8
    assert proof["provenance"]["input_source"] == "cloudwatch_inline"
    s.clients["s3"].get_object.assert_not_called()
    assert s.clients["logs"].filter_log_events.call_count == 2
    assert s.clients["logs"].filter_log_events.call_args.kwargs["nextToken"] == "finish-inventory"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["duplicate_later", "unfinished", "oversized", "ambiguous", "legacy", "digest"])
async def test_inline_messages_reject_ambiguous_unbound_or_incomplete_evidence(inline_messages, kind):
    s = inline_messages
    event = deepcopy(s.event)
    if kind == "oversized":
        event["input"]["inputBodyJson"]["system"] = "x" * 65537
    elif kind == "ambiguous":
        event["input"]["inputBodyS3Path"] = "s3://fixture-logs/" + s.key
    elif kind == "legacy":
        s.reader = AwsLoggedResponseEvidence(
            s.reader.session, account=ACCOUNT, region=REGION, log_group="logs", input_bucket="fixture-logs", provider_request_id=REQUEST
        )
    elif kind == "digest":
        event["input"]["inputBodyJson"]["max_tokens"] = 128
    page = {"events": [{"eventId": "event", "message": json.dumps(event)}]}
    if kind == "duplicate_later":
        s.clients["logs"].filter_log_events.side_effect = [{**page, "nextToken": "more"}, page]
    elif kind == "unfinished":
        s.clients["logs"].filter_log_events.side_effect = [{**page, "nextToken": "0"}] + [{"events": [], "nextToken": str(i)} for i in range(1, 10)]
    else:
        s.clients["logs"].filter_log_events.return_value = page
    with pytest.raises(ValueError):
        await s.reader.read(s.operation, s.grant)
    s.clients["s3"].get_object.assert_not_called()
