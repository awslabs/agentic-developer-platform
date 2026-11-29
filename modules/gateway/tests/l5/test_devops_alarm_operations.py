from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException
from l5_services.models.base import Base
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.setup import BindingOperation, SetupIntent
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src import l5_devops_alarm_operations as operations
from tests.migrations.conftest_postgres import pg_server as pg_server
from tests.migrations.conftest_postgres import pg_url as pg_url
from tests.migrations.conftest_postgres import to_async_url


@pytest.fixture(params=["sqlite", "postgresql"])
async def selected_alarm(monkeypatch, request):
    url = "sqlite+aiosqlite:///:memory:" if request.param == "sqlite" else to_async_url(request.getfixturevalue("pg_url"))
    engine = create_async_engine(url)
    if request.param == "sqlite":

        @event.listens_for(engine.sync_engine, "connect")
        def enforce_foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        config = Configuration(
            tenant_id="tenant",
            configuration_id="config",
            product_id="product",
            project_id="project",
            service_id="devops",
            relationship_revision="1",
            owner_id="owner",
            current_revision=1,
            handoff_state="linked",
        )
        manual = {
            "binding_id": "binding",
            "kind": "manual",
            "capability": "investigation",
            "enabled": True,
            "resource_refs": [{"record_id": "arn:aws:lambda:us-east-1:123456789012:function:checkout"}],
            "telemetry_refs": [],
        }
        version = ConfigurationVersion(
            tenant_id="tenant",
            configuration_id="config",
            revision=1,
            state="ready",
            hash="a" * 64,
            inherited_fields=[],
            gaps=[],
            settings={"visibility": "product_team", "enabled": True, "devops": {"trigger_policies": [manual]}},
        )
        db.add(config)
        await db.flush()
        db.add(version)
        await db.commit()
        binding = SimpleNamespace(binding_id="binding", generation=1, provider_identity={"region": "us-east-1", "account_id": "123456789012"})
        native = Mock()
        rows = {}

        def describe(**body):
            return {"MetricAlarms": [deepcopy(rows[name]) for name in body["AlarmNames"] if name in rows]}

        def put(**body):
            rows[body["AlarmName"]] = {**body, "AlarmArn": "arn:aws:cloudwatch:us-east-1:123456789012:alarm:" + body["AlarmName"], "StateValue": "OK"}

        native.describe_alarms.side_effect = describe
        native.put_metric_alarm.side_effect = put
        native.list_tags_for_resource.side_effect = lambda **body: {"Tags": rows[body["ResourceARN"].split(":alarm:")[1]]["Tags"]}
        native.describe_alarm_history.return_value = {"AlarmHistoryItems": []}
        provider = Mock()
        provider.client.return_value = native
        service = SimpleNamespace(
            current=AsyncMock(return_value=(config, version)),
            binding=AsyncMock(return_value=binding),
            selected_provider=AsyncMock(return_value=provider),
        )
        monkeypatch.setattr(operations, "DevopsService", lambda backend: service)
        backend = SimpleNamespace(db=db, actor=SimpleNamespace(user_id="owner"), _devops_work_context=AsyncMock())
        yield SimpleNamespace(backend=backend, native=native, rows=rows, service=service, version=version, manual=manual)
    await engine.dispose()


def creation():
    return operations.CreateAlarm(configuration_revision=1, metric="Errors", threshold=0.0, period_seconds=60, evaluation_periods=1)


async def call(fixture, key="alarm-create-key-0001", body=None, **kwargs):
    return await operations.operate(fixture.backend, "product", "project", "binding", body or creation(), key, **kwargs)


async def test_create_replay_and_lost_response_readback_do_not_replace_alarm(selected_alarm):
    f = selected_alarm
    put = f.native.put_metric_alarm.side_effect

    def lost(**body):
        put(**body)
        raise ClientError({"Error": {"Code": "InternalServiceError", "Message": "Lost response"}}, "PutMetricAlarm")

    f.native.put_metric_alarm.side_effect = lost
    with pytest.raises(HTTPException):
        await call(f)
    result = await call(f)
    assert result["state"] == "succeeded" and len(f.rows) == 1
    assert await call(f) == result
    assert f.native.put_metric_alarm.call_count == 1
    f.native.set_alarm_state.assert_not_called()


async def test_existing_unowned_alarm_cannot_be_updated(selected_alarm):
    f = selected_alarm
    await call(f)
    row = next(iter(f.rows.values()))
    row["Tags"] = []
    with pytest.raises(HTTPException) as error:
        await call(f, key="alarm-create-key-0002")
    assert error.value.detail["code"] == "alarm_ownership_conflict"
    assert f.native.put_metric_alarm.call_count == 1


async def test_test_alarm_has_one_native_state_change_and_keeps_permission_gate(selected_alarm):
    f = selected_alarm
    created = await call(f)
    environment = {"record_id": "environment"}
    f.version.settings = {
        **f.version.settings,
        "devops": {
            "trigger_policies": [
                f.manual,
                {**f.manual, "kind": "native_event", "trigger_id": "alarm", "severities": ["high"], "environment_refs": [environment]},
            ],
            "incident_sources": [
                {
                    "trigger_id": "alarm",
                    "alarm_arn": created["alarm_arn"],
                    "alarm_revision": created["alarm_revision"],
                    "environment_ref": environment,
                }
            ],
        },
    }
    await f.backend.db.commit()
    f.native.set_alarm_state.side_effect = ClientError({"Error": {"Code": "InternalServiceError"}}, "SetAlarmState")
    body = operations.TestAlarm(configuration_revision=1, alarm_arn=created["alarm_arn"])
    with pytest.raises(HTTPException):
        await call(f, key="alarm-test-key-000001", body=body, test=True)
    with pytest.raises(HTTPException) as error:
        await call(f, key="alarm-test-key-000001", body=body, test=True)
    assert error.value.detail["code"] == "alarm_test_outcome_unknown"
    assert f.native.set_alarm_state.call_count == 1
    f.backend._devops_work_context.assert_awaited_once()
    import json

    operation_id = error.value.detail["operation_id"]
    f.native.describe_alarm_history.return_value = {
        "AlarmHistoryItems": [
            {
                "HistoryData": json.dumps(
                    {
                        "newState": {
                            "stateValue": "ALARM",
                            "stateReason": f"ADP controlled alarm-routing test {operation_id}. No workload failure was injected.",
                        }
                    }
                )
            }
        ]
    }
    reconciled = await call(f, key="alarm-test-key-000001", body=body, test=True)
    assert reconciled["state"] == "succeeded" and reconciled["operation_id"] == operation_id
    assert f.native.set_alarm_state.call_count == 1


async def test_stale_configuration_and_foreign_metrics_never_create_alarm(selected_alarm):
    f = selected_alarm
    with pytest.raises(HTTPException):
        await call(f, body=creation().model_copy(update={"configuration_revision": 2}))
    with pytest.raises(HTTPException):
        await call(f, body=creation().model_copy(update={"metric": "CPUUtilization"}))
    f.native.put_metric_alarm.assert_not_called()


async def test_mixed_capabilities_use_only_investigation_workload_for_alarm_creation_discovery_and_activation(selected_alarm, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from src import l5_devops_alarms as alarms

    f = selected_alarm
    release = {"kind": "manual", "capability": "release_readiness", "binding_id": "other", "source_refs": [{"record_id": "repository"}]}
    f.version.settings = {**f.version.settings, "devops": {"trigger_policies": [release, f.manual]}}
    await f.backend.db.commit()
    created = await call(f)
    assert created["state"] == "succeeded"
    f.native.put_metric_alarm.assert_called_once()
    assert f.native.put_metric_alarm.call_args.kwargs["Dimensions"] == [{"Name": "FunctionName", "Value": "checkout"}]

    monkeypatch.setattr(alarms, "DevopsService", lambda backend: f.service)
    read = AsyncMock(return_value=[{"alarm_arn": created["alarm_arn"], "alarm_revision": created["alarm_revision"]}])
    monkeypatch.setattr(alarms, "read_alarms", read)
    monkeypatch.setattr(alarms, "receiver_health", AsyncMock(return_value={"state": "ready"}))
    app = FastAPI()
    app.include_router(alarms.create_router(lambda: f.backend))
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as client:
        response = await client.get("/v1/products/product/projects/project/services/devops/bindings/binding/alarms")
    assert response.status_code == 200, response.text
    assert read.call_args.args[2] == f.manual["resource_refs"][0]["record_id"]

    source = {"source_id": "owned", "alarm_arn": created["alarm_arn"], "alarm_revision": created["alarm_revision"]}
    settings = {**f.version.settings, "devops": {**f.version.settings["devops"], "incident_sources": [source]}}
    await alarms.verify_alarm_activation(f.backend, await f.service.binding(), settings, SimpleNamespace(settings=settings))
    assert read.call_args.args[2] == f.manual["resource_refs"][0]["record_id"]

    settings["devops"]["trigger_policies"].append(deepcopy(f.manual))
    read.reset_mock()
    with pytest.raises(HTTPException) as error:
        await alarms.verify_alarm_activation(f.backend, await f.service.binding(), settings, SimpleNamespace(settings=settings))
    assert error.value.detail["code"] == "alarm_workload_ambiguous"
    read.assert_not_awaited()


@pytest.mark.parametrize("state", ["missing", "disabled", "manual", "paused"])
async def test_alarm_test_requires_enabled_unpaused_native_trigger(selected_alarm, state):
    f = selected_alarm
    created = await call(f)
    environment = {"record_id": "environment"}
    trigger = {
        **f.manual,
        "kind": "native_event",
        "trigger_id": "alarm",
        "severities": ["high"],
        "environment_refs": [environment],
    }
    if state == "disabled":
        trigger["enabled"] = False
    elif state == "manual":
        trigger["kind"] = "manual"
        f.manual = trigger
    elif state == "paused":
        trigger["paused"] = True
    f.version.settings = {
        **f.version.settings,
        "devops": {
            "trigger_policies": [f.manual] + ([trigger] if state not in {"missing", "manual"} else []),
            "incident_sources": [
                {
                    "trigger_id": "alarm",
                    "alarm_arn": created["alarm_arn"],
                    "alarm_revision": created["alarm_revision"],
                    "environment_ref": environment,
                }
            ],
        },
    }
    await f.backend.db.commit()
    f.service.selected_provider.reset_mock()
    body = operations.TestAlarm(configuration_revision=1, alarm_arn=created["alarm_arn"])
    with pytest.raises(HTTPException) as error:
        await call(f, key="alarm-test-key-000001", body=body, test=True)
    assert error.value.detail["code"] == ("trigger_paused" if state == "paused" else "alarm_source_not_enabled")
    f.backend._devops_work_context.assert_not_awaited()
    f.service.selected_provider.assert_not_awaited()
    f.native.set_alarm_state.assert_not_called()


async def test_child_integrity_failure_rolls_back_parent_without_claiming_pending(selected_alarm, monkeypatch):
    f = selected_alarm
    add = f.backend.db.add

    def invalid_child(value):
        if isinstance(value, BindingOperation):
            value.action = None
        add(value)

    monkeypatch.setattr(f.backend.db, "add", invalid_child)
    with pytest.raises(HTTPException) as error:
        await call(f)
    assert error.value.status_code == 500 and error.value.detail["code"] == "alarm_persistence_failed"
    assert await f.backend.db.scalar(select(func.count()).select_from(SetupIntent)) == 0
    assert await f.backend.db.scalar(select(func.count()).select_from(BindingOperation)) == 0
    f.service.selected_provider.assert_not_awaited()
    f.native.put_metric_alarm.assert_not_called()
