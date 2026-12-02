"""IAM alarm routing isolates Products and retains stable delivery identity."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from l5_services.models.base import Base
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.event import EventReceipt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.internal import l5_alarm_admissions as alarms


@pytest.fixture
async def selected(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'alarms.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        arn = "arn:aws:cloudwatch:us-east-1:123456789012:alarm:checkout-errors"
        now = datetime.now(UTC)
        event = {
            "source": "aws.cloudwatch",
            "detail-type": "CloudWatch Alarm State Change",
            "account": "123456789012",
            "region": "us-east-1",
            "resources": [arn],
            "detail": {
                "alarmName": "checkout-errors",
                "state": {"value": "ALARM", "timestamp": now.isoformat(), "reason": "Errors exceeded threshold"},
                "previousState": {"value": "OK"},
            },
        }
        for tenant in ("denied", "allowed"):
            ref = {
                "tenant_id": tenant,
                "project_id": "project",
                "record_type": "resource",
                "record_id": "workload",
                "source_connection_id": "connection",
                "record_revision": "1",
            }
            source = {
                "kind": "cloudwatch_alarm",
                "source_id": tenant,
                "trigger_id": "alarm",
                "source_ref": ref,
                "environment_ref": ref,
                "alarm_arn": arn,
                "enabled_at": (now - timedelta(minutes=1)).isoformat(),
            }
            trigger = {
                "trigger_id": "alarm",
                "kind": "native_event",
                "capability": "investigation",
                "enabled": True,
                "binding_id": "binding",
                "resource_refs": [ref],
                "telemetry_refs": [],
                "severities": ["high"],
                "environment_refs": [ref],
            }
            db.add(
                Configuration(
                    tenant_id=tenant,
                    configuration_id="config",
                    product_id="product",
                    project_id="project",
                    service_id="devops",
                    owner_id="owner",
                    relationship_revision="1",
                    current_revision=1,
                    handoff_state="linked",
                )
            )
            db.add(
                ConfigurationVersion(
                    tenant_id=tenant,
                    configuration_id="config",
                    revision=1,
                    hash="a" * 64,
                    gaps=[],
                    inherited_fields=[],
                    state="ready",
                    settings={"enabled": True, "devops": {"trigger_policies": [trigger], "incident_sources": [source]}},
                )
            )
        await db.commit()
        selected = SimpleNamespace(sessions=None, incident_authority=None, publish=None)
        monkeypatch.setattr(alarms, "incident_work_backend", lambda: lambda db, receipt: selected)
        dispatched = []

        async def admit(db, sessions, receipt, *args, **kwargs):
            if receipt.tenant_id == "denied":
                raise HTTPException(403, detail={"code": "delegation_denied"})
            if receipt.state != "admitted":
                receipt.state, receipt.run_id = "admitted", "one-run"
                dispatched.append(receipt.event_id)
            return SimpleNamespace(run_id=receipt.run_id)

        monkeypatch.setattr(alarms, "admit_source_receipt", admit)
        actor = SimpleNamespace(
            account_type="service",
            auth_source="iam",
            scope="internal",
            agent_registry_id="l5-devops-alarms",
            credential_scopes=["l5:incident-admission"],
        )
        request = SimpleNamespace(state=SimpleNamespace(token_context=actor))
        yield SimpleNamespace(db=db, event=event, request=request, actor=actor, dispatched=dispatched)
    await engine.dispose()


async def test_failed_product_does_not_expire_other_product_or_duplicate_accepted_run(selected):
    f = selected
    result = await alarms.admit_alarm(f.request, f.db, f.event)
    assert {item["state"] for item in result["deliveries"]} == {"blocked", "admitted"}
    assert await alarms.admit_alarm(f.request, f.db, {**f.event, "id": "redelivery-id"}) == result
    assert len(f.dispatched) == 1
    receipts = (await f.db.scalars(select(EventReceipt))).all()
    assert len(receipts) == 2
    assert next(r for r in receipts if r.tenant_id == "denied").reason == "delegation_denied"


async def test_wrong_principal_and_foreign_alarm_never_admit(selected):
    f = selected
    f.actor.agent_registry_id = "l5-devops-worker"
    with pytest.raises(HTTPException) as error:
        await alarms.admit_alarm(f.request, f.db, f.event)
    assert error.value.status_code == 403
    f.actor.agent_registry_id = "l5-devops-alarms"
    assert await alarms.admit_alarm(f.request, f.db, {**f.event, "resources": ["another-alarm"]}) == {"deliveries": []}
    assert not f.dispatched
