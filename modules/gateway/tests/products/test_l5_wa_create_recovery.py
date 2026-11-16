"""Only selected-connection positive rejection evidence can reopen original Create."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException
from l5_services.adapters.well_architected.binding import ProfileIdentitySelection
from l5_services.adapters.well_architected.create_recovery import create_request, rejection_binding
from l5_services.models.configuration import ConfigurationVersion
from l5_services.models.setup import SetupIntent

from src.l5_integration import GatewayConfigurationBackend
from src.l5_service_identity import worker_id
from src.l5_wa_create_recovery import historical_rejection, read_rejection
from src.shared.models.vault import UserCredential

SELECTION = ProfileIdentitySelection(
    "tenant-example",
    "product-example",
    "project-example",
    "123456789012",
    "us-east-1",
    "arn:aws:iam::123456789012:role/path/selected",
    "arn:aws:iam::123456789012:role/source-only",
    ("SECURITY",),
)
INTENT = SimpleNamespace(
    tenant_id=SELECTION.tenant_id,
    product_id=SELECTION.product_id,
    project_id=SELECTION.project_id,
    service_id="well_architected",
    configuration_id="configuration-example",
    operation_id="original-create-id",
    binding_generation=1,
    intent_hash="a" * 64,
    request={"action": "create", "configuration_revision": 1},
)
EXPECTED = rejection_binding(INTENT, SELECTION)
START = datetime(2026, 11, 16, tzinfo=UTC)


def native_error(operation, code="AccessDeniedException"):
    return ClientError(
        {
            "Error": {"Code": code, "Message": "PRIVATE-ERROR-CONTENT"},
            "ResponseMetadata": {"RequestId": "actual-aws-request-id", "HTTPStatusCode": 403},
        },
        operation,
    )


def event(**change):
    value = {
        "eventSource": "wellarchitected.amazonaws.com",
        "eventName": "CreateAgentProfile",
        "recipientAccountId": SELECTION.account_id,
        "awsRegion": SELECTION.region,
        "userIdentity": {
            "arn": f"arn:aws:sts::{SELECTION.account_id}:assumed-role/selected/adp-{worker_id('well_architected')}-{INTENT.operation_id[:8]}",
            "sessionContext": {"sessionIssuer": {"arn": SELECTION.broker_role_arn}},
            "accessKeyId": "PRIVATE-ACCESS-KEY",
        },
        "resources": [{"ARN": EXPECTED["profile_arn"], "type": "AWS::WellArchitected::AgentProfile"}],
        "requestParameters": None,
        "responseElements": None,
        "errorCode": "AccessDenied",
        "eventTime": (START + timedelta(seconds=60)).isoformat(),
        "eventID": "event-id",
        "requestID": "request-id",
        "errorMessage": "PRIVATE-ERROR-CONTENT",
        **change,
    }
    return {"CloudTrailEvent": json.dumps(value)}


def provider_for(*events, pages=None, existing=False):
    native = SimpleNamespace(get_agent_profile=Mock())
    if existing:
        native.get_agent_profile.return_value = {"arn": EXPECTED["profile_arn"]}
    else:
        native.get_agent_profile.side_effect = native_error("GetAgentProfile", "ResourceNotFoundException")
    audit = SimpleNamespace(lookup_events=Mock(return_value={"Events": list(events)}))
    if pages is not None:
        audit.lookup_events.side_effect = pages
    provider = SimpleNamespace(client=Mock(side_effect=lambda service, **kwargs: native if service == "wellarchitected" else audit))
    return provider, native, audit


def collect(provider):
    return read_rejection(provider, INTENT, SELECTION, START, START + timedelta(minutes=5))


@pytest.mark.parametrize("parameters", [None, create_request(SELECTION, INTENT.operation_id)])
def test_exact_positive_audit_denial_is_bound_to_original_request_without_fabricated_sdk_metadata(parameters):
    provider, native, audit = provider_for(event(requestParameters=parameters))
    receipt = collect(provider)
    assert receipt["binding"] == EXPECTED
    assert receipt["proof"]["source"] == "independent_cloudtrail_read"
    assert receipt["proof"]["provider_request_id"] == "request-id"
    assert receipt["proof"]["event_id"] == "event-id"
    assert "sdk_retry_attempts" not in receipt["proof"]
    assert "PRIVATE" not in json.dumps(receipt)
    native.get_agent_profile.assert_called_once_with(profileArn=EXPECTED["profile_arn"])
    assert audit.lookup_events.call_args.kwargs == {
        "LookupAttributes": [{"AttributeKey": "EventName", "AttributeValue": "CreateAgentProfile"}],
        "StartTime": START,
        "EndTime": START + timedelta(minutes=5),
        "MaxResults": 50,
    }
    for call in provider.client.call_args_list:
        config = call.kwargs["config"]
        assert call.kwargs["region_name"] == SELECTION.region
        assert config.connect_timeout == 2 and config.read_timeout == 3 and config.retries["total_max_attempts"] == 1


@pytest.mark.parametrize(
    "change",
    [
        {"resources": []},
        {"resources": [{"ARN": "foreign-profile"}]},
        {"errorCode": None},
        {"responseElements": {"arn": EXPECTED["profile_arn"]}},
        {"eventName": "DeleteAgentProfile"},
        {"eventSource": "other.amazonaws.com"},
        {"recipientAccountId": "000000000000"},
        {"awsRegion": "us-west-2"},
        {"requestID": None},
        {"eventID": None},
        {"eventTime": (START - timedelta(seconds=1)).isoformat()},
        {"requestParameters": {"name": "another-name"}},
        {"userIdentity": {"arn": "another-actor", "sessionContext": {"sessionIssuer": {"arn": SELECTION.broker_role_arn}}}},
    ],
)
def test_same_profile_or_session_conflict_never_authorizes_retry(change):
    provider, _, _ = provider_for(event(), event(**{"eventID": "conflicting-id", **change}))
    with pytest.raises(ValueError):
        collect(provider)


def test_unrelated_conclusively_different_profile_is_filtered_before_projection():
    provider, _, _ = provider_for(
        event(resources=[], requestParameters={"name": "unrelated-profile"}, eventID="unrelated"),
        event(resources=[{"ARN": "foreign-profile"}], userIdentity={"arn": "foreign-actor"}, eventID="foreign"),
        event(),
    )
    assert collect(provider)["proof"]["event_id"] == "event-id"


@pytest.mark.parametrize(
    "pages",
    [
        [{"Events": [event()], "NextToken": "same"}, {"Events": [], "NextToken": "same"}],
        [{"Events": [event()], "NextToken": "one"}, {"Events": [], "NextToken": "two"}],
        [{"Events": []}],
        [{"Events": [event(), event(eventID="another-id", requestID="another-request")]}],
    ],
)
def test_missing_multiple_or_incomplete_audit_is_not_positive_proof(pages):
    provider, _, audit = provider_for(pages=pages)
    with pytest.raises(ValueError):
        collect(provider)
    assert audit.lookup_events.call_count <= 2


def test_pagination_accepts_one_deduplicated_complete_denial():
    provider, _, audit = provider_for(
        pages=[
            {"Events": [event()], "NextToken": "next"},
            {"Events": [event()]},
        ]
    )
    assert collect(provider)["proof"]["event_id"] == "event-id"
    assert audit.lookup_events.call_count == 2


def test_existing_native_profile_uses_normal_readback_without_audit():
    provider, _, audit = provider_for(existing=True)
    assert collect(provider) is None
    audit.lookup_events.assert_not_called()
    assert [call.args[0] for call in provider.client.call_args_list] == ["wellarchitected"]


@pytest.fixture
def historical(monkeypatch):
    operation = SimpleNamespace(state="running", attempts=1, reconcile_checks=0, readback_ref=None)
    work = SimpleNamespace(generation=1, fence=1, lease_until=START + timedelta(minutes=5), completed_at=None, blocked_at=None)
    settings = {
        "connection_ref": {"record_id": "selected-credential"},
        "region": SELECTION.region,
        "well_architected": {"execution_role_ref": {"record_id": SELECTION.execution_role_arn}, "pillars": ["SECURITY"]},
    }
    version = SimpleNamespace(settings=settings)
    credential = SimpleNamespace(id="selected-credential")
    verified = {
        "account_id": SELECTION.account_id,
        "region": SELECTION.region,
        "role_arn": SELECTION.broker_role_arn,
        "connection_ref": {"record_id": credential.id},
        "authorization": {"delegation_id": "original-grant"},
    }
    provider, native, audit = provider_for(event())

    async def get(model, key, **kwargs):
        if model is SetupIntent:
            return INTENT
        if model is ConfigurationVersion:
            return version
        if model is UserCredential:
            assert key == credential.id
            return credential
        return SimpleNamespace(id="original-grant")

    db = SimpleNamespace(
        get=AsyncMock(side_effect=get),
        scalars=AsyncMock(return_value=SimpleNamespace(all=lambda: [work])),
        commit=AsyncMock(),
        add=Mock(),
        execute=AsyncMock(),
    )
    store = SimpleNamespace(
        operation=AsyncMock(return_value=operation),
        _pinned_intent=AsyncMock(return_value=INTENT),
        request_reconcile=AsyncMock(return_value=operation),
        tenant_id=SELECTION.tenant_id,
    )
    backend = SimpleNamespace(
        db=db,
        actor=SimpleNamespace(user_id="owner-example"),
        store=store,
        binding_authority=AsyncMock(return_value=(store, verified)),
        dispatch_binding=AsyncMock(),
    )
    selected_provider = AsyncMock(return_value=(provider, EXPECTED["provider_identity"]))
    monkeypatch.setattr("src.l5_wa_create_recovery.WellArchitectedService.selected_provider", selected_provider)
    monkeypatch.setattr("src.l5_integration.require_execution_scope", AsyncMock())
    monkeypatch.setattr("src.l5_integration.is_devops_setup_scope", lambda grant: False)
    return SimpleNamespace(
        backend=backend,
        store=store,
        operation=operation,
        work=work,
        verified=verified,
        provider=provider,
        native=native,
        audit=audit,
        selected_provider=selected_provider,
        credential=credential,
        settings=settings,
    )


async def route(h):
    return await GatewayConfigurationBackend.reconcile_binding(
        h.backend,
        SELECTION.product_id,
        SELECTION.project_id,
        "well_architected",
        INTENT.operation_id,
        "Corrected permission",
        "same-operation-reconcile",
    )


@pytest.mark.asyncio
async def test_authenticated_route_collects_using_selected_connection_before_internal_reconcile(historical):
    h = historical
    await route(h)
    args = h.selected_provider.call_args
    assert args.args == (h.credential, h.settings)
    assert args.kwargs["audit_run_id"] == INTENT.operation_id
    policy = args.kwargs["session_policy"]
    statements = policy["Statement"]
    assert [item["Action"] for item in statements] == ["cloudtrail:LookupEvents", "wellarchitected:GetAgentProfile"]
    assert statements[1]["Resource"] == EXPECTED["profile_arn"]
    assert statements[0]["Condition"]["StringEquals"]["aws:RequestedRegion"] == SELECTION.region
    for statement in statements:
        expiry = datetime.fromisoformat(statement["Condition"]["DateLessThan"]["aws:CurrentTime"])
        assert datetime.now(UTC) < expiry < datetime.now(UTC) + timedelta(seconds=21)
    verified = h.store.request_reconcile.call_args.args[-1]
    assert verified["profile_create_rejection"]["binding"] == EXPECTED
    assert "profile_create_rejection" not in h.verified
    h.backend.dispatch_binding.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["LookupEvents", "GetAgentProfile"])
async def test_actual_audit_or_native_read_denial_reports_safe_identity_without_state_or_work_mutation(historical, operation):
    h = historical
    if operation == "LookupEvents":
        h.audit.lookup_events.side_effect = native_error(operation)
    else:
        h.native.get_agent_profile.side_effect = native_error(operation)
    before = deepcopy(vars(h.operation)), deepcopy(vars(h.work))
    with pytest.raises(HTTPException) as unavailable:
        await route(h)
    detail = unavailable.value.detail
    assert unavailable.value.status_code == 409
    action = "cloudtrail:LookupEvents" if operation == "LookupEvents" else "wellarchitected:GetAgentProfile"
    assert detail["required_access"] == {**EXPECTED["provider_identity"], "action": action}
    assert detail["provider_error"] == {"code": "AccessDeniedException", "request_id": "actual-aws-request-id"}
    assert "PRIVATE" not in json.dumps(detail)
    assert (vars(h.operation), vars(h.work)) == before
    h.store.request_reconcile.assert_not_awaited()
    h.backend.dispatch_binding.assert_not_awaited()
    h.backend.db.commit.assert_not_awaited()
    h.backend.db.add.assert_not_called()
    h.backend.db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_audit_never_changes_work_or_suggests_permissions(historical):
    h = historical
    h.audit.lookup_events.return_value = {"Events": []}
    with pytest.raises(HTTPException) as unavailable:
        await route(h)
    assert unavailable.value.detail["code"] == "profile_create_rejection_unverified"
    assert "required_access" not in unavailable.value.detail
    h.store.request_reconcile.assert_not_awaited()
    h.backend.dispatch_binding.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["fence", "generation", "completed", "blocked", "live-lease"])
async def test_historical_recovery_requires_the_untouched_original_expired_claim(historical, change):
    h = historical
    if change in {"fence", "generation"}:
        setattr(h.work, change, 2)
    elif change == "live-lease":
        h.work.lease_until = datetime.now(UTC) + timedelta(minutes=1)
    else:
        setattr(h.work, f"{change}_at", START)
    with pytest.raises(HTTPException):
        await historical_rejection(h.backend, h.store, INTENT, h.verified)
    h.selected_provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_native_profile_keeps_original_reconciliation_path(historical):
    h = historical
    h.native.get_agent_profile.side_effect = None
    h.native.get_agent_profile.return_value = {"arn": EXPECTED["profile_arn"]}
    await route(h)
    assert "profile_create_rejection" not in h.store.request_reconcile.call_args.args[-1]
    h.audit.lookup_events.assert_not_called()


@pytest.mark.asyncio
async def test_blocked_created_profile_reconciliation_needs_no_audit_collector(historical):
    h = historical
    h.operation.state = "blocked"
    h.operation.native_resource_ref = {"record_id": EXPECTED["profile_arn"]}
    await route(h)
    assert "profile_create_rejection" not in h.store.request_reconcile.call_args.args[-1]
    h.audit.lookup_events.assert_not_called()
    h.selected_provider.assert_not_awaited()
