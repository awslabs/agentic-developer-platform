"""CloudWatch alarm identity, workload matching and stable incident translation.

AWS emits these events on the account's default EventBridge bus:
https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch-and-eventbridge.html
Transport authenticates the installed relay before using this adapter.
"""

import json
import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from fastapi import HTTPException


def alarm_identity(arn):
    match = re.fullmatch(r"arn:aws:cloudwatch:([a-z0-9-]+):([0-9]{12}):alarm:([^\x00-\x1f]{1,255})", arn or "")
    if not match:
        raise ValueError("Select a CloudWatch alarm ARN")
    region, account, name = match.groups()
    return account, region, name


def workload_metrics(resource_arn):
    if re.fullmatch(r"arn:aws:lambda:[a-z0-9-]+:[0-9]{12}:function:[A-Za-z0-9_-]+", resource_arn):
        return "AWS/Lambda", {"FunctionName": resource_arn.split(":")[-1]}
    if re.fullmatch(r"arn:aws:ecs:[a-z0-9-]+:[0-9]{12}:service/[^/]+/[^/]+", resource_arn):
        _, cluster, service = resource_arn.split("/")
        return "AWS/ECS", {"ClusterName": cluster, "ServiceName": service}
    raise ValueError("Alarm discovery requires a supported selected workload")


def relevant_alarm(alarm, resource_arn):
    """Prove every metric belongs to this workload, including metric-math alarms.

    Composite alarms need separate dependency evidence. AWS target-tracking
    alarms are scaling controls; do not repurpose them as incidents.
    """
    namespace, dimensions = workload_metrics(resource_arn)
    if alarm.get("AlarmName", "").startswith("TargetTracking-") or alarm.get("AlarmRule"):
        return False
    safe_functions = {"SUM", "AVG", "MIN", "MAX", "IF", "ABS", "CEIL", "FLOOR", "FILL", "RATE", "DIFF", "DIFF_TIME",
                      "RUNNING_SUM", "ANOMALY_DETECTION_BAND", "METRICS", "TIME_SERIES", "DATAPOINT_COUNT", "PERIOD"}
    for query in alarm.get("Metrics", []):
        if query.get("AccountId", resource_arn.split(":")[4]) != resource_arn.split(":")[4]:
            return False
        # Dynamic searches and external data functions do not establish exact
        # workload ownership, even alongside a correctly scoped metric.
        if set(re.findall(r"([A-Z_]+)\s*\(", query.get("Expression", ""))) - safe_functions:
            return False
    metrics = ([q["MetricStat"]["Metric"] for q in alarm.get("Metrics", []) if "MetricStat" in q]
               if "Metrics" in alarm else [alarm])
    return bool(metrics) and all(
        m.get("Namespace") == namespace
        and {d["Name"]: d["Value"] for d in m.get("Dimensions", [])} == dimensions
        for m in metrics
    )


def alarm_revision(alarm):
    """Pin the alarm definition; state and evaluation timestamps are observations."""
    fields = ("AlarmArn", "AlarmName", "Namespace", "MetricName", "Dimensions", "Metrics", "Statistic",
              "ExtendedStatistic", "Period", "EvaluationPeriods", "DatapointsToAlarm", "Threshold",
              "ComparisonOperator", "TreatMissingData", "ThresholdMetricId", "EvaluateLowSampleCountPercentile")
    definition = {k: alarm[k] for k in fields if k in alarm}
    for field, default in (("DatapointsToAlarm", alarm.get("EvaluationPeriods")), ("TreatMissingData", "missing"),
                           ("EvaluateLowSampleCountPercentile", "evaluate")):
        definition.setdefault(field, default)
    if "Dimensions" in definition:
        definition["Dimensions"] = sorted(definition["Dimensions"], key=lambda d: (d["Name"], d["Value"]))
    return sha256(json.dumps(definition, sort_keys=True,
                             separators=(",", ":"), default=str).encode()).hexdigest()


def cloudwatch_incident(event, source, *, now=None):
    """Use alarm ARN + state timestamp, not delivery ID or wall clock, as identity."""
    now = now or datetime.now(UTC)
    detail = event.get("detail") or {}
    state = detail.get("state") or {}
    arn = source["alarm_arn"]
    account, region, name = alarm_identity(arn)
    if (event.get("source") != "aws.cloudwatch" or event.get("detail-type") != "CloudWatch Alarm State Change"
            or event.get("account") != account or event.get("region") != region
            or event.get("resources") != [arn] or detail.get("alarmName") != name
            or state.get("value") != "ALARM" or (detail.get("previousState") or {}).get("value") == "ALARM"):
        raise HTTPException(422, detail={"code": "alarm_event_mismatch"})
    try:
        at = datetime.fromisoformat(state["timestamp"].replace("Z", "+00:00"))
        enabled_at = datetime.fromisoformat(source["enabled_at"].replace("Z", "+00:00"))
        if at.tzinfo is None or enabled_at.tzinfo is None or at < enabled_at or not timedelta(0) <= now - at <= timedelta(hours=24):
            raise ValueError("outside selected delivery window")
    except (KeyError, TypeError, ValueError, AttributeError):
        raise HTTPException(409, detail={"code": "alarm_event_expired"}) from None
    reason = state.get("reason", "CloudWatch reported ALARM")
    if not isinstance(reason, str):
        raise HTTPException(422, detail={"code": "alarm_event_mismatch"})
    question = (f"Investigate CloudWatch alarm {name} ({arn}), which entered ALARM at {at.isoformat()}. "
                f"Alarm reason: {reason[:1000]}\n{source.get('investigation_guidance', '')}")[:4000]
    return {"event_id": "cloudwatch:" + sha256(f"{arn}:{at.isoformat()}:ALARM".encode()).hexdigest(),
            "environment_ref": source["environment_ref"], "severity": "high", "question": question}
