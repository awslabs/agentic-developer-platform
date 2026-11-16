"""CloudTrail readers expose exact selected facts and never infer completeness."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.l5_wa_periodic_native import audit_snapshot, native_snapshot

IDENTITY = {"account_id": "123456789012", "region": "us-east-1", "role_arn": "arn:aws:iam::123456789012:role/selected"}
PROFILE = "arn:aws:wellarchitected:us-east-1:123456789012:agent-profile/selected"
START = datetime(2026, 10, 31, tzinfo=UTC)


@pytest.mark.parametrize("aggregation", ["omitted", None, []])
@pytest.mark.parametrize("scheduled", [False, True, None])
def test_basic_profile_snapshot_preserves_raw_hash_and_scheduled_observation(aggregation, scheduled):
    profile = {
        "arn": PROFILE,
        "executionRoleArn": "arn:aws:iam::123456789012:role/source-only",
        "pillars": ["SECURITY"],
        "eligibleForArchitectureGeneration": True,
        "fieldErrors": {},
        "deletionProtection": True,
    }
    if aggregation != "omitted":
        profile["aggregationConfiguration"] = aggregation
    if scheduled is not None:
        profile["eligibleForScheduledGeneration"] = scheduled
    client = SimpleNamespace(
        get_agent_profile=Mock(return_value=profile),
        list_agent_contexts=Mock(return_value={"items": []}),
        list_agent_recommendation_generations=Mock(return_value={"items": []}),
    )
    snapshot = native_snapshot(SimpleNamespace(client=lambda *args, **kwargs: client), IDENTITY, PROFILE)
    evidence = {
        "arn": PROFILE,
        "aggregation": profile.get("aggregationConfiguration"),
        "role": profile["executionRoleArn"],
        "pillars": ["SECURITY"],
        "contexts": [],
        "eligible": True,
        "scheduled": scheduled,
        "field_errors": {},
    }
    assert snapshot["profile_hash"] == sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
    assert snapshot["aggregation_configuration"] == []
    assert snapshot["native_scheduled_eligible"] is scheduled
    assert snapshot["architecture_eligible"] is True


@pytest.mark.parametrize(
    "aggregation", [{}, False, "", 0, [{}], [{"accountId": "123456789012", "regions": ["us-east-1"], "accessRoleArn": IDENTITY["role_arn"]}]]
)
def test_native_snapshot_rejects_malformed_or_populated_aggregation(aggregation):
    client = SimpleNamespace(
        get_agent_profile=Mock(return_value={"arn": PROFILE, "aggregationConfiguration": aggregation}),
        list_agent_contexts=Mock(return_value={"items": []}),
        list_agent_recommendation_generations=Mock(),
    )
    with pytest.raises(ValueError, match="source-only scope changed"):
        native_snapshot(SimpleNamespace(client=lambda *args, **kwargs: client), IDENTITY, PROFILE)
    client.list_agent_recommendation_generations.assert_not_called()


def event(**change):
    value = {
        "eventSource": "wellarchitected.amazonaws.com",
        "eventName": "StartAgentRecommendationGeneration",
        "recipientAccountId": IDENTITY["account_id"],
        "awsRegion": IDENTITY["region"],
        "userIdentity": {"sessionContext": {"sessionIssuer": {"arn": IDENTITY["role_arn"]}}, "accessKeyId": "never-return"},
        "requestParameters": {"profileArn": PROFILE, "name": "selected-name"},
        "responseElements": {"id": "native-id"},
        "eventTime": START.isoformat(),
        "eventID": "event-id",
        "requestID": "request-id",
        **change,
    }
    return {"CloudTrailEvent": json.dumps(value)}


def test_exact_native_audit_filters_before_projection_and_retains_delivery_uncertainty():
    client = SimpleNamespace(
        lookup_events=Mock(
            return_value={
                "Events": [
                    event(requestParameters={"profileArn": "foreign-profile", "name": "PRIVATE-FOREIGN"}),
                    event(recipientAccountId="000000000000"),
                    event(),
                ]
            }
        )
    )
    provider = SimpleNamespace(client=lambda *args, **kwargs: client)
    observed = audit_snapshot(provider, IDENTITY, PROFILE, START, START + timedelta(minutes=1))
    assert len(observed["events"]) == 1
    assert observed["events"][0]["request_id"] == "request-id"
    assert "PRIVATE-FOREIGN" not in json.dumps(observed) and "never-return" not in json.dumps(observed)
    assert observed["delivery_complete"] is False and observed["pagination_complete"] is True
    assert client.lookup_events.call_args.kwargs["LookupAttributes"] == [
        {"AttributeKey": "EventName", "AttributeValue": "StartAgentRecommendationGeneration"}
    ]


@pytest.mark.parametrize("change", ["repeat-token", "missing-id", "too-large", "out-of-window"])
def test_incomplete_native_audit_never_returns_partial_facts(change):
    selected = event()
    page = {"Events": [selected]}
    if change == "repeat-token":
        page["NextToken"] = "same"
    elif change == "missing-id":
        page["Events"] = [event(requestID=None)]
    elif change == "too-large":
        page["Events"] = [{"CloudTrailEvent": "x" * 65537}]
    else:
        page["Events"] = [event(eventTime=(START - timedelta(minutes=1)).isoformat())]
    client = SimpleNamespace(lookup_events=Mock(return_value=page))
    with pytest.raises(ValueError):
        audit_snapshot(SimpleNamespace(client=lambda *args, **kwargs: client), IDENTITY, PROFILE, START, START + timedelta(minutes=1))
