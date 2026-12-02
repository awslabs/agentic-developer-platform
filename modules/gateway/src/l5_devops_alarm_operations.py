"""Journaled, Product-owned alarm creation and bounded connection testing."""

import json
import logging
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

from botocore.exceptions import ClientError
from fastapi import HTTPException
from l5_services.api.configuration import view
from l5_services.devops.cloudwatch_alarms import alarm_revision, workload_metrics
from l5_services.models.setup import BindingOperation, SetupIntent
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from src.l5_backend_devops import DevopsService

logger = logging.getLogger(__name__)


class CreateAlarm(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    configuration_revision: int
    metric: str = Field(pattern=r"^(Errors|Throttles|CPUUtilization|MemoryUtilization)$")
    threshold: float = Field(ge=0, le=100000)
    period_seconds: int = Field(ge=60, le=3600, multiple_of=60)
    evaluation_periods: int = Field(ge=1, le=10)


class TestAlarm(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    configuration_revision: int
    alarm_arn: str = Field(min_length=1, max_length=2048)


async def operate(backend, product_id, project_id, binding_id, body, key, *, test=False):
    if not key or not 16 <= len(key) <= 128:
        raise HTTPException(422, detail={"code": "idempotency_key_required"})
    service = DevopsService(backend)
    configuration, version = await service.current(product_id, project_id)
    binding = await service.binding(configuration, version, binding_id)
    db = backend.db
    operation_kind = "test_alarm" if test else "create_alarm"
    request = {"action": operation_kind, "binding_id": binding_id, **body.model_dump()}
    digest = sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    intent = await db.scalar(
        select(SetupIntent).where(
            SetupIntent.tenant_id == configuration.tenant_id,
            SetupIntent.product_id == product_id,
            SetupIntent.project_id == project_id,
            SetupIntent.service_id == "devops",
            SetupIntent.actor_id == backend.actor.user_id,
            SetupIntent.idempotency_key == key,
        )
    )
    if intent is not None:
        if intent.intent_hash != digest or intent.binding_generation != binding.generation:
            raise HTTPException(409, detail={"code": "idempotency_conflict"})
        operation = await db.get(BindingOperation, (intent.tenant_id, intent.operation_id), populate_existing=True)
        if operation.state == "succeeded":
            return operation.readback_ref
        # SetAlarmState has no idempotency token. A lost response is reconciled
        # through the retained operation, never retried as another state change.
    else:
        if body.configuration_revision != version.revision:
            raise HTTPException(412, detail={"code": "stale_revision"})
        operation_id = str(uuid4())
        intent = SetupIntent(
            tenant_id=configuration.tenant_id,
            operation_id=operation_id,
            product_id=product_id,
            project_id=project_id,
            service_id="devops",
            actor_id=backend.actor.user_id,
            idempotency_key=key,
            configuration_id=configuration.configuration_id,
            scope=view(configuration, version)["scope"],
            request=request,
            binding_generation=binding.generation,
            authorization={"purpose": "devops_alarm_setup", "configuration_hash": version.hash},
            intent_hash=digest,
        )
        operation = BindingOperation(
            tenant_id=intent.tenant_id,
            operation_id=operation_id,
            binding_id=binding_id,
            action=operation_kind,
            state="pending",
            revision=1,
            gaps=[],
            attempts=0,
            reconcile_checks=0,
        )
        # No ORM relationship orders these mappers. Persist the parent first,
        # within the same transaction, before inserting its operation journal.
        db.add(intent)
        try:
            await db.flush()
            db.add(operation)
            await db.commit()
        except IntegrityError as error:
            await db.rollback()
            sqlstate = getattr(error.orig, "sqlstate", None) or getattr(error.orig, "pgcode", None)
            if sqlstate == "23505" or getattr(error.orig, "sqlite_errorcode", None) in {1555, 2067}:
                original = await db.scalar(
                    select(SetupIntent).where(
                        SetupIntent.tenant_id == intent.tenant_id,
                        SetupIntent.product_id == product_id,
                        SetupIntent.project_id == project_id,
                        SetupIntent.service_id == "devops",
                        SetupIntent.actor_id == backend.actor.user_id,
                        SetupIntent.idempotency_key == key,
                    )
                )
                if original is not None:
                    raise HTTPException(409, detail={"code": "alarm_operation_pending"}) from None
            logger.error(
                "DevOps alarm journal persistence failed",
                extra={
                    "event": "devops_alarm_persistence_failed",
                    "operation_id": operation_id,
                    "database_error_type": sqlstate or type(error.orig).__name__,
                },
            )
            raise HTTPException(500, detail={"code": "alarm_persistence_failed"}) from None
    if intent.authorization["configuration_hash"] != version.hash:
        raise HTTPException(409, detail={"code": "alarm_operation_configuration_changed"})
    manual = [t for t in version.settings["devops"]["trigger_policies"] if t.get("kind") == "manual" and t.get("capability") == "investigation"]
    if len(manual) != 1 or len(manual[0].get("resource_refs", [])) != 1:
        raise HTTPException(409, detail={"code": "investigation_setup_required"})
    workload = manual[0]["resource_refs"][0]["record_id"]
    namespace, dimensions = workload_metrics(workload)
    fingerprint = sha256(
        json.dumps([configuration.tenant_id, product_id, project_id, binding_id, workload], separators=(",", ":")).encode()
    ).hexdigest()
    if test:
        source = next((s for s in version.settings["devops"].get("incident_sources", []) if s.get("alarm_arn") == body.alarm_arn), None)
        if source is None:
            raise HTTPException(409, detail={"code": "alarm_source_not_enabled"})
        trigger = next(
            (
                t
                for t in version.settings["devops"]["trigger_policies"]
                if t.get("kind") == "native_event"
                and t.get("capability") == "investigation"
                and t.get("trigger_id") == source["trigger_id"]
                and t.get("enabled") is True
            ),
            None,
        )
        if trigger is None:
            raise HTTPException(409, detail={"code": "alarm_source_not_enabled"})
        from l5_services.devops.trigger_policy import require_new_work

        if not operation.attempts:
            require_new_work(version.settings, trigger, event={"severity": "high", "environment_ref": source["environment_ref"]})
            await backend._devops_work_context(configuration, version, trigger)
        arn, name, spec = body.alarm_arn, body.alarm_arn.split(":alarm:", 1)[1], None
    else:
        if body.metric not in ({"Errors", "Throttles"} if namespace == "AWS/Lambda" else {"CPUUtilization", "MemoryUtilization"}):
            raise HTTPException(422, detail={"code": "alarm_metric_outside_workload"})
        definition = {
            "Namespace": namespace,
            "MetricName": body.metric,
            "Dimensions": [{"Name": k, "Value": v} for k, v in sorted(dimensions.items())],
            "Statistic": "Sum" if namespace == "AWS/Lambda" else "Average",
            "Period": body.period_seconds,
            "EvaluationPeriods": body.evaluation_periods,
            "Threshold": body.threshold,
            "ComparisonOperator": "GreaterThanThreshold",
            "TreatMissingData": "notBreaching",
        }
        name = "adp-devops-" + sha256((fingerprint + json.dumps(definition, sort_keys=True)).encode()).hexdigest()[:40]
        arn = f"arn:aws:cloudwatch:{binding.provider_identity['region']}:{binding.provider_identity['account_id']}:alarm:{name}"
        spec = {
            "AlarmName": name,
            **definition,
            "ActionsEnabled": True,
            "AlarmActions": [],
            "OKActions": [],
            "InsufficientDataActions": [],
            "Tags": [{"Key": "adp:scope", "Value": fingerprint}, {"Key": "adp:service", "Value": "devops"}],
        }
    if not name.startswith("adp-devops-"):
        raise HTTPException(409, detail={"code": "alarm_test_requires_adp_owned_alarm"})
    expiry = datetime.now(UTC) + timedelta(minutes=5)
    provider = await service.selected_provider(
        binding,
        action_id=intent.operation_id,
        session_policy=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": [
                            "cloudwatch:DescribeAlarms",
                            "cloudwatch:ListTagsForResource",
                            "cloudwatch:DescribeAlarmHistory",
                            *(["cloudwatch:SetAlarmState"] if test else ["cloudwatch:PutMetricAlarm", "cloudwatch:TagResource"]),
                        ],
                        "Resource": arn,
                        "Condition": {
                            "DateLessThan": {"aws:CurrentTime": expiry.isoformat()},
                            "StringEquals": {"aws:RequestedRegion": binding.provider_identity["region"]},
                        },
                    }
                ],
            }
        ),
    )
    client = provider.client("cloudwatch")

    async def read():
        page = await run_in_threadpool(client.describe_alarms, AlarmNames=[name], AlarmTypes=["MetricAlarm"])
        rows = page.get("MetricAlarms", [])
        if len(rows) > 1:
            raise HTTPException(409, detail={"code": "alarm_identity_conflict"})
        if rows:
            tags = await run_in_threadpool(client.list_tags_for_resource, ResourceARN=arn)
            if {t["Key"]: t["Value"] for t in tags.get("Tags", [])}.get("adp:scope") != fingerprint:
                raise HTTPException(409, detail={"code": "alarm_ownership_conflict"})
        return rows[0] if rows else None

    try:
        observed = await read()
        reason = f"ADP controlled alarm-routing test {intent.operation_id}. No workload failure was injected."
        if test and operation.attempts:
            # A lost response must never cause a second state transition. AWS
            # state history is durable even if normal evaluation has reset it.
            page = await run_in_threadpool(
                client.describe_alarm_history,
                AlarmName=name,
                HistoryItemType="StateUpdate",
                MaxRecords=100,
                StartDate=datetime.fromisoformat(operation.creation_receipt["submitted_at"]),
            )
            confirmed = False
            for entry in page.get("AlarmHistoryItems", []):
                try:
                    state = json.loads(entry["HistoryData"])["newState"]
                    confirmed |= state.get("stateValue") == "ALARM" and state.get("stateReason") == reason
                except (KeyError, TypeError, ValueError):
                    continue
            if not confirmed:
                raise HTTPException(409, detail={"code": "alarm_test_outcome_unknown", "operation_id": intent.operation_id})
        elif test and (observed is None or alarm_revision(observed) != source["alarm_revision"] or observed.get("StateValue") == "ALARM"):
            raise HTTPException(409, detail={"code": "alarm_test_requires_current_non_alarm_state"})
        if not test and observed and alarm_revision(observed) != alarm_revision({"AlarmArn": arn, **spec}):
            raise HTTPException(409, detail={"code": "alarm_definition_changed"})
        if (test and not operation.attempts) or (not test and observed is None):
            if operation.attempts:
                raise HTTPException(409, detail={"code": "alarm_readback_pending", "operation_id": intent.operation_id})
            claimed = await db.execute(
                update(BindingOperation)
                .where(
                    BindingOperation.tenant_id == intent.tenant_id,
                    BindingOperation.operation_id == intent.operation_id,
                    BindingOperation.state == operation.state,
                    BindingOperation.attempts == 0,
                )
                .values(state="in_progress", attempts=1, creation_receipt={"submitted_at": datetime.now(UTC).isoformat()})
            )
            if claimed.rowcount != 1:
                await db.rollback()
                raise HTTPException(409, detail={"code": "alarm_operation_pending"})
            await db.commit()
            if test:
                await run_in_threadpool(client.set_alarm_state, AlarmName=name, StateValue="ALARM", StateReason=reason)
            else:
                await run_in_threadpool(client.put_metric_alarm, **spec)
            observed = await read()
        if observed is None:
            raise HTTPException(409, detail={"code": "alarm_readback_pending", "operation_id": intent.operation_id})
        result = {
            "operation_id": intent.operation_id,
            "state": "succeeded",
            "alarm_arn": arn,
            "alarm_revision": alarm_revision(observed),
            "alarm_state": observed.get("StateValue"),
            "test": test,
        }
        await db.execute(
            update(BindingOperation)
            .where(BindingOperation.tenant_id == intent.tenant_id, BindingOperation.operation_id == intent.operation_id)
            .values(state="succeeded", readback_ref=result)
        )
        await db.commit()
        await db.refresh(operation)
        return operation.readback_ref
    except ClientError as error:
        raise HTTPException(
            409,
            detail={
                "code": "alarm_operation_unavailable",
                "operation_id": intent.operation_id,
                "provider_code": error.response["Error"]["Code"],
                "message": error.response["Error"].get("Message"),
                "request_id": error.response.get("ResponseMetadata", {}).get("RequestId"),
            },
        ) from None
