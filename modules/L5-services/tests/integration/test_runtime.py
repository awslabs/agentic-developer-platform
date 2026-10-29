"""Installed workers cannot silently fall back to developer or foreign targets."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from l5_services import runtime
from l5_services.workers.execution import AuthorityRevoked, load_service


@pytest.mark.parametrize("gateway", [
    "http://testapi.execute-api.us-east-1.amazonaws.com/dev",
    "https://other.example.invalid/dev",
    "https://testapi.execute-api.us-east-1.amazonaws.com/dev/internal",
    "https://testapi.execute-api.us-east-1.amazonaws.com:443/dev",
])
def test_gateway_transport_requires_selected_stage(monkeypatch, gateway):
    monkeypatch.setenv("L5_GATEWAY_URL", gateway)
    with pytest.raises(ValueError, match="API Gateway stage"):
        runtime._gateway_url()


def test_installed_factory_does_not_use_developer_credentials(monkeypatch):
    monkeypatch.setenv("L5_WORKER_FACTORY", "l5_services.runtime:factory")
    monkeypatch.setenv("L5_GATEWAY_URL", "https://testapi.execute-api.us-east-1.amazonaws.com/dev")
    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)
    with pytest.raises(RuntimeError, match="installed Lambda workload"):
        load_service()


async def test_security_factory_rejects_other_capabilities_without_broker_calls(monkeypatch):
    gateway = AsyncMock()
    monkeypatch.setattr(runtime, "_gateway_transport", lambda: gateway)
    monkeypatch.setattr(runtime, "_sessions", lambda: object())
    monkeypatch.setattr(runtime, "_archive_store", lambda: object())
    monkeypatch.setattr(runtime, "_queue_publisher", lambda: AsyncMock())
    worker = runtime.factory()
    with pytest.raises(AuthorityRevoked, match="does not own"):
        await worker.authorize(SimpleNamespace(service_id="devops", input={"capability": "investigation"}),
                               SimpleNamespace(), "submit")
    gateway.post.assert_not_called()


async def test_installed_setup_rechecks_current_work_before_native_effect(monkeypatch):
    connection = {"tenant_id": "tenant-one", "project_id": "project-one",
                  "source_connection_id": "selected-one", "record_type": "connection",
                  "record_id": "selected-one", "record_revision": "v1"}
    authorization = {"delegation_id": "parent-one", "delegation_revision": 1,
                     "actor_id": "owner-one", "authorized_at": "2026-10-28T00:00:00Z"}
    intent = SimpleNamespace(service_id="security", tenant_id="tenant-one", operation_id="operation-one",
                             configuration_id="configuration-one", project_id="project-one",
                             request={"action": "create", "configuration_revision": 1},
                             scope={"product_id": "product-one"}, authorization=authorization)
    claim = SimpleNamespace(operation_id="operation-one", work_id="work-one", owner="worker-one", fence=2)
    identity = {"account_id": "123456789012", "role_arn": "arn:aws:iam::123456789012:role/Selected",
                "region": "us-east-1", "verified_at": "2026-10-28T00:00:00Z"}
    verified = {"configuration_id": intent.configuration_id, "configuration_revision": 1,
                "scope": intent.scope, "connection_ref": connection, "authorization": authorization,
                "account_id": identity["account_id"], "role_arn": identity["role_arn"], "region": identity["region"]}
    issued = {"operation_id": intent.operation_id, "attempt_id": claim.work_id, "delegation_revision": 1,
              "setup_verified": verified, "provider_identity": identity,
              "expires_at": (datetime.now(UTC) + timedelta(minutes=1)).isoformat()}
    gateway = SimpleNamespace(post=AsyncMock())
    response = SimpleNamespace(status_code=200, json=lambda: issued, raise_for_status=lambda: None)
    gateway.post.return_value = response

    class Sessions:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, model, key):
            return SimpleNamespace(settings={"connection_ref": connection})

    class Provider:
        effects = 0

        def client(self, service, region_name):
            assert service == "securityagent" and region_name == "us-east-1"
            return self

        def list_agent_spaces(self):
            self.effects += 1
            return {"agentSpaceSummaries": []}

    native = Provider()
    monkeypatch.setattr(runtime, "_gateway_transport", lambda: gateway)
    monkeypatch.setattr(runtime, "_sessions", lambda: lambda: Sessions())
    monkeypatch.setattr(runtime, "_archive_store", lambda: object())
    monkeypatch.setattr(runtime, "_queue_publisher", lambda: AsyncMock())
    monkeypatch.setattr(runtime, "_provider_session", lambda *_: native)
    worker = runtime.factory()
    _, adapter = await worker.binding_authorize(intent, claim)
    assert await adapter._read(adapter.client.list_agent_spaces) == {"agentSpaceSummaries": []}
    assert native.effects == 1 and gateway.post.await_count == 2
    assert gateway.post.await_args.kwargs["json"]["lease_fence"] == claim.fence
    gateway.post.return_value = SimpleNamespace(status_code=409)
    with pytest.raises(AuthorityRevoked, match="current setup work unavailable"):
        await adapter._read(adapter.client.list_agent_spaces)
    assert native.effects == 1


def test_lambda_rejects_factory_for_another_service(monkeypatch):
    monkeypatch.setenv("L5_WORKER_FACTORY", "l5_services.runtime:factory")
    monkeypatch.setenv("L5_SERVICE_ID", "devops")
    monkeypatch.setattr(runtime, "factory", lambda: SimpleNamespace(service_id="security"))
    with pytest.raises(ValueError, match="does not own"):
        load_service()


def test_installed_probe_does_not_dispatch_or_scan_work():
    from l5_services.workers.execution import lambda_handler as execute
    from l5_services.workers.recovery import lambda_handler as recover

    service = SimpleNamespace(service_id="security", execute=AsyncMock())
    assert execute({"l5_runtime_probe": 1}, None, service=service) == {"service_id": "security"}
    assert recover({"l5_runtime_probe": 1}, None, service=service) == {"service_id": "security"}
    service.execute.assert_not_awaited()
