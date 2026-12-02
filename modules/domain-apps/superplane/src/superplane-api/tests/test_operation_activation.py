"""A staged process cannot admit or dispatch even through direct service calls."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from app.adapters.harness_operation_facade import HarnessOperationFacade
from app.adapters.operation_dispatch import OperationDispatcher, ProducerTransport
from app.composition import Composition
from app.config import Settings, settings
from app.services.provisioning import ProvisioningUnavailable
from pydantic import ValidationError


def dedicated_workspace_lookup():
    """Deletion may classify management placement before the paid lifecycle gate.

    The stub offers one target read and no write/session methods. Any attempt to
    change status, persist an intent or dispatch before admission still fails.
    """
    calls = []

    async def execute(statement):
        assert not calls
        calls.append(statement)
        assert "workspaces.org_id" in str(statement.whereclause)
        assert "workspaces.id" in str(statement.whereclause)
        return SimpleNamespace(
            scalar_one_or_none=lambda: SimpleNamespace(
                shared_cluster_id=None, provisioning_operation_id=None
            )
        )

    return SimpleNamespace(execute=execute)


@pytest.mark.parametrize("value", ["yes", "1", "TRUE", 1, None, [], {}])
def test_dispatch_setting_is_exact_boolean(value):
    with pytest.raises(ValidationError):
        Settings(superplane_operation_dispatch_enabled=value)


@pytest.mark.parametrize(
    "value,expected", [(True, True), (False, False), ("true", True), ("false", False)]
)
def test_dispatch_setting_accepts_boolean_only(value, expected):
    assert (
        Settings(
            superplane_operation_dispatch_enabled=value
        ).superplane_operation_dispatch_enabled
        is expected
    )


@pytest.mark.asyncio
async def test_disabled_facade_does_not_enter_shared_admission(monkeypatch):
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", False)
    service = SimpleNamespace(open_operation=AsyncMock())
    facade = HarnessOperationFacade(service)
    with pytest.raises(
        ProvisioningUnavailable, match="disabled for adapter verification"
    ):
        await facade.open_operation(
            action="provision",
            workspace_id="workspace",
            org_id="org",
            permission="workspace:provision",
            parameters={},
        )
    service.open_operation.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "constructor_enabled,setting_enabled", [(False, True), (True, False)]
)
async def test_all_dispatch_effects_are_fenced_without_connecting(
    monkeypatch, constructor_enabled, setting_enabled
):
    monkeypatch.setattr(
        settings, "superplane_operation_dispatch_enabled", setting_enabled
    )
    connect = Mock(side_effect=AssertionError("disabled dispatcher touched the DB"))
    transport = SimpleNamespace(post=AsyncMock())
    dispatcher = OperationDispatcher(connect, transport, enabled=constructor_enabled)
    dispatcher.start()
    assert dispatcher._task is None
    assert await dispatcher.drain_once() == ()
    assert await dispatcher.recover_once() == ()
    assert await dispatcher.deliver(None) is False
    assert await dispatcher._dispatch(None, None) is False
    connect.assert_not_called()
    transport.post.assert_not_called()


@pytest.mark.asyncio
async def test_disabled_dispatcher_keeps_non_mutating_readiness(monkeypatch):
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", False)
    transport = SimpleNamespace(
        post=AsyncMock(
            return_value={
                "version": 1,
                "ready": True,
                "domain": "superplane",
                "org_id": "org",
                "domain_org_id": "org",
                "adp_org_id": "adp",
            }
        )
    )
    dispatcher = OperationDispatcher(
        Mock(),
        transport,
        enabled=False,
        policy_for=lambda _: SimpleNamespace(adp_org_id="adp"),
    )
    assert await dispatcher.ready("org") is True
    transport.post.assert_awaited_once_with(
        "/producer-readiness", {"domain": "superplane", "org_id": "org"}
    )


def test_composition_does_not_start_a_substituted_dispatcher(monkeypatch):
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", False)
    dispatcher = Mock()
    composition = Composition(
        dispatcher=dispatcher, _connections=SimpleNamespace(opened=True)
    )
    composition.start_dispatcher()
    dispatcher.start.assert_not_called()


@pytest.mark.asyncio
async def test_paused_composition_starts_and_closes_only_settlement_delivery(
    monkeypatch,
):
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", False)
    delivered = asyncio.Event()

    async def settle():
        delivered.set()
        return ()

    connect = Mock(side_effect=AssertionError("paid dispatcher touched the DB"))
    transport = SimpleNamespace(post=AsyncMock(), aclose=AsyncMock())
    sender = SimpleNamespace(drain_once=AsyncMock(side_effect=settle))
    dispatcher = OperationDispatcher(
        connect, transport, enabled=False, settlement_delivery=sender
    )
    composition = Composition(
        dispatcher=dispatcher,
        dispatch_enabled=False,
        _connections=SimpleNamespace(opened=True),
    )
    try:
        composition.start_dispatcher()
        task = dispatcher._settlement_task
        composition.start_dispatcher()
        assert dispatcher._settlement_task is task
        await asyncio.wait_for(delivered.wait(), timeout=1)
        assert dispatcher._task is None
        connect.assert_not_called()
        transport.post.assert_not_called()
    finally:
        await dispatcher.aclose()
    assert task.done()
    assert dispatcher._settlement_task is None
    transport.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_domain_admission_entrypoints_refuse_before_any_domain_write(monkeypatch):
    from app.routers.workspaces import create_workspace, delete_workspace
    from app.services import (
        controller_deployments,
        deployment_operations,
        lifecycle_proposals,
        retirement_access,
    )
    from fastapi import HTTPException

    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", False)
    # None for request/body/DB catches provisional quota and intent writes.
    # Deletion alone reads the target to distinguish namespace removal from a
    # paid cluster teardown; its dedicated stub cannot perform writes.
    calls = [
        deployment_operations.create(None, None, None, None, None),
        deployment_operations.delete(None, None, None, None, None, None),
        controller_deployments.admit_controller_deployment(
            None,
            None,
            org_id=None,
            workspace_id=None,
            preview=None,
            approval_id=None,
            revision=None,
        ),
        lifecycle_proposals.continue_lifecycle(
            None, None, None, None, None, None, None
        ),
        retirement_access.admit_access(None, None, None, None, None, None, None),
    ]
    for call in calls:
        with pytest.raises(ProvisioningUnavailable):
            await call
    for call in (
        create_workspace(None, None, None),
        delete_workspace(None, None, dedicated_workspace_lookup()),
    ):
        with pytest.raises(HTTPException) as error:
            await call
        assert error.value.status_code == 503


@pytest.mark.parametrize("value", ["workspace-lifecycle", "native", "", None, True])
def test_paid_worker_mode_is_closed(value):
    with pytest.raises(ValidationError):
        Settings(superplane_paid_worker_mode=value)


@pytest.mark.asyncio
async def test_native_mode_refuses_lifecycle_before_domain_writes(monkeypatch):
    from app.routers.workspaces import create_workspace, delete_workspace
    from app.services import lifecycle_proposals, provisioning, retirement_access
    from fastapi import HTTPException

    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", True)
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "native-controller")
    for call in (
        lifecycle_proposals.continue_lifecycle(
            None, None, None, None, None, None, None
        ),
        retirement_access.admit_access(None, None, None, None, None, None, None),
        provisioning._start(
            operation_id="op",
            action="provision",
            workspace_id="workspace",
            org_id="org",
            parameters={"runtime_config_sha256": "a" * 64},
        ),
    ):
        with pytest.raises(
            ProvisioningUnavailable, match="workspace lifecycle admission"
        ):
            await call
    for call in (
        create_workspace(None, None, None),
        delete_workspace(None, None, dedicated_workspace_lookup()),
    ):
        with pytest.raises(HTTPException) as error:
            await call
        assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_native_mode_refuses_lifecycle_in_shared_facade_before_reservation(
    monkeypatch,
):
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", True)
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "native-controller")
    service = SimpleNamespace(open_operation=AsyncMock())
    with pytest.raises(ProvisioningUnavailable, match="workspace lifecycle admission"):
        await HarnessOperationFacade(service).open_operation(
            action="provision",
            workspace_id="workspace",
            org_id="org",
            permission="workspace:provision",
            parameters={"runtime_config_sha256": "a" * 64},
        )
    service.open_operation.assert_not_called()


@pytest.mark.parametrize("action", ["provision", "cleanup"])
@pytest.mark.asyncio
async def test_native_mode_reaches_existing_admission_for_native_actions(
    monkeypatch, action
):
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", True)
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "native-controller")
    # Stop exactly at the real shared-admission boundary, without a substitute success.
    service = SimpleNamespace(
        open_operation=AsyncMock(side_effect=RuntimeError("reached shared admission"))
    )
    with pytest.raises(ProvisioningUnavailable, match="could not establish an outcome"):
        await HarnessOperationFacade(service).open_operation(
            action=action,
            workspace_id="workspace",
            org_id="org",
            permission="workspace:provision",
            parameters={"deployment_id": "native"},
        )
    service.open_operation.assert_awaited_once()


@pytest.mark.asyncio
async def test_native_lifecycle_rechecks_exact_installed_binding_before_shared_admission(
    monkeypatch, tmp_path
):
    import json
    from datetime import UTC, datetime, timedelta

    from app.operation_activation import expected_lifecycle_binding

    expected = {
        "producer_registry_id": "producer",
        "worker_registry_id": "worker",
        "worker_namespace": "domain-system",
        "worker_service_account": "paid-worker",
        "worker_role_arn": "arn:aws:iam::123456789012:role/paid-worker",
        "worker_image_digest": "sha256:" + "a" * 64,
        "operation_schema": "superplane",
        "queue_arn": "arn:aws:sqs:us-east-1:123456789012:paid-operations",
    }
    binding_file = tmp_path / "reviewed-binding.json"
    binding_file.write_text(json.dumps(expected))
    monkeypatch.setattr(
        settings, "superplane_paid_worker_binding_file", str(binding_file)
    )
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "native-lifecycle")
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", True)
    monkeypatch.setattr(
        settings, "superplane_operation_gateway_url", "https://gateway.example"
    )
    proof = {
        "version": 1,
        "installed": True,
        "checked_at": datetime.now(UTC).isoformat(),
        "domain": "superplane",
        "org_id": "org",
        "adp_org_id": "tenant",
        **expected,
    }
    transport = SimpleNamespace(post=AsyncMock(return_value=proof))
    dispatcher = OperationDispatcher(
        Mock(), transport, policy_for=lambda _: SimpleNamespace(adp_org_id="tenant")
    )
    service = SimpleNamespace(
        open_operation=AsyncMock(side_effect=RuntimeError("reached shared admission"))
    )
    facade = HarnessOperationFacade(
        service,
        lifecycle_verify=dispatcher.binding_ready,
        activation_verify=AsyncMock(return_value=True),
    )
    request = {
        "action": "provision",
        "workspace_id": "workspace",
        "org_id": "org",
        "permission": "workspace:provision",
        "parameters": {
            "runtime_config_sha256": "a" * 64,
            "lifecycle_phase": "prepare-infrastructure",
        },
    }

    assert expected_lifecycle_binding() == expected
    with pytest.raises(ProvisioningUnavailable, match="could not establish an outcome"):
        await facade.open_operation(**request)
    service.open_operation.assert_awaited_once()
    transport.post.assert_awaited_with(
        "/binding-proof", {"domain": "superplane", "org_id": "org"}
    )
    service.open_operation.reset_mock()

    for change in (
        {"worker_role_arn": "arn:aws:iam::123456789012:role/replaced"},
        {"operation_schema": "wrong_schema"},
        {"adp_org_id": "another-tenant"},
        {"checked_at": (datetime.now(UTC) - timedelta(minutes=2)).isoformat()},
        {"installed": False},
    ):
        transport.post.return_value = {**proof, **change}
        with pytest.raises(ProvisioningUnavailable, match="binding verification"):
            await facade.open_operation(**request)
        service.open_operation.assert_not_called()

    refused_binding = Mock(
        return_value=httpx.Response(
            503, json={"detail": "paid worker installation differs from binding"}
        )
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(refused_binding)
    ) as client:
        dispatcher.transport = ProducerTransport(
            "https://gateway.example", "us-east-1", session=Mock(), client=client
        )
        monkeypatch.setattr(dispatcher.transport, "_headers", lambda *_: {})
        with pytest.raises(ProvisioningUnavailable, match="binding verification"):
            await facade.open_operation(**request)
        service.open_operation.assert_not_called()
        refused_binding.assert_called_once()
        assert refused_binding.call_args.args[0].url.path.endswith("/binding-proof")
    dispatcher.transport = transport

    transport.post.side_effect = OSError("gateway unreachable")
    with pytest.raises(ProvisioningUnavailable, match="binding verification"):
        await facade.open_operation(**request)
    service.open_operation.assert_not_called()
    binding_file.unlink()
    with pytest.raises(ProvisioningUnavailable, match="binding verification"):
        await facade.open_operation(**request)
    service.open_operation.assert_not_called()


@pytest.mark.asyncio
async def test_public_lifecycle_admission_refuses_lost_binding_before_domain_writes(
    monkeypatch,
):
    from app.routers.workspaces import create_workspace, delete_workspace
    from app.services import lifecycle_proposals, provisioning, retirement_access
    from fastapi import HTTPException

    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", True)
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "native-lifecycle")
    monkeypatch.setattr(
        settings, "superplane_paid_worker_binding_file", "/private/binding"
    )
    monkeypatch.setattr(
        settings, "superplane_operation_gateway_url", "https://gateway.example"
    )
    monkeypatch.setattr(
        "app.operation_activation.expected_lifecycle_binding", lambda: {"key": "value"}
    )
    verifier = AsyncMock(return_value=False)
    facade = HarnessOperationFacade(
        SimpleNamespace(open_operation=AsyncMock()),
        lifecycle_verify=verifier,
        activation_verify=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(provisioning, "get_operation_facade", lambda: facade)
    for call in (
        lifecycle_proposals.continue_lifecycle(
            None, None, "org", None, None, None, None
        ),
        retirement_access.admit_access(None, None, "org", None, None, None, None),
    ):
        with pytest.raises(ProvisioningUnavailable, match="binding verification"):
            await call
    with pytest.raises(HTTPException) as error:
        await create_workspace(None, "org", None)
    assert error.value.status_code == 503
    with pytest.raises(HTTPException) as error:
        await delete_workspace(None, "org", dedicated_workspace_lookup())
    assert error.value.status_code == 503
    assert "teardown phase" in error.value.detail
    assert verifier.await_count == 3
    facade._service.open_operation.assert_not_called()


@pytest.mark.asyncio
async def test_public_lifecycle_admission_verifies_before_domain_read(monkeypatch):
    from app.services import lifecycle_proposals, provisioning

    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", True)
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "native-lifecycle")
    monkeypatch.setattr(
        settings, "superplane_paid_worker_binding_file", "/private/binding"
    )
    monkeypatch.setattr(
        settings, "superplane_operation_gateway_url", "https://gateway.example"
    )
    monkeypatch.setattr(
        "app.operation_activation.expected_lifecycle_binding", lambda: {"key": "value"}
    )
    verifier = AsyncMock(return_value=True)
    facade = HarnessOperationFacade(
        SimpleNamespace(open_operation=AsyncMock()),
        lifecycle_verify=verifier,
        activation_verify=AsyncMock(return_value=True),
    )
    monkeypatch.setattr(provisioning, "get_operation_facade", lambda: facade)

    async def workspace_scope(*_):
        verifier.assert_awaited_once_with("org", {"key": "value"})
        raise RuntimeError("domain read reached after live proof")

    monkeypatch.setattr(lifecycle_proposals, "workspace_scope", workspace_scope)
    with pytest.raises(RuntimeError, match="domain read reached after live proof"):
        await lifecycle_proposals.continue_lifecycle(
            None, None, "org", None, None, None, None
        )


@pytest.mark.asyncio
async def test_native_teardown_never_opens_an_unsupported_worker_task(monkeypatch):
    from app.services import provisioning

    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "native-lifecycle")
    service = SimpleNamespace(open_operation=AsyncMock())
    monkeypatch.setattr(
        provisioning, "get_operation_facade", lambda: HarnessOperationFacade(service)
    )
    with pytest.raises(ProvisioningUnavailable, match="approved teardown phase"):
        await provisioning.start_teardown(
            operation_id="request",
            workspace_id="workspace",
            org_id="org",
            workspace_name="name",
        )
    service.open_operation.assert_not_called()


@pytest.mark.asyncio
async def test_native_lifecycle_refuses_missing_composed_proof_without_admission(
    monkeypatch, tmp_path
):
    import json

    binding_file = tmp_path / "binding.json"
    binding_file.write_text(
        json.dumps(
            {
                "producer_registry_id": "producer",
                "worker_registry_id": "worker",
                "worker_namespace": "domain-system",
                "worker_service_account": "paid-worker",
                "worker_role_arn": "role",
                "worker_image_digest": "digest",
                "operation_schema": "schema",
                "queue_arn": "queue",
            }
        )
    )
    monkeypatch.setattr(
        settings, "superplane_paid_worker_binding_file", str(binding_file)
    )
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "native-lifecycle")
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", True)
    monkeypatch.setattr(
        settings, "superplane_operation_gateway_url", "https://gateway.example"
    )
    service = SimpleNamespace(open_operation=AsyncMock())
    with pytest.raises(ProvisioningUnavailable, match="binding verification"):
        await HarnessOperationFacade(
            service, activation_verify=AsyncMock(return_value=True)
        ).open_operation(
            action="provision",
            workspace_id="workspace",
            org_id="org",
            permission="workspace:provision",
            parameters={"lifecycle_phase": "prepare-retirement-access"},
        )
    service.open_operation.assert_not_called()


@pytest.mark.asyncio
async def test_installed_binding_cannot_admit_when_dependencies_are_lost(monkeypatch):
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", True)
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "native-lifecycle")
    monkeypatch.setattr(
        settings, "superplane_paid_worker_binding_file", "/private/binding"
    )
    monkeypatch.setattr(
        settings, "superplane_operation_gateway_url", "https://gateway.example"
    )
    monkeypatch.setattr(
        "app.operation_activation.expected_lifecycle_binding", lambda: {"key": "value"}
    )
    dependencies = AsyncMock(return_value=True)
    installed_proof = AsyncMock(return_value=True)
    facade = HarnessOperationFacade(
        SimpleNamespace(open_operation=AsyncMock()),
        activation_verify=dependencies,
        lifecycle_verify=installed_proof,
    )
    await facade._require_lifecycle_binding("org")
    installed_proof.assert_awaited_once_with("org", {"key": "value"})
    dependencies.return_value = False
    with pytest.raises(ProvisioningUnavailable, match="dependencies are unavailable"):
        await facade._require_lifecycle_binding("org")
    dependencies.side_effect = OSError("private endpoint unavailable")
    with pytest.raises(ProvisioningUnavailable, match="dependencies are unavailable"):
        await facade._require_lifecycle_binding("org")
    installed_proof.assert_awaited_once()
    facade._service.open_operation.assert_not_called()


@pytest.mark.asyncio
async def test_missing_dependency_verifier_cannot_admit_with_valid_worker_proof(
    monkeypatch,
):
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", True)
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "native-lifecycle")
    monkeypatch.setattr(
        settings, "superplane_paid_worker_binding_file", "/private/binding"
    )
    monkeypatch.setattr(
        settings, "superplane_operation_gateway_url", "https://gateway.example"
    )
    installed_proof = AsyncMock(return_value=True)
    facade = HarnessOperationFacade(
        SimpleNamespace(open_operation=AsyncMock()), lifecycle_verify=installed_proof
    )
    with pytest.raises(ProvisioningUnavailable, match="dependencies are unavailable"):
        await facade._require_lifecycle_binding("org")
    installed_proof.assert_not_awaited()
    facade._service.open_operation.assert_not_called()


@pytest.mark.asyncio
async def test_prepared_binding_is_not_executable_installed_proof(
    monkeypatch, tmp_path
):
    from app import installation
    from app.services import provisioning

    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", True)
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "native-lifecycle")
    monkeypatch.setattr(
        settings, "superplane_operation_gateway_url", "https://gateway.example"
    )
    binding = {
        "producer_registry_id": "producer",
        "worker_registry_id": "worker",
        "worker_namespace": "domain-system",
        "worker_service_account": "paid-worker",
        "worker_role_arn": "worker-role",
        "worker_image_digest": "sha256:" + "a" * 64,
        "operation_schema": "superplane",
        "queue_arn": "queue",
    }
    import json

    binding_file = tmp_path / "binding.json"
    binding_file.write_text(json.dumps(binding))
    monkeypatch.setattr(
        settings, "superplane_paid_worker_binding_file", str(binding_file)
    )
    dispatcher = OperationDispatcher(
        Mock(), SimpleNamespace(post=AsyncMock(side_effect=AssertionError("no proof")))
    )
    facade = HarnessOperationFacade(
        SimpleNamespace(open_operation=AsyncMock()),
        lifecycle_verify=dispatcher.binding_ready,
    )
    monkeypatch.setattr(provisioning, "get_operation_facade", lambda: facade)
    composition = SimpleNamespace(dispatcher=dispatcher)
    available = dict.fromkeys(
        ("operation_store", "authority", "lifecycle_registry"), True
    )
    assert await installation.prepared_lifecycle_binding(composition, available)
    dispatcher.transport.post.assert_not_awaited()
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "native-controller")
    assert not await installation.prepared_lifecycle_binding(composition, available)
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "native-lifecycle")
    available["authority"] = False
    assert not await installation.prepared_lifecycle_binding(composition, available)
    available["authority"] = True
    binding_file.unlink()
    assert not await installation.prepared_lifecycle_binding(composition, available)
    dispatcher.transport.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_mode_exposes_only_finite_routes_while_paid_admission_stays_paused(
    monkeypatch,
):
    from fastapi import HTTPException
    from app.management import enforce_management_surface
    from app.operation_activation import require_admission_enabled

    monkeypatch.setenv("SUPERPLANE_MANAGEMENT_ONLY", "true")
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", False)
    monkeypatch.setattr(settings, "superplane_direct_execution_enabled", True)
    require_admission_enabled(enabled=False, execution_mode="issue-agent")
    with pytest.raises(ProvisioningUnavailable):
        require_admission_enabled()
    with pytest.raises(ProvisioningUnavailable):
        require_admission_enabled(lifecycle=True, execution_mode="issue-agent")
    request = SimpleNamespace(
        method="POST",
        scope={
            "route": SimpleNamespace(
                path="/workspaces/{workspace_id}/deployments/{dep_id}/execution"
            )
        },
    )
    await enforce_management_surface(request)
    monkeypatch.setattr(settings, "superplane_direct_execution_enabled", False)
    with pytest.raises(HTTPException):
        await enforce_management_surface(request)
    with pytest.raises(ProvisioningUnavailable):
        require_admission_enabled(execution_mode="issue-agent")
