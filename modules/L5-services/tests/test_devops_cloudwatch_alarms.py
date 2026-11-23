from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException

from l5_services.devops.cloudwatch_alarms import alarm_revision, cloudwatch_incident, relevant_alarm

ARN = "arn:aws:cloudwatch:us-east-1:123456789012:alarm:checkout-errors"
FUNCTION = "arn:aws:lambda:us-east-1:123456789012:function:checkout"
NOW = datetime(2026, 11, 23, tzinfo=UTC)


def event():
    return {"id": "delivery-one", "source": "aws.cloudwatch", "detail-type": "CloudWatch Alarm State Change",
            "account": "123456789012", "region": "us-east-1", "resources": [ARN],
            "detail": {"alarmName": "checkout-errors", "state": {"value": "ALARM", "timestamp": NOW.isoformat(), "reason": "Errors > 0"},
                       "previousState": {"value": "OK"}}}


def source():
    return {"alarm_arn": ARN, "enabled_at": (NOW - timedelta(minutes=10)).isoformat(), "environment_ref": {"record_id": "environment"}}


def test_duplicate_delivery_is_same_incident_but_later_transition_is_new():
    first = cloudwatch_incident(event(), source(), now=NOW)
    duplicate = {**event(), "id": "delivery-two"}
    assert cloudwatch_incident(duplicate, source(), now=NOW) == first
    duplicate["detail"]["state"]["timestamp"] = (NOW + timedelta(minutes=5)).isoformat()
    assert cloudwatch_incident(duplicate, source(), now=NOW + timedelta(minutes=5))["event_id"] != first["event_id"]


@pytest.mark.parametrize("field,value", [("account", "999999999999"), ("source", "tenant.cloudwatch"),
    ("region", "us-west-2"), ("resources", [ARN + "-other"])])
def test_foreign_event_cannot_select_product(field, value):
    with pytest.raises(HTTPException):
        cloudwatch_incident({**event(), field: value}, source(), now=NOW)


def test_no_old_alarm_or_repeated_alarm_state_replayed_after_enablement():
    value = event()
    value["detail"]["previousState"]["value"] = "ALARM"
    with pytest.raises(HTTPException):
        cloudwatch_incident(value, source(), now=NOW)
    with pytest.raises(HTTPException):
        cloudwatch_incident(event(), {**source(), "enabled_at": (NOW + timedelta(minutes=1)).isoformat()}, now=NOW)


def test_metric_math_checks_all_metrics_and_excludes_scaling_controls():
    metric = {"Namespace": "AWS/Lambda", "MetricName": "Errors", "Dimensions": [{"Name": "FunctionName", "Value": "checkout"}]}
    alarm = {"AlarmName": "checkout-errors", "AlarmArn": ARN, **metric, "Threshold": 0}
    assert relevant_alarm(alarm, FUNCTION)
    assert not relevant_alarm({**alarm, "AlarmName": "TargetTracking-checkout"}, FUNCTION)
    expression = {"AlarmName": "error-rate", "Metrics": [{"Id": "errors", "MetricStat": {"Metric": metric}}, {"Id": "rate", "Expression": "errors / 60"}]}
    assert relevant_alarm(expression, FUNCTION)
    changed = deepcopy(expression)
    changed["Metrics"].append({"Id": "other", "MetricStat": {"Metric": {**metric, "Dimensions": [{"Name": "FunctionName", "Value": "other"}]}}})
    assert not relevant_alarm(changed, FUNCTION)
    assert alarm_revision(alarm) == alarm_revision({**alarm, "StateValue": "ALARM"})
    assert alarm_revision(alarm) != alarm_revision({**alarm, "Threshold": 1})
    for external in ("SUM(SEARCH('other', 'Sum', 60))", "LAMBDA('other')", "INSIGHT_RULE_METRIC('other', 'Sum')"):
        changed = deepcopy(expression)
        changed["Metrics"][1]["Expression"] = external
        assert not relevant_alarm(changed, FUNCTION)
    changed = deepcopy(expression)
    changed["Metrics"][0]["AccountId"] = "999999999999"
    assert not relevant_alarm(changed, FUNCTION)


def test_documented_aws_defaults_do_not_change_alarm_identity():
    definition = {"AlarmArn": ARN, "AlarmName": "checkout-errors", "EvaluationPeriods": 1, "Threshold": 0}
    readback = {**definition, "DatapointsToAlarm": 1, "TreatMissingData": "missing", "EvaluateLowSampleCountPercentile": "evaluate"}
    assert alarm_revision(definition) == alarm_revision(readback)
    assert alarm_revision(definition) != alarm_revision({**readback, "DatapointsToAlarm": 2})
