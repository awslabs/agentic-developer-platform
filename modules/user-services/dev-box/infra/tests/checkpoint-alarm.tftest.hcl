# A streak of refused Crew home captures must page someone. The owner's box refused
# every capture for five days (2026-11-06 → 11-10, 33 consecutive failures) with no
# alarm anywhere, so these assertions pin the shape that makes the gauge alarmable:
# the controller may publish it, and the alarm reads a streak, not a count.

mock_provider "aws" {
  mock_resource "aws_iam_instance_profile" {
    defaults = { arn = "arn:aws:iam::000000000000:instance-profile/example-guest" }
  }
  mock_data "aws_prefix_list" {
    defaults = { id = "pl-0123456789abcdef0" }
  }
}

override_resource {
  target = aws_iam_role.workspace_snapshot_dlm
  values = { arn = "arn:aws:iam::000000000000:role/example-snapshot-dlm" }
}

variables {
  account_id                     = "000000000000"
  region                         = "us-east-1"
  environment                    = "example"
  deployment_id                  = "example-deployment"
  vpc_id                         = "vpc-0123456789abcdef0"
  private_subnet_id              = "subnet-0123456789abcdef0"
  gateway_security_group_id      = "sg-11111111111111111"
  ssm_endpoint_security_group_id = "sg-22222222222222222"
  controller_principal_arn       = "arn:aws:iam::000000000000:role/example-controller"
  image_id                       = "ami-0123456789abcdef0"
  source_revision                = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  template_revision              = "r1"
  instance_size                  = "t3.small"
  workspace_disk_gb              = 40
  kms_key_arn                    = "arn:aws:kms:us-east-1:000000000000:key/00000000-0000-0000-0000-000000000000"
}

run "default_streak_alarm" {
  command = apply

  assert {
    condition = (aws_cloudwatch_metric_alarm.crew_checkpoint_failure_streak.namespace == "ADP/DevBox"
    && aws_cloudwatch_metric_alarm.crew_checkpoint_failure_streak.metric_name == "PreStopCheckpointFailureStreak")
    error_message = "The alarm must read the gauge the dev-box controller publishes."
  }
  assert {
    condition = (aws_cloudwatch_metric_alarm.crew_checkpoint_failure_streak.statistic == "Maximum"
      && aws_cloudwatch_metric_alarm.crew_checkpoint_failure_streak.threshold == 3
      && aws_cloudwatch_metric_alarm.crew_checkpoint_failure_streak.comparison_operator == "GreaterThanOrEqualToThreshold"
    && aws_cloudwatch_metric_alarm.crew_checkpoint_failure_streak.evaluation_periods == 1)
    error_message = "Three consecutive refused captures for one box must raise the alarm; a streak is a maximum, not a sum."
  }
  assert {
    condition = (aws_cloudwatch_metric_alarm.crew_checkpoint_failure_streak.treat_missing_data == "notBreaching"
      && length(coalesce(aws_cloudwatch_metric_alarm.crew_checkpoint_failure_streak.ok_actions, [])) == 0
    && length(coalesce(aws_cloudwatch_metric_alarm.crew_checkpoint_failure_streak.alarm_actions, [])) == 0)
    error_message = "A fleet that stopped no box publishes nothing, which is not a fault; notifications are opt-in."
  }
  assert {
    condition = length([
      for statement in jsondecode(aws_iam_role_policy.controller_metrics.policy).Statement :
      statement if statement.Action == ["cloudwatch:PutMetricData"] && statement.Condition.StringEquals["cloudwatch:namespace"] == "ADP/DevBox"
    ]) == 1
    error_message = "The controller may publish only into its own metric namespace."
  }
  assert {
    condition     = !strcontains(jsonencode(jsondecode(aws_iam_role_policy.controller.policy).Statement), "cloudwatch:")
    error_message = "Metric publication belongs in its own policy, not in the host-lifecycle grant."
  }
}

run "wired_streak_alarm" {
  command = apply

  variables {
    checkpoint_alarm_sns_topic_arns     = ["arn:aws:sns:us-east-1:000000000000:adp-dev-box-alerts"]
    checkpoint_failure_streak_threshold = 2
  }

  assert {
    condition = (aws_cloudwatch_metric_alarm.crew_checkpoint_failure_streak.alarm_actions == toset(["arn:aws:sns:us-east-1:000000000000:adp-dev-box-alerts"])
    && aws_cloudwatch_metric_alarm.crew_checkpoint_failure_streak.threshold == 2)
    error_message = "An operator must be able to page a real topic and tighten the streak."
  }
  assert {
    condition     = strcontains(aws_cloudwatch_metric_alarm.crew_checkpoint_failure_streak.alarm_description, "dev_box_events")
    error_message = "The alarm must name where the refusal reason is read."
  }
}
