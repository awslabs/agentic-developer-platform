"""Definitive native rejection recovery keeps request, evidence and state fences."""

from copy import deepcopy
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

from botocore.exceptions import ClientError
import pytest

ROOT = Path(__file__).resolve().parents[4]
SPEC = importlib.util.spec_from_file_location(
    "continuum_recovery_driver",
    ROOT / "modules/L5-services/scripts/deploy-security-continuum.py",
)
DRIVER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DRIVER)
SUBMISSION = DRIVER.SUBMISSION


def config():
    return {
        "schema_version": 1,
        "environment": "dev",
        "account_id": "000000000000",
        "region": "us-east-1",
        "state_bucket": "example-state",
        "role_arn": "arn:aws:iam::000000000000:role/Operator",
        "selection": {
            "account_id": "000000000000",
            "region": "us-east-1",
            "tenant_id": "tenant",
            "product_id": "product",
            "project_id": "project",
            "connection_role_name": "ProductConnection",
            "source_bucket": "example-source",
            "source_connection_id": "connection",
            "external_id": "fictional-private-external-id-0123456789",
        },
    }


def request(selected=None):
    return SUBMISSION.request_for(
        (selected or config())["selection"],
        "ADP-Continuum-example",
        "arn:aws:iam::000000000000:role/continuum/integrations/ADP-Continuum-example",
    )


def denied(status=403, request_id="request-example", code="AccessDeniedException"):
    return ClientError(
        {
            "Error": {"Code": code, "Message": "private-provider-message"},
            "ResponseMetadata": {"HTTPStatusCode": status, "RequestId": request_id},
        },
        "CreateIntegration",
    )


def test_native_rejection_retains_request_and_retries_only_the_identical_body():
    receipt = {"result": "applied"}
    snapshots, calls = [], []

    def create(**body):
        calls.append(body)
        if len(calls) == 1:
            raise denied()
        return {"integrationId": "integration-example"}

    provider = SimpleNamespace(create_integration=create)
    def save(value):
        snapshots.append(deepcopy(value))
    with pytest.raises(ClientError):
        SUBMISSION.submit(provider, config(), request(), receipt, save)
    rejected = receipt["integration_submission"]
    assert snapshots[0]["integration_submission"]["status"] == "unknown"
    assert (
        rejected["status"] == "rejected"
        and rejected["rejection"]["request_id"] == "request-example"
    )
    assert "private-provider-message" not in json.dumps(receipt)
    assert config()["selection"]["external_id"] not in json.dumps(receipt)
    assert (
        SUBMISSION.submit(provider, config(), request(), receipt, save)
        == "integration-example"
    )
    assert calls == [request(), request()]
    assert receipt["integration_submission"]["status"] == "accepted"
    assert [
        attempt["status"] for attempt in receipt["integration_submission"]["attempts"]
    ] == ["rejected", "accepted"]
    assert (
        receipt["integration_submission"]["prior_rejection"]["request_id"]
        == "request-example"
    )


@pytest.mark.parametrize(
    "error",
    [
        denied(500),
        denied(request_id=None),
        denied(code="InternalServerException"),
        TimeoutError("transport unknown"),
    ],
)
def test_nondefinitive_outcome_never_replays(error):
    receipt = {"result": "applied"}
    calls = []

    def create(**body):
        calls.append(body)
        raise error

    provider = SimpleNamespace(create_integration=create)
    with pytest.raises(type(error)):
        SUBMISSION.submit(provider, config(), request(), receipt, lambda value: None)
    assert receipt["integration_submission"]["status"] == "unknown"
    with pytest.raises(ValueError, match="uncertain or differs"):
        SUBMISSION.submit(provider, config(), request(), receipt, lambda value: None)
    assert len(calls) == 1


@pytest.mark.parametrize("change", ["external_id", "token", "operator"])
def test_definitive_rejection_does_not_authorize_changed_request(change):
    selected, body = config(), request()
    receipt = {
        "integration_submission": {
            "status": "rejected",
            "binding": SUBMISSION.binding(selected, body),
            "rejection": {
                "source": "native_response",
                **SUBMISSION.native_error(denied()),
            },
        }
    }
    if change == "external_id":
        selected["selection"]["external_id"] += "changed"
        body = request(selected)
    elif change == "token":
        body["clientToken"] = "different-token"
    else:
        selected["role_arn"] += "Different"
    provider = SimpleNamespace(
        create_integration=lambda **body: pytest.fail(
            "changed request must not be sent"
        )
    )
    with pytest.raises(ValueError):
        SUBMISSION.submit(provider, selected, body, receipt, lambda value: None)


def reviewed_fixture(tmp_path):
    selected, body = config(), request()
    original = {"name": body["name"], "status": "unknown"}
    plan = b"exact-original-saved-plan"
    initial = {
        "result": "applied",
        "configuration_sha256": SUBMISSION.digest(selected),
        "plan_sha256": sha256(plan).hexdigest(),
        "integration_submission": original,
        "outputs": {
            "integration_name": {"value": body["name"]},
            "integration_role_arn": {
                "value": body["providerConfiguration"]["s3"]["roleArn"]
            },
        },
    }
    event = {
        "eventID": "event-example",
        "eventTime": "2026-11-11T12:00:00Z",
        "requestID": "request-example",
        "eventSource": "continuum.amazonaws.com",
        "eventName": "CreateIntegration",
        "errorCode": "AccessDenied",
        "awsRegion": selected["region"],
        "recipientAccountId": selected["account_id"],
        "requestParameters": None,
        "responseElements": None,
        "userIdentity": {
            "accountId": selected["account_id"],
            "sessionContext": {"sessionIssuer": {"arn": selected["role_arn"]}},
        },
    }
    evidence = {
        "schema_version": 1,
        "state": "reviewed_by_coordinator",
        "operation": "CreateIntegration",
        "source_driver_sha256": SUBMISSION.LEGACY_DRIVER_SHA256,
        "request": body,
        "request_sha256": SUBMISSION.digest(body),
        "initial_config_sha256": SUBMISSION.digest(selected),
        "initial_plan_sha256": sha256(plan).hexdigest(),
        "original_submission": original,
        "cloudtrail_event_file": "native-event.json",
        "cloudtrail_request_id": event["requestID"],
        "cloudtrail_event_time": event["eventTime"],
        "correlation_basis": "One captured deterministic request and matching rejected event.",
        "limitation": "AWS did not echo request parameters; operator reviewed reconstruction.",
        "coordinator_review": {
            "coordinator": "selected-operator",
            "reviewed_at": "2026-11-11T12:10:00Z",
            "authorization": "Only identical original request.",
        },
    }
    for name, value in (
        ("initial-receipt.json", initial),
        ("native-event.json", [event]),
        ("reviewed.json", evidence),
    ):
        (tmp_path / name).write_text(json.dumps(value))
    (tmp_path / "initial-sources.tfplan").write_bytes(plan)
    cloudtrail = SimpleNamespace(
        lookup_events=lambda **args: {
            "Events": [{"CloudTrailEvent": json.dumps(event)}]
        }
    )
    return selected, body, original, evidence, event, cloudtrail


def test_explicit_reviewed_legacy_rejection_rechecks_cloudtrail_and_preserves_originals(
    tmp_path,
):
    selected, body, original, evidence, event, cloudtrail = reviewed_fixture(tmp_path)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    rejected = SUBMISSION.reviewed_rejection(
        selected, body, original, tmp_path / "reviewed.json", cloudtrail
    )
    assert rejected["status"] == "rejected" and rejected[
        "binding"
    ] == SUBMISSION.binding(selected, body)
    assert rejected["rejection"]["request_reconstructed"] is True
    assert rejected["rejection"]["limitation"] == evidence["limitation"]
    assert rejected["rejection"]["event_id"] == event["eventID"]
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    calls = []
    provider = SimpleNamespace(
        create_integration=lambda **value: calls.append(value)
        or {"integrationId": "confirmed"}
    )
    SUBMISSION.submit(
        provider,
        selected,
        body,
        {"integration_submission": rejected},
        lambda value: None,
    )
    assert calls == [body]


@pytest.mark.parametrize(
    "change",
    [
        "unreviewed",
        "config",
        "plan",
        "request",
        "driver",
        "actor",
        "region",
        "event",
        "live_event",
        "unknown_body",
    ],
)
def test_reviewed_rejection_cannot_bypass_original_evidence(tmp_path, change):
    selected, body, original, evidence, event, cloudtrail = reviewed_fixture(tmp_path)
    if change == "unreviewed":
        evidence["state"] = "prepared_for_review"
    elif change == "config":
        selected["selection"]["external_id"] += "changed"
    elif change == "plan":
        (tmp_path / "initial-sources.tfplan").write_bytes(b"changed-plan")
    elif change == "request":
        evidence["request"]["clientToken"] = "different-token"
    elif change == "driver":
        evidence["source_driver_sha256"] = "f" * 64
    elif change == "actor":
        event["userIdentity"]["sessionContext"]["sessionIssuer"]["arn"] += "Other"
    elif change == "region":
        event["awsRegion"] = "us-west-2"
    elif change == "event":
        event["errorCode"] = "InternalServerError"
    elif change == "live_event":
        cloudtrail.lookup_events = lambda **args: {"Events": []}
    else:
        event["requestParameters"] = {"unrelated": "request"}
    (tmp_path / "reviewed.json").write_text(json.dumps(evidence))
    (tmp_path / "native-event.json").write_text(json.dumps([event]))
    with pytest.raises(ValueError):
        SUBMISSION.reviewed_rejection(
            selected, body, original, tmp_path / "reviewed.json", cloudtrail
        )


def test_driver_persists_successful_terraform_before_unknown_native_gate(
    tmp_path, monkeypatch
):
    import boto3

    selected = config()
    path = tmp_path / "config.json"
    path.write_text(json.dumps(selected))
    scope = sha256(
        json.dumps(
            [
                selected["selection"][key]
                for key in ("tenant_id", "product_id", "project_id")
            ],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()[:16]
    original = {"name": request()["name"], "status": "unknown"}
    DRIVER.OPERATOR.write_private(
        tmp_path / "receipt.json",
        {
            "account_id": selected["account_id"],
            "region": selected["region"],
            "scope": scope,
            "integration_submission": original,
        },
    )
    monkeypatch.setattr(DRIVER.INFRA.LIFECYCLE, "identity", lambda *args: None)
    monkeypatch.setattr(DRIVER, "verify_bucket", lambda *args: None)
    provider = SimpleNamespace(
        list_integrations=lambda **args: {"items": []},
        create_integration=lambda **args: pytest.fail("unknown cannot be retried"),
    )
    monkeypatch.setattr(boto3, "client", lambda service, **kwargs: provider)
    outputs = {
        "integration_name": {"value": request()["name"]},
        "integration_role_arn": {
            "value": request()["providerConfiguration"]["s3"]["roleArn"]
        },
    }

    def terraform(root, arguments, directory, environment):
        if arguments[0] == "plan":
            (directory / "sources.tfplan").write_bytes(b"plan")
        if arguments[0] == "output":
            return json.dumps(outputs)
        return "{}"

    monkeypatch.setattr(DRIVER.INFRA, "terraform", terraform)
    with pytest.raises(ValueError, match="uncertain or differs"):
        DRIVER.deploy(
            SimpleNamespace(
                config=path, receipt_dir=tmp_path, action="apply", active_operator=False
            )
        )
    retained = json.loads((tmp_path / "receipt.json").read_text())
    assert retained["result"] == "applied" and retained["outputs"] == outputs
    assert retained["integration_submission"] == original
