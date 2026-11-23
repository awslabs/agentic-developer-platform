"""Live evidence for a selected Product workload; no deployment side effects."""

import json
from datetime import UTC, datetime, timedelta

from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from src.l5_setup_task_scope import SetupDevopsReader


async def inspect_deployment(scope, query):
    targets = [e for e in scope.context["evidence"] if e.get("kind") == "investigation_target" and e["id"] == query.get("target_id")]
    if len(targets) != 1:
        raise HTTPException(422, detail={"code": "setup_target_not_in_selected_product"})
    value = targets[0]["value"]
    service = SetupDevopsReader(scope)
    binding = await service.selected_binding()
    arn = value["resource_arn"]
    kind = value["workload_kind"]
    if query["kind"] == "alarms":
        from src.l5_devops_alarms import read_alarms

        try:
            alarms = await read_alarms(service, binding, arn)
        except HTTPException as error:
            return [{"id": "alarms", "kind": "access_gap", "value": {"resource_arn": arn, "complete": False, **error.detail}}]
        await service.selected_binding()
        return [
            {
                "id": "alarms",
                "kind": "workload_alarms",
                "value": {
                    "resource_arn": arn,
                    "target_id": targets[0]["id"],
                    "observed_at": datetime.now(UTC).isoformat(),
                    "alarms": alarms[:10],
                    "complete": len(alarms) <= 10,
                    "note": "Metric and metric-math alarms for this workload. Composite and AWS-managed scaling alarms are excluded.",
                },
            }
        ]
    else:
        action, resource = ("lambda:GetFunction" if kind == "lambda" else "ecs:DescribeServices"), arn
    provider = await service.selected_provider(
        binding,
        session_policy=json.dumps(
            {
                "Version": "2012-10-17",
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": action,
                        "Resource": resource,
                        "Condition": {
                            "StringEquals": {"aws:RequestedRegion": binding.provider_identity["region"]},
                            "DateLessThan": {"aws:CurrentTime": (datetime.now(UTC) + timedelta(minutes=5)).isoformat()},
                        },
                    }
                ],
            }
        ),
    )
    config = Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 0})

    def read():
        observed = {
            "resource_arn": arn,
            "account_id": binding.provider_identity["account_id"],
            "region": binding.provider_identity["region"],
            "observed_at": datetime.now(UTC).isoformat(),
            "target_id": targets[0]["id"],
            "deployed_commit": None,
        }
        if kind == "lambda":
            data = provider.client("lambda", config=config).get_function(FunctionName=arn)["Configuration"]
            if data.get("FunctionArn") != arn:
                raise ValueError("AWS workload identity differs")
            return {
                **observed,
                "exists": True,
                "kind": kind,
                "deployment": {
                    k: data[k] for k in ("State", "LastUpdateStatus", "LastModified", "CodeSha256", "Version", "Runtime", "PackageType") if k in data
                },
            }
        data = provider.client("ecs", config=config).describe_services(cluster=arn.split("/")[1], services=[arn])
        if any(failure.get("reason") != "MISSING" for failure in data.get("failures", [])):
            raise HTTPException(409, detail={"code": "setup_workload_read_unavailable"})
        if data.get("failures") or len(data.get("services", [])) != 1:
            return {**observed, "exists": False, "kind": kind, "note": "The selected ECS service was not returned; no replacement was inferred."}
        row = data["services"][0]
        if row.get("serviceArn") != arn:
            raise ValueError("AWS workload identity differs")
        return {
            **observed,
            "exists": row.get("status") == "ACTIVE",
            "kind": kind,
            "deployment": {k: row[k] for k in ("status", "desiredCount", "runningCount", "pendingCount", "taskDefinition", "clusterArn") if k in row},
            "deployments": [
                {k: d[k] for k in ("id", "status", "taskDefinition", "desiredCount", "runningCount", "rolloutState") if k in d}
                for d in row.get("deployments", [])[:5]
            ],
        }

    try:
        value = await run_in_threadpool(read)
        category = "deployment" if query["kind"] == "deployment" else "workload_alarms"
    except ClientError as error:
        # A denied lookup is never evidence that a stack/alarm is absent.
        value = {
            "resource_arn": arn,
            "action": action,
            "provider_code": error.response.get("Error", {}).get("Code", "unavailable"),
            "request_id": error.response.get("ResponseMetadata", {}).get("RequestId"),
            "complete": False,
        }
        category = "access_gap"
    await service.selected_binding()
    return [{"id": query["kind"], "kind": category, "value": value}]
