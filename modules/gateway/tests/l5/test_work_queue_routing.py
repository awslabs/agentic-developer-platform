"""Security and DevOps publishers never fall back to another service's queue."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src import l5_integration


@pytest.fixture(params=[(), ("security",), ("devops",), ("security", "devops")])
def queues(request, monkeypatch):
    configured = {}
    for service_id, variable in (("security", "L5_WORK_QUEUE_URL"), ("devops", "L5_DEVOPS_WORK_QUEUE_URL")):
        if service_id in request.param:
            configured[service_id] = f"https://sqs.example.test/{service_id}-work"
            monkeypatch.setenv(variable, configured[service_id])
        else:
            monkeypatch.delenv(variable, raising=False)
    return configured


@pytest.mark.parametrize("service_id", ["security", "devops", "unknown"])
async def test_service_uses_only_its_configured_queue(service_id, queues, monkeypatch):
    client = MagicMock()
    client_factory = MagicMock(return_value=client)
    monkeypatch.setattr(l5_integration.boto3, "client", client_factory)
    actor = SimpleNamespace(org_id="tenant-a", user_id="owner-a")
    selected = l5_integration.backend(
        service_id=service_id,
        db=SimpleNamespace(bind=None),
        actor=actor,
        x_l5_delegation_id="delegation-a",
    )
    assert selected.actor is actor
    assert selected.delegation_id == "delegation-a"
    if service_id not in queues:
        assert selected.publish is None
        client_factory.assert_not_called()
        return

    envelope = {"schema_version": "1.0", "work_id": "work-a", "generation": 3}
    await selected.publish(envelope, 37)
    client_factory.assert_called_once_with("sqs")
    client.send_message.assert_called_once_with(QueueUrl=queues[service_id], MessageBody=json.dumps(envelope, separators=(",", ":")), DelaySeconds=37)


def test_incident_backend_keeps_devops_queue_and_receipt_scope(queues):
    selected = l5_integration.incident_work_backend()(SimpleNamespace(bind=None), SimpleNamespace(tenant_id="tenant-b"))
    assert selected.actor.org_id == "tenant-b"
    assert selected.actor.user_id is None
    assert selected.publish is (l5_integration.publish_l5_work if "devops" in queues else None)
