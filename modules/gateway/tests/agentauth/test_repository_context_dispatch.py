"""Actual protected writer freezes advisory context before hashing/publication."""

import importlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from botocore.credentials import Credentials

from src.agentauth.bootstrap import envelope_digest
from tests.agentauth.test_human_dispatch import _path, envelope, event, webhook
from tests.agentauth.test_human_dispatch import store as store_fixture

store = store_fixture


@pytest.fixture
def context_client(monkeypatch):
    monkeypatch.syspath_prepend(str(_path.parent.parent))
    return importlib.import_module("common.repository_context")


def operator():
    return {
        **envelope(),
        "persona": "superplane-operator",
        "source_ref": {"repo": "org/repo", "issue": 42, "provider_repository_id": 34, "installation_id": 17},
    }


def context(client, status="resolved", name="Workspace"):
    result = client.unavailable(client.source_for(operator()))
    result["status"] = status
    if status == "resolved":
        result.update(
            product={"id": "p", "name": "Product"},
            project={"id": "j", "name": "Project"},
            superplane={"status": "resolved", "selected_workspace_id": "w", "workspaces": [{"id": "w", "name": name}]},
        )
    return result


@pytest.mark.parametrize("status", ["resolved", "unavailable", "unbound"])
def test_snapshot_replays_without_lookup_and_bootstraps(store, context_client, monkeypatch, status):
    value = context(context_client, status)
    lookup = Mock(return_value=value)
    monkeypatch.setattr(context_client, "lookup_context", lookup)
    now = datetime.now(UTC)
    final = webhook.provision_human_dispatch(envelope=operator(), event=event(), client=store.client, now=now)
    record = store._read("TENANT#tenant", f"EXEC#{final['message_id']}")
    assert json.loads(record["repository_context"]["S"]) == value
    assert record["envelope_digest"]["S"] == envelope_digest(final)
    lookup.side_effect = AssertionError("redelivery must reuse original context")
    assert webhook.provision_human_dispatch(envelope=operator(), event=event(), client=store.client, now=now) == final
    assert lookup.call_count == 1
    from src.agentauth.workload import VerifiedPod

    bound = store.bind(
        invocation_id=final["message_id"], digest=envelope_digest(final), pod=VerifiedPod("pod", "worker", "agents", "sa", "10.0.0.1"), now=now
    )
    assert bound.invocation_id == final["message_id"]


def test_ordinary_persona_never_calls_optional_lookup(store, context_client, monkeypatch):
    lookup = Mock(side_effect=AssertionError("ordinary dispatch must stay unchanged"))
    monkeypatch.setattr(context_client, "lookup_context", lookup)
    final = webhook.provision_human_dispatch(envelope=envelope(), event=event(), client=store.client)
    assert "repository_context" not in final
    lookup.assert_not_called()


def test_legacy_dispatch_keeps_absence_and_refuses_unrelated_mutation(store, context_client, monkeypatch):
    monkeypatch.setattr(context_client, "lookup_context", lambda *args: context(context_client))
    now = datetime.now(UTC)
    final = webhook.provision_human_dispatch(envelope=operator(), event=event(), client=store.client, now=now)
    final.pop("repository_context")
    # Represents a protected dispatch admitted by the previous release.
    for pk, sk in [("TENANT#tenant", f"EXEC#{final['message_id']}"), (f"INVOCATION#{final['message_id']}", "DISPATCH")]:
        store.client.update_item(
            TableName=store.table,
            Key={"pk": {"S": pk}, "sk": {"S": sk}},
            UpdateExpression="SET envelope_digest = :d REMOVE repository_context",
            ExpressionAttributeValues={":d": {"S": envelope_digest(final)}},
        )
    monkeypatch.setattr(context_client, "lookup_context", Mock(side_effect=AssertionError("must not lookup legacy")))
    assert webhook.provision_human_dispatch(envelope=operator(), event=event(), client=store.client, now=now) == final
    with pytest.raises(webhook.AuthorityProvisionError):
        webhook.provision_human_dispatch(envelope={**operator(), "payload": {"different": True}}, event=event(), client=store.client, now=now)


@pytest.mark.parametrize("winner_status", ["resolved", "unavailable"])
@pytest.mark.parametrize("changed_payload", [False, True])
def test_concurrent_first_deliveries_adopt_only_winning_context(store, context_client, monkeypatch, winner_status, changed_payload):
    winner = context(context_client, winner_status, "First name")
    loser = context(context_client, "unavailable" if winner_status == "resolved" else "resolved", "Changed name")
    lookup = Mock(side_effect=[loser, winner])
    monkeypatch.setattr(context_client, "lookup_context", lookup)
    original = store.client.transact_write_items
    now = datetime.now(UTC)
    winning = []

    def compete(**kwargs):
        monkeypatch.setattr(store.client, "transact_write_items", original)
        winning.append(webhook.provision_human_dispatch(envelope=operator(), event=event(), client=store.client, now=now))
        return original(**kwargs)

    monkeypatch.setattr(store.client, "transact_write_items", compete)
    incoming = operator()
    if changed_payload:
        incoming["payload"] = {"different": True}
        with pytest.raises(webhook.AuthorityProvisionError):
            webhook.provision_human_dispatch(envelope=incoming, event=event(), client=store.client, now=now)
    else:
        result = webhook.provision_human_dispatch(envelope=incoming, event=event(), client=store.client, now=now)
        assert result == winning[0]
        assert result["repository_context"] == winner
    assert lookup.call_count == 2


def test_large_context_sealed_after_queue_truncation(store, context_client, monkeypatch):
    value = context(context_client)
    value["superplane"] = {"status": "selection_required", "workspaces": [{"id": f"w{i}", "name": "x" * 150} for i in range(60)]}
    monkeypatch.setattr(context_client, "lookup_context", lambda *args: value)
    incoming = {**operator(), "payload": {"raw": "x" * 255000}}
    final = webhook.provision_human_dispatch(envelope=incoming, event=event(), client=store.client)
    assert final["payload"]["_truncated"] is True
    publisher = importlib.import_module("common.sqs_publisher")
    assert publisher.prepare_envelope(final) == final
    record = store._read("TENANT#tenant", f"EXEC#{final['message_id']}")
    assert record["envelope_digest"]["S"] == envelope_digest(final)


@pytest.mark.parametrize("outcome", ["ok", "oversize", "private", "changed_source", "timeout"])
def test_optional_transport_signs_exact_identity_and_bounds_response(context_client, monkeypatch, outcome):
    monkeypatch.setenv("ADP_AGENT_CONTROL_ENDPOINT", "https://api123.execute-api.us-east-1.amazonaws.com/dev/internal/v1/agent")
    creds = Credentials("example", "example", "temporary")
    monkeypatch.setattr(context_client.botocore.session, "get_session", lambda: SimpleNamespace(get_credentials=lambda: creds))
    value = context(context_client)
    if outcome == "private":
        value["credentials"] = "private"
    if outcome == "changed_source":
        value["source"]["repository_id"] = 99

    def open_request(request, timeout):
        import base64
        import hashlib

        assert 0 < timeout <= 8
        document = json.loads(request.data)
        assert document == {"tenant_id": "tenant", "human_id": "human", "installation_id": 17, "source": context_client.source_for(operator())}
        proof = json.loads(base64.b64decode(request.headers["X-adp-producer-proof"]))
        assert proof["x-adp-work-invocation"] == hashlib.sha256(request.data).hexdigest()
        assert "x-adp-work-invocation" in proof["authorization"]
        if outcome == "timeout":
            raise TimeoutError("private network detail")
        response = Mock(status=200)
        response.read.return_value = b"x" * 16385 if outcome == "oversize" else json.dumps(value).encode()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        return response

    monkeypatch.setattr(context_client.urllib.request, "build_opener", lambda *args: SimpleNamespace(open=open_request))
    actual = context_client.lookup_context(operator(), event())
    assert actual == (value if outcome == "ok" else context_client.unavailable(context_client.source_for(operator())))


@pytest.mark.parametrize("large_wins", [True, False])
def test_racing_context_sizes_recompute_queue_truncation_from_original_payload(store, context_client, monkeypatch, large_wins):
    small = context(context_client, "unavailable")
    large = context(context_client)
    large["superplane"] = {"status": "selection_required", "workspaces": [{"id": f"w{i}", "name": "x" * 150} for i in range(60)]}
    winner, loser = (large, small) if large_wins else (small, large)
    monkeypatch.setattr(context_client, "lookup_context", Mock(side_effect=[loser, winner]))
    original = store.client.transact_write_items
    incoming = {**operator(), "payload": {"raw": "x" * 255000}}
    now = datetime.now(UTC)
    winners = []

    def compete(**kwargs):
        monkeypatch.setattr(store.client, "transact_write_items", original)
        winners.append(webhook.provision_human_dispatch(envelope=incoming, event=event(), client=store.client, now=now))
        return original(**kwargs)

    monkeypatch.setattr(store.client, "transact_write_items", compete)
    actual = webhook.provision_human_dispatch(envelope=incoming, event=event(), client=store.client, now=now)
    assert actual == winners[0]
    assert bool(actual["payload"].get("_truncated")) is large_wins


@pytest.mark.parametrize("change", ["id", "control_name", "duplicate", "missing_selection"])
def test_client_rejects_context_the_worker_cannot_consume(context_client, change):
    value = context(context_client)
    if change == "id":
        value["product"]["id"] = "bad id"
    elif change == "control_name":
        value["project"]["name"] = "bad\nname"
    elif change == "duplicate":
        value["superplane"]["workspaces"] *= 2
    else:
        value["superplane"].pop("selected_workspace_id")
    with pytest.raises(ValueError):
        context_client.validate_context(value, context_client.source_for(operator()))
