"""Verify the one controlled transition and its actual native report."""

import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import jmespath
from l5_services.models.evidence import AssessmentResult
from l5_services.models.run import Run
from l5_services.models.setup import BindingOperation
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool


def projected_metadata(call, value, root):
    """AWS use_aws can return a JMESPath projection instead of the SDK wrapper.

    Recognize only direct field projections rooted at the expected response.
    Literals, functions, unrelated roots and computed values are not read proof.
    """
    if not isinstance(value, dict) or not isinstance(call.get("jmespath_filter"), str):
        return {}
    try:
        tree = jmespath.compile(call["jmespath_filter"]).parsed
        children = tree.get("children", [])
        if (
            tree["type"] != "subexpression"
            or len(children) != 2
            or children[0] != jmespath.compile(root).parsed
            or children[1]["type"] != "multi_select_dict"
        ):
            return {}
        fields = {}
        for pair in children[1]["children"]:
            source = pair["children"][0]
            if pair["type"] == "key_val_pair" and source["type"] == "field" and pair["value"] in value:
                fields[source["value"]] = value[pair["value"]]
        return fields
    except (ValueError, KeyError, TypeError, jmespath.exceptions.JMESPathError):
        return {}


def native_reads(report, target, logs):
    """Match successful native tool responses to exact workload/log requests."""
    calls, results = {}, {}
    for record in report.get("journal_records", []):
        if record.get("recordType") != "message":
            continue
        try:
            message = json.loads(record["content"]) if isinstance(record.get("content"), str) else record["content"]
        except (ValueError, TypeError):
            continue
        for block in message.get("content", []):
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("tool_name") == "use_aws":
                calls[block["id"]] = block.get("input", {})
            elif block.get("type") == "tool_result":
                results[block["id"]] = block
    verified = set()
    for key, call in calls.items():
        result = results.get(key, {})
        if (
            result.get("status") != "success"
            or str(call.get("aws_account_id")) != target.split(":")[4]
            or call.get("aws_region") != target.split(":")[3]
        ):
            continue
        texts = [block.get("text", "") for block in result.get("content", []) if isinstance(block, dict)]
        try:
            value = json.loads("".join(texts))
            value = value[str(call["aws_account_id"])]
        except (ValueError, KeyError, TypeError):
            continue
        if not isinstance(value, dict | list) or isinstance(value, dict) and any(k.casefold() in {"error", "errors", "exception"} for k in value):
            continue
        parameters = call.get("parameters", {})
        op = (call.get("service_name"), call.get("operation_name"))
        function = projected_metadata(call, value, "Configuration")
        ecs = projected_metadata(call, value, "services[0]")
        if (
            op == ("lambda", "get_function")
            and parameters.get("FunctionName") in {target, target.rsplit(":", 1)[-1]}
            and isinstance(value, dict)
            and (
                value.get("Configuration", {}).get("FunctionArn") == target
                or (
                    function.get("State") in {"Active", "Pending", "Inactive", "Failed"}
                    and isinstance(function.get("CodeSha256"), str)
                    and function["CodeSha256"]
                    and function.get("FunctionArn", target) == target
                )
            )
        ):
            verified.add("workload")
        if (
            op == ("ecs", "describe_services")
            and ":ecs:" in target
            and parameters.get("cluster") in {target.split("/")[1], ":".join(target.split(":")[:5]) + ":cluster/" + target.split("/")[1]}
            and any(s in {target, target.rsplit("/", 1)[-1]} for s in parameters.get("services", []))
            and isinstance(value, dict)
            and (
                any(s.get("serviceArn") == target for s in value.get("services", []))
                or (
                    ecs.get("status") in {"ACTIVE", "DRAINING", "INACTIVE"}
                    and all(type(ecs.get(field)) is int and ecs[field] >= 0 for field in ("desiredCount", "runningCount"))
                    and ecs.get("serviceArn", target) == target
                )
            )
        ):
            verified.add("workload")
        if (
            op == ("logs", "filter_log_events")
            and parameters.get("logGroupName") == logs.split(":log-group:", 1)[1].removesuffix(":*")
            and isinstance(value, dict)
            and isinstance(value.get("events"), list)
        ):
            verified.add("logs")
    return sorted(verified)


def transition_events(history, arn, operation_id):
    reason = f"ADP controlled alarm-routing test {operation_id}. No workload failure was injected."
    matches = set()
    for entry in history.get("AlarmHistoryItems", []):
        try:
            state = json.loads(entry["HistoryData"])["newState"]
            if state.get("stateValue") == "ALARM" and state.get("stateReason") == reason:
                at = entry["Timestamp"]
                if isinstance(at, str):
                    at = datetime.fromisoformat(at.replace("Z", "+00:00"))
                at = at.astimezone(UTC)
                matches.add("cloudwatch:" + sha256(f"{arn}:{at.isoformat()}:ALARM".encode()).hexdigest())
        except (ValueError, KeyError, TypeError):
            continue
    return matches


async def verify(scope, backend, journal):
    from src.l5_backend_devops import DevopsService
    from src.l5_setup_task_execution import persist, refuse

    selected = scope.context["execution"]
    service = DevopsService(backend)
    configuration, version = await service.current(scope.context["product_id"], scope.context["project_id"])
    binding = await service.binding(configuration, version, selected["binding_id"])
    if not journal.get("event_id"):
        operation = await scope.db.get(BindingOperation, (scope.draft.tenant_id, journal["effects"]["test"]["operation_id"]))
        arn = journal["alarm_arn"]
        provider = await service.selected_provider(
            binding,
            session_policy=json.dumps(
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Action": "cloudwatch:DescribeAlarmHistory",
                            "Resource": arn,
                            "Condition": {"DateLessThan": {"aws:CurrentTime": (datetime.now(UTC) + timedelta(minutes=5)).isoformat()}},
                        }
                    ],
                }
            ),
        )
        history = await run_in_threadpool(
            provider.client("cloudwatch").describe_alarm_history,
            AlarmName=arn.split(":alarm:", 1)[1],
            HistoryItemType="StateUpdate",
            MaxRecords=100,
            StartDate=datetime.fromisoformat(operation.creation_receipt["submitted_at"]),
        )
        matches = transition_events(history, arn, operation.operation_id)
        if len(matches) != 1:
            refuse("setup_alarm_transition_not_verified")
        journal["event_id"] = next(iter(matches))
        await persist(scope, journal)
    runs = (
        await scope.db.scalars(
            select(Run)
            .where(
                Run.tenant_id == scope.draft.tenant_id,
                Run.configuration_id == selected["configuration_id"],
                Run.binding_id == selected["binding_id"],
                Run.trigger_id == journal["trigger_id"],
                Run.admission["event_id"].as_string() == journal["event_id"],
            )
            .limit(2)
        )
    ).all()
    if not runs:
        journal["message"] = "Waiting for the alarm event to be admitted."
        await persist(scope, journal)
        return journal
    if len(runs) != 1:
        refuse("setup_alarm_multiple_admissions")
    run = runs[0]
    journal["run_id"], journal["run_state"] = run.run_id, run.state
    journal["message"] = "AWS investigation: " + run.state.replace("_", " ")
    if run.state in {"failed", "cancelled", "rejected", "expired"}:
        refuse("setup_investigation_" + run.state)
    if run.state == "succeeded":
        results = (
            await scope.db.scalars(
                select(AssessmentResult).where(AssessmentResult.tenant_id == run.tenant_id, AssessmentResult.run_id == run.run_id).limit(2)
            )
        ).all()
        if len(results) != 1:
            refuse("setup_native_result_not_collected")
        store = await backend.result_store(scope.context["product_id"], scope.context["project_id"], "devops")
        result = await store.get(results[0].result_id)
        reference, contents = await store.artifact(result["evidence_ref"]["artifact_id"])
        report = json.loads(contents)
        if report.get("native_job_ref") != run.native_job_ref or report.get("task", {}).get("status") != "COMPLETED":
            refuse("setup_native_result_mismatch")
        if not any(
            r.get("recordType") in {"investigation_summary", "investigation_summary_md"} and r.get("content")
            for r in report.get("journal_records", [])
        ):
            refuse("setup_native_report_missing")
        checks = native_reads(report, selected["resource_arn"], journal["plan"]["document"]["values"]["telemetry_arn"])
        if checks != ["logs", "workload"]:
            refuse("setup_native_telemetry_not_verified")
        findings = await store.findings(result["result_id"])
        if len(findings) != result["finding_count"]:
            refuse("setup_findings_not_registered")
        journal.update(
            phase="ready",
            verified_at=datetime.now(UTC).isoformat(),
            authorization_expires_at=selected["expires_at"],
            result_id=result["result_id"],
            finding_count=len(findings),
            report=reference,
            verified_native_reads=checks,
            message="Automatic investigation verified; report and findings are available.",
        )
    await persist(scope, journal)
    return journal
