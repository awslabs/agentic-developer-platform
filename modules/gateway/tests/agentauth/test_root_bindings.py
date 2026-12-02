"""Registry refresh must revoke removed registrations and fail closed."""

import json
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from src.agentauth import root_bindings as registry


@pytest.fixture
def parameter(monkeypatch):
    monkeypatch.setattr(registry, "_parameter_cache", None)
    monkeypatch.setenv("ADP_MODEL_ROOT_BINDINGS_PARAMETER", "/registry/one")
    monkeypatch.setenv("ADP_MODEL_ROOT_BINDINGS", "invalid-inline-fallback")
    clock = Mock(return_value=100)
    monkeypatch.setattr(registry.time, "monotonic", clock)
    client = Mock()
    client.get_parameter.return_value = {"Parameter": {"Value": "[]"}}
    monkeypatch.setattr("boto3.client", Mock(return_value=client))
    return client, clock


def test_parameter_cache_expires_and_observes_revocation(parameter):
    client, clock = parameter
    registration = {"source": "chat", "producer_role": "arn:aws:iam::123456789012:role/producer", "tenant_id": "tenant", "personas": ["developer"]}
    client.get_parameter.return_value = {"Parameter": {"Value": json.dumps([registration])}}
    assert len(registry.root_bindings()) == 1
    client.get_parameter.return_value = {"Parameter": {"Value": "[]"}}
    clock.return_value = 129
    assert len(registry.root_bindings()) == 1
    client.get_parameter.assert_called_once_with(Name="/registry/one")
    clock.return_value = 130
    assert registry.root_bindings() == []
    assert client.get_parameter.call_count == 2


def test_expired_cache_never_substitutes_stale_or_inline_authority(parameter):
    client, clock = parameter
    assert registry.root_bindings() == []
    clock.return_value = 131
    client.get_parameter.side_effect = RuntimeError("private provider response")
    with pytest.raises(HTTPException) as caught:
        registry.root_bindings()
    assert caught.value.status_code == 503
    assert caught.value.detail == "model root registration unavailable"


def test_changing_parameter_invalidates_cache(parameter, monkeypatch):
    client, _ = parameter
    registry.root_bindings()
    monkeypatch.setenv("ADP_MODEL_ROOT_BINDINGS_PARAMETER", "/registry/two")
    registry.root_bindings()
    assert client.get_parameter.call_count == 2
    client.get_parameter.assert_called_with(Name="/registry/two")


@pytest.mark.parametrize("value", ["{}", "not-json", "x" * 65537, None])
def test_invalid_parameter_fails_closed(parameter, value):
    client, _ = parameter
    client.get_parameter.return_value = {"Parameter": {"Value": value}}
    with pytest.raises(HTTPException) as caught:
        registry.root_bindings()
    assert caught.value.status_code == 503


def test_explicit_and_legacy_inline_registries_do_not_need_ssm(parameter, monkeypatch):
    client, _ = parameter
    assert registry.root_bindings("[]") == []
    monkeypatch.delenv("ADP_MODEL_ROOT_BINDINGS_PARAMETER")
    monkeypatch.setenv("ADP_MODEL_ROOT_BINDINGS", "[]")
    assert registry.root_bindings() == []
    client.get_parameter.assert_not_called()
