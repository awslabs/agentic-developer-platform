"""Connection ownership, conditional withdrawal and interruption recovery."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from tests.e2e.product_onboarding import product_v06_connection as subject

CONFIG = {"connection_id": "source-connection", "account_id": "123456789012", "region": "us-east-1",
          "label": "eval-product-v06-owned", "owner_id": "owner",
          "role_arn": "arn:aws:iam::123456789012:role/ADP-Agent-eval-product-v06-owned"}
META = {"id": CONFIG["connection_id"], "service": "aws", "credential_type": "aws_role",
        "label": CONFIG["label"], "scope": "user", "strict": False, "agent_consent": False,
        "created_at": "2026-11-01T00:00:00Z", "updated_at": None, "expires_at": None,
        "scopes": {"account_id": CONFIG["account_id"], "role_arn": CONFIG["role_arn"],
                   "status": "verified", "verified_at": "2026-11-01T00:01:00Z"}}


@pytest.fixture
def connection(monkeypatch):
    state = SimpleNamespace(document={"binding": {"actor_id": "owner"}, "cases": {}})
    state.save = lambda value: setattr(state, "document", deepcopy(value))
    provider = SimpleNamespace(source_status_connection=deepcopy(CONFIG), state=state,
        binding={"actor_id": "owner", "tenant_id": "tenant"}, run_id="product-123-1",
        base_url="https://product.invalid", owner={"access_token": "private-owner"})
    provider.request = SimpleNamespace()
    calls = []
    current = deepcopy(META)
    mode = {"verification": "verified", "lost_patch_response": False}

    def call(request, owner, method, url, *, body=None):
        assert owner is provider.owner
        calls.append((method, url, deepcopy(body)))
        if method == "get" and url.endswith("?scope=user"):
            return [deepcopy(current)]
        if method == "patch":
            assert state.document["source_connection"]["restore_required"] is True
            assert body == {"strict": current["strict"], "expected_revision": current["updated_at"] or current["created_at"]}
            current["scopes"].update(status="pending")
            current["scopes"].pop("verified_at", None)
            current["updated_at"] = "2026-11-01T00:02:00Z"
            if mode["lost_patch_response"]:
                raise TimeoutError("Response lost after metadata committed")
            return deepcopy(current)
        if method == "post" and url.endswith("/aws/verify"):
            assert body == {"credential_id": CONFIG["connection_id"], "fresh": True}
            if mode["verification"] == "verified":
                current["scopes"].update(status="verified", verified_at="2026-11-01T00:03:00Z")
            return {"status": mode["verification"]}
        if method == "get" and url.endswith("/setup"):
            return {**{key: CONFIG[key] for key in ("account_id", "role_arn", "region")},
                    "credential_id": CONFIG["connection_id"],
                    "launch_url": "https://console.aws.amazon.com/cloudformation/#/stacks/quickcreate?"
                                  "param_ExternalId=00000000-0000-0000-0000-000000000000&param_UserSessionTag=owner"}
        pytest.fail("Unexpected credential operation")

    monkeypatch.setattr(subject, "api_json", call)
    client = subject.SourceConnection(provider, aws=SimpleNamespace())
    return client, provider, calls, current, mode


def test_withdraw_and_restore_preserve_source_and_reverify_real_trust(connection):
    client, provider, calls, current, _ = connection
    before = subject.stable(current)
    client.prepare()
    client.restrict("unavailable")
    client.restrict("revoked")
    assert current["scopes"]["status"] == "pending"
    assert subject.stable(current) == before
    client.restore()
    assert subject.stable(current) == before
    journal = provider.state.document["source_connection"]
    assert journal["restore_required"] is False
    assert [item["phase"] for item in journal["observations"]] == ["unavailable", "revoked", "restored"]
    assert [method for method, _, _ in calls].count("patch") == 2
    assert [method for method, _, _ in calls].count("post") == 1
    assert "ExternalId" not in json.dumps(journal) and "private-owner" not in json.dumps(journal)


def test_lost_metadata_response_recovers_from_durable_intent(connection):
    client, provider, calls, current, mode = connection
    client.prepare()
    mode["lost_patch_response"] = True
    with pytest.raises(TimeoutError):
        client.restrict("unavailable")
    assert provider.state.document["source_connection"]["restore_required"]
    subject.SourceConnection(provider, aws=SimpleNamespace()).restore()
    assert current["scopes"]["status"] == "verified"
    assert [method for method, _, _ in calls].count("patch") == 1


def test_failed_real_verification_keeps_restoration_pending(connection):
    client, provider, _, _, mode = connection
    client.prepare()
    client.restrict("revoked")
    mode["verification"] = "failed"
    with pytest.raises(AssertionError, match="trust verification"):
        client.restore()
    assert provider.state.document["source_connection"]["restore_required"]


@pytest.mark.parametrize("field,value", [("scope", "team"), ("service", "github"),
    ("label", "production"), ("expires_at", "2027-01-01T00:00:00Z"), ("strict", None)])
def test_refuses_shared_or_replaced_connection_before_write(connection, field, value):
    client, provider, calls, current, _ = connection
    current[field] = value
    with pytest.raises(ValueError):
        client.prepare()
    assert "source_connection" not in provider.state.document
    assert all(method == "get" for method, _, _ in calls)


@pytest.mark.parametrize("field,value", [("owner_id", "someone-else"), ("label", "production"),
    ("connection_id", "../foreign"), ("account_id", "foreign"), ("role_arn", "arn:aws:iam::123456789012:role/Other")])
def test_private_configuration_does_not_authorize_another_source(connection, field, value):
    _, provider, calls, _, _ = connection
    provider.source_status_connection[field] = value
    with pytest.raises(ValueError):
        subject.SourceConnection(provider)
    assert calls == []


def test_external_metadata_change_prevents_repair_overwrite(connection):
    client, provider, calls, current, _ = connection
    client.prepare()
    client.restrict("unavailable")
    current["strict"] = True
    before = len(calls)
    with pytest.raises(ValueError, match="changed outside"):
        client.restore()
    assert all(method == "get" for method, _, _ in calls[before:])
    assert provider.state.document["source_connection"]["restore_required"]


def test_other_run_cannot_recover_a_source(connection):
    client, provider, _, _, _ = connection
    client.prepare()
    provider.state.document["source_connection"]["run_id"] = "product-456-1"
    with pytest.raises(ValueError, match="different"):
        client.restore()


def test_independent_sts_uses_generated_trust_without_retaining_credentials(connection, monkeypatch):
    client, provider, _, _, _ = connection
    assumes = []
    arn = "arn:aws:sts::123456789012:assumed-role/ADP-Agent-eval-product-v06-owned/product-123-1"

    def assume_role(**kwargs):
        assumes.append(kwargs)
        assert kwargs["ExternalId"] == "00000000-0000-0000-0000-000000000000"
        assert kwargs["Tags"] == [{"Key": "adp:user_id", "Value": "owner"}]
        return {"Credentials": {"AccessKeyId": "private-key", "SecretAccessKey": "private-secret",
            "SessionToken": "private-session", "Expiration": datetime.now(timezone.utc) + timedelta(hours=1)}}

    client.aws = SimpleNamespace(client=lambda _: SimpleNamespace(assume_role=assume_role))
    monkeypatch.setattr("boto3.Session", lambda **_: SimpleNamespace(client=lambda _: SimpleNamespace(
        get_caller_identity=lambda: {"Account": CONFIG["account_id"], "Arn": arn})))
    assert client.identity() == client.identity() == {"Account": CONFIG["account_id"], "Arn": arn}
    assert len(assumes) == 1
    assert "private-session" not in json.dumps(provider.state.document)
    client.assumed = SimpleNamespace(client=lambda _: SimpleNamespace(get_caller_identity=lambda: {"Account": "other", "Arn": arn}))
    with pytest.raises(ValueError, match="independent STS"):
        client.identity()


def test_pending_source_restoration_blocks_fixture_lease_release():
    from tests.e2e.new_ui.product_fixture_state import BrowserRunState

    state = object.__new__(BrowserRunState)
    state.document = {"source_connection": {"restore_required": True}}
    with pytest.raises(ValueError, match="source connection"):
        state.release()


@pytest.mark.parametrize("mismatch", ["role", "connection"])
def test_discovery_does_not_bind_another_connection_in_the_same_account(tmp_path, mismatch):
    from tests.e2e.product_onboarding import test_product_v06_live as fixtures
    from tests.e2e.product_onboarding.product_v06_live import SourcePrerequisite, build_source_ports

    gateway = fixtures.FakeGateway()
    fixture = deepcopy(fixtures.FIXTURE)
    fixture["environment_connection_ref"] = {"kind": "credential", "id": "other" if mismatch == "connection" else "cred-1"}
    environment = dict(fixtures.CONTRACT_ENVIRON)
    if mismatch == "role":
        environment["PRODUCT_V06_ENVIRONMENT_ROLE_REF"] = "arn:aws:iam::000000000000:role/Other"
    ports = build_source_ports(SimpleNamespace(base_url="https://product.example.test", request=gateway),
                               fixture, tmp_path, environ=environment)
    with pytest.raises(SourcePrerequisite):
        ports["discover"]()
    assert gateway.bindings == {}
    assert all(call["method"] == "GET" for call in gateway.calls)
