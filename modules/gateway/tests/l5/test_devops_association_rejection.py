"""Positive rejection evidence cannot be confused with absence or a lost response."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from l5_services.devops.resource_scope import ResourceSelection

from src.l5_devops_association_recovery import read_rejection


@pytest.fixture
def rejection():
    selection = ResourceSelection(
        account_id="123456789012",
        region="us-east-1",
        setup_role_arn="arn:aws:iam::123456789012:role/Connection",
        role_arn="arn:aws:iam::123456789012:role/reader",
        manage_role=True,
        workload_kind="lambda",
        resource_arn="arn:aws:lambda:us-east-1:123456789012:function:example",
        telemetry_arn="arn:aws:logs:us-east-1:123456789012:log-group:/aws/lambda/example:*",
        connection_ref=dict(
            tenant_id="tenant",
            project_id="project",
            source_connection_id="connection",
            record_id="connection",
            record_revision="one",
            record_type="credential",
        ),
        replace_association={"association_id": "association-one", "role_arn": "arn:aws:iam::123456789012:role/prior"},
    )
    now = datetime.now(UTC)
    event = {
        "eventID": "event-one",
        "requestID": "request-one",
        "eventTime": now.isoformat(),
        "eventName": "UpdateAssociation",
        "eventSource": "aidevops.amazonaws.com",
        "awsRegion": "us-east-1",
        "recipientAccountId": selection.account_id,
        "errorCode": "AccessDenied",
        "responseElements": {"message": "Denied", "Access-Control-Expose-Headers": "*"},
        "userIdentity": {
            "arn": "arn:aws:sts::123456789012:assumed-role/Connection/adp-l5-devops-worker-operatio",
            "sessionContext": {"sessionIssuer": {"arn": selection.setup_role_arn}},
        },
        "requestParameters": {
            "agentSpaceId": "space-one",
            "associationId": "association-one",
            "configuration": {"aws": {"accountId": selection.account_id, "accountType": "monitor", "assumableRoleArn": selection.role_arn}},
        },
    }
    native = Mock(spec=["get_association"])
    association = {
        "agentSpaceId": "space-one",
        "associationId": "association-one",
        "serviceId": "aws",
        "status": "valid",
        "configuration": {
            "aws": {"accountId": selection.account_id, "accountType": "monitor", "assumableRoleArn": selection.replace_association["role_arn"]}
        },
    }
    native.get_association.return_value = {"association": association}
    trail = Mock(spec=["lookup_events"])
    provider = SimpleNamespace(client=lambda name, **_: {"cloudtrail": trail, "devops-agent": native}[name])
    return SimpleNamespace(
        selection=selection,
        event=event,
        native=native,
        trail=trail,
        provider=provider,
        association=association,
        args=(provider, selection, "space-one", "operation-one", now - timedelta(minutes=1), now + timedelta(minutes=1)),
    )


def test_positive_denial_keeps_original_request_and_prior_association(rejection):
    r = rejection
    r.trail.lookup_events.return_value = {"Events": [{"CloudTrailEvent": json.dumps(r.event)}]}
    proof = read_rejection(*r.args)
    assert proof["retry_authorized"] is False and proof["audit"]["request_id"] == "request-one"
    assert proof["scope_fingerprint"] == r.selection.fingerprint()
    assert proof["association_readback"] == r.association
    r.native.get_association.assert_called_once_with(agentSpaceId="space-one", associationId="association-one")
    assert r.trail.lookup_events.call_args.kwargs["MaxResults"] == 50


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "success",
        "different_session",
        "different_issuer",
        "region",
        "account",
        "request",
        "time",
        "request_id",
        "partial",
        "duplicate",
        "response",
        "changed_prior",
        "pending_prior",
    ],
)
def test_missing_conflicting_or_incomplete_history_never_proves_rejection(rejection, change):
    r = rejection
    event = deepcopy(r.event)
    if change == "success":
        event.pop("errorCode")
    elif change == "different_session":
        event["userIdentity"]["arn"] += "other"
    elif change == "different_issuer":
        event["userIdentity"]["sessionContext"]["sessionIssuer"]["arn"] += "other"
    elif change == "region":
        event["awsRegion"] = "us-west-2"
    elif change == "account":
        event["recipientAccountId"] = "000000000000"
    elif change == "request":
        event["requestParameters"]["configuration"]["aws"]["assumableRoleArn"] += "other"
    elif change == "time":
        event["eventTime"] = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    elif change == "request_id":
        event.pop("requestID")
    elif change == "response":
        event["responseElements"]["association"] = r.association
    elif change == "changed_prior":
        r.association["configuration"]["aws"]["assumableRoleArn"] = r.selection.role_arn
    elif change == "pending_prior":
        r.association["status"] = "pending"
    events = [] if change == "missing" else [{"CloudTrailEvent": json.dumps(event)}]
    if change == "duplicate":
        events.append({"CloudTrailEvent": json.dumps({**event, "eventID": "event-two"})})
    r.trail.lookup_events.return_value = {"Events": events, **({"NextToken": "more"} if change == "partial" else {})}
    with pytest.raises((ValueError, KeyError)):
        read_rejection(*r.args)
