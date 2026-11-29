"""Product-owned CloudWatch selection and installation readback."""

import json
import os
from datetime import UTC, datetime, timedelta

from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, Header, HTTPException
from l5_services.devops.cloudwatch_alarms import alarm_identity, alarm_revision, relevant_alarm
from starlette.concurrency import run_in_threadpool

from src.l5_backend_devops import DevopsService
from src.l5_devops_alarm_operations import CreateAlarm, TestAlarm, operate


async def read_alarms(service, binding, resource_arn, *, names=None):
    identity = binding.provider_identity
    resources = (
        [f"arn:aws:cloudwatch:{identity['region']}:{identity['account_id']}:alarm:{name}" for name in names]
        if names
        else [f"arn:aws:cloudwatch:{identity['region']}:{identity['account_id']}:alarm:*"]
    )
    provider = await service.selected_provider(
        binding,
        session_policy=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": "cloudwatch:DescribeAlarms",
                        "Resource": resources,
                        "Condition": {
                            "StringEquals": {"aws:RequestedRegion": identity["region"]},
                            "DateLessThan": {"aws:CurrentTime": (datetime.now(UTC) + timedelta(minutes=5)).isoformat()},
                        },
                    }
                ],
            }
        ),
    )

    def read():
        client = provider.client("cloudwatch", config=Config(connect_timeout=3, read_timeout=8, retries={"max_attempts": 0}))
        rows, tokens, token = [], set(), None
        for _ in range(5):
            page = client.describe_alarms(
                AlarmTypes=["MetricAlarm"], MaxRecords=100, **({"AlarmNames": names} if names else {}), **({"NextToken": token} if token else {})
            )
            rows.extend(a for a in page.get("MetricAlarms", []) if relevant_alarm(a, resource_arn))
            token = page.get("NextToken")
            if not token:
                return [
                    {
                        "alarm_arn": a["AlarmArn"],
                        "name": a["AlarmName"],
                        "state": a.get("StateValue"),
                        "alarm_revision": alarm_revision(a),
                        "metric": a.get("MetricName", "Metric expression"),
                        "definition": {
                            key: a[key]
                            for key in (
                                "Namespace",
                                "MetricName",
                                "Dimensions",
                                "Metrics",
                                "Threshold",
                                "ThresholdMetricId",
                                "ComparisonOperator",
                                "Statistic",
                                "ExtendedStatistic",
                                "Period",
                                "EvaluationPeriods",
                                "DatapointsToAlarm",
                                "TreatMissingData",
                                "ActionsEnabled",
                                "AlarmActions",
                                "OKActions",
                                "InsufficientDataActions",
                            )
                            if key in a
                        },
                    }
                    for a in rows
                ]
            if token in tokens:
                break
            tokens.add(token)
        raise HTTPException(409, detail={"code": "alarm_discovery_incomplete"})

    try:
        return await run_in_threadpool(read)
    except ClientError as error:
        raise HTTPException(
            409,
            detail={
                "code": "alarm_read_denied",
                "action": "cloudwatch:DescribeAlarms",
                "provider_code": error.response["Error"]["Code"],
                "request_id": error.response.get("ResponseMetadata", {}).get("RequestId"),
            },
        ) from None


async def receiver_health(service, binding):
    environment = os.environ.get("L5_DEPLOYMENT_ENV")
    if environment not in {"dev", "test", "prod"}:
        raise HTTPException(409, detail={"code": "alarm_receiver_not_installed"})
    name = f"adp-{environment}-l5-devops-alarms"
    identity = binding.provider_identity
    arn = f"arn:aws:events:{identity['region']}:{identity['account_id']}:rule/{name}"
    provider = await service.selected_provider(
        binding,
        session_policy=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [{"Effect": "Allow", "Action": ["events:DescribeRule", "events:ListTargetsByRule"], "Resource": arn}],
            }
        ),
    )

    def read():
        client = provider.client("events", config=Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 0}))
        rule = client.describe_rule(Name=name)
        targets = client.list_targets_by_rule(Rule=name)
        expected = {"source": ["aws.cloudwatch"], "detail-type": ["CloudWatch Alarm State Change"], "detail": {"state": {"value": ["ALARM"]}}}
        target = f"arn:aws:lambda:{identity['region']}:{identity['account_id']}:function:{name}"
        if (
            rule.get("Arn") != arn
            or rule.get("State") != "ENABLED"
            or json.loads(rule.get("EventPattern", "{}")) != expected
            or targets.get("NextToken")
            or targets.get("Targets") != [{"Id": "alarms", "Arn": target}]
        ):
            raise HTTPException(409, detail={"code": "alarm_receiver_unqualified"})
        return {"state": "ready", "rule_arn": arn, "target_arn": target}

    try:
        return await run_in_threadpool(read)
    except ClientError as error:
        raise HTTPException(
            409,
            detail={
                "code": "alarm_receiver_unavailable",
                "provider_code": error.response["Error"]["Code"],
                "request_id": error.response.get("ResponseMetadata", {}).get("RequestId"),
            },
        ) from None


async def verify_alarm_activation(backend, binding, settings, previous):
    sources = settings["devops"].get("incident_sources") or []
    if not sources:
        return
    service = DevopsService(backend)
    await receiver_health(service, binding)
    manual = [t for t in settings["devops"]["trigger_policies"] if t.get("kind") == "manual" and t.get("capability") == "investigation"]
    if len(manual) != 1 or len(manual[0].get("resource_refs", [])) != 1:
        raise HTTPException(409, detail={"code": "alarm_workload_ambiguous"})
    alarms = await read_alarms(
        service, binding, manual[0]["resource_refs"][0]["record_id"], names=[alarm_identity(s["alarm_arn"])[2] for s in sources]
    )
    before = {s["source_id"]: s for s in previous.settings["devops"].get("incident_sources", [])}
    for source in sources:
        matches = [a for a in alarms if a["alarm_arn"] == source["alarm_arn"] and a["alarm_revision"] == source["alarm_revision"]]
        if len(matches) != 1:
            raise HTTPException(409, detail={"code": "alarm_definition_changed"})
        if before.get(source["source_id"]) != source:
            try:
                at = datetime.fromisoformat(source["enabled_at"].replace("Z", "+00:00"))
                if at.tzinfo is None or not timedelta(0) <= datetime.now(UTC) - at <= timedelta(minutes=5):
                    raise ValueError()
            except (ValueError, TypeError):
                raise HTTPException(409, detail={"code": "alarm_activation_expired"}) from None


def create_router(backend_dependency):
    router = APIRouter(prefix="/v1/products/{product_id}/projects/{project_id}/services/{service_id}")

    @router.post("/bindings/{binding_id}/alarms")
    async def create_alarm(
        product_id: str,
        project_id: str,
        service_id: str,
        binding_id: str,
        body: CreateAlarm,
        key: str = Header(alias="Idempotency-Key"),
        backend=Depends(backend_dependency),
    ):
        if service_id != "devops":
            raise HTTPException(404)
        return await operate(backend, product_id, project_id, binding_id, body, key)

    @router.post("/bindings/{binding_id}/alarms/test")
    async def test_alarm(
        product_id: str,
        project_id: str,
        service_id: str,
        binding_id: str,
        body: TestAlarm,
        key: str = Header(alias="Idempotency-Key"),
        backend=Depends(backend_dependency),
    ):
        if service_id != "devops":
            raise HTTPException(404)
        return await operate(backend, product_id, project_id, binding_id, body, key, test=True)

    @router.get("/bindings/{binding_id}/alarms")
    async def alarms(product_id: str, project_id: str, service_id: str, binding_id: str, backend=Depends(backend_dependency)):
        if service_id != "devops":
            raise HTTPException(404)
        service = DevopsService(backend)
        configuration, version = await service.current(product_id, project_id)
        binding = await service.binding(configuration, version, binding_id)
        targets = [t for t in version.settings["devops"]["trigger_policies"] if t.get("kind") == "manual" and t.get("capability") == "investigation"]
        if len(targets) != 1 or len(targets[0].get("resource_refs", [])) != 1:
            raise HTTPException(409, detail={"code": "investigation_setup_required"})
        rows = await read_alarms(service, binding, targets[0]["resource_refs"][0]["record_id"])
        try:
            receiver = await receiver_health(service, binding)
        except HTTPException as error:
            receiver = {"state": "blocked", **(error.detail if isinstance(error.detail, dict) else {})}
        return {"configuration_revision": version.revision, "binding_id": binding.binding_id, "alarms": rows, "receiver": receiver}

    return router
