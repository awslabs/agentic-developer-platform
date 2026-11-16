"""AWS evidence must identify one bounded request; partial inventories refuse."""

import gzip
import io
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

from src.agentauth.task_logged_response_evidence import AwsLoggedResponseEvidence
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
