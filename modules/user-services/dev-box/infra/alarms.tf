# =============================================================================
# Crew home backup health
# =============================================================================
# A Crew box captures its home every 15 minutes and once more before every stop,
# and the capture fails OPEN by design: a refusal never blocks a stop. Between
# 2026-11-06 and 2026-11-10 the owner's box recorded 33 consecutive
# pre_stop_checkpoint_failed rows ("Crew home exceeds the checkpoint size bound")
# and nothing alarmed. Five days with no recovery point, discovered by accident.
#
# controller/checkpoint.py now publishes the length of the current run of failed
# pre-stop captures as a gauge after every capture (0 after a verified or
# unchanged one), and this alarm reads it.
#
# Undimensioned, deliberately, like the gateway's pricing alarms
# (modules/gateway/infra/modules/budget-lambda/alarms.tf): CloudWatch cannot
# alarm on a SEARCH() expression, so a per-box dimension would make the metric
# un-alarmable and mint one paid custom metric per box. "Someone's captures keep
# failing" is the page; which owner is in dev_box_events and the controller log.
#
# Maximum, not Sum: the value is a streak length, not a count of events. Three
# failures from three different boxes in one hour is a different (and also
# interesting) fact, but it must not read as one box failing three times.
#
# treat_missing_data = "notBreaching": a fleet where nobody stopped a box
# publishes nothing at all, and that is not a fault.
#
# No ok_actions: a verified capture publishes 0 and the alarm returns to OK by
# itself, so an auto-notified OK would mostly announce "the owner stopped the box
# again", not "the backup problem is fixed".

variable "checkpoint_alarm_sns_topic_arns" {
  description = "SNS topics notified when a Crew box's home checkpoints keep failing. Empty leaves the alarm visible in CloudWatch but silent."
  type        = list(string)
  default     = []
  validation {
    condition     = alltrue([for arn in var.checkpoint_alarm_sns_topic_arns : can(regex("^arn:aws:sns:[a-z0-9-]+:[0-9]{12}:[A-Za-z0-9_-]+$", arn))])
    error_message = "Supply exact SNS topic ARNs."
  }
}

variable "checkpoint_failure_streak_threshold" {
  description = "Consecutive failed pre-stop Crew captures for one box that raise the alarm."
  type        = number
  default     = 3
  validation {
    condition     = var.checkpoint_failure_streak_threshold >= 2 && var.checkpoint_failure_streak_threshold <= 20
    error_message = "A streak alarm below 2 pages on a single transient refusal; above 20 it is days of silence again."
  }
}

resource "aws_cloudwatch_metric_alarm" "crew_checkpoint_failure_streak" {
  alarm_name        = "adp-dev-box-${var.deployment_id}-crew-checkpoint-failure-streak"
  alarm_description = <<-EOT
    A Dev Box owner's Crew home failed to check point ${var.checkpoint_failure_streak_threshold} times in a row before a stop.

    The box still stops (the capture fails open), but the owner has no fresh
    recovery point: a Replace, a lost workspace disk or a rebuild-from-checkpoint
    restores the last VERIFIED capture, which is now at least that many stops old.

    Remediation: read the owner's refusal in the control database
    (dev_box_events.event_type = 'pre_stop_checkpoint_failed', column `detail`)
    or in the dev-box controller pod log ("dev-box pre-stop checkpoint failed").
    The same reason is on the owner's Dev Box page (GET /cloud-desktops,
    `crew_checkpoint`). "Crew home exceeds the checkpoint size bound" means the
    home carries bytes the archive allowlist should be excluding, not that the
    bound needs raising.

    Note: this counts PRE-STOP captures only. The 15-minute timer's refusals never
    reach the control plane, so they surface as a stale `crew_checkpoint.state` on
    the owner's page instead of here.
  EOT

  namespace           = "ADP/DevBox"
  metric_name         = "PreStopCheckpointFailureStreak"
  statistic           = "Maximum"
  period              = 3600
  comparison_operator = "GreaterThanOrEqualToThreshold"
  threshold           = var.checkpoint_failure_streak_threshold
  evaluation_periods  = 1
  treat_missing_data  = "notBreaching"
  alarm_actions       = var.checkpoint_alarm_sns_topic_arns

  tags = merge(local.tags, {
    Name    = "adp-dev-box-${var.deployment_id}-crew-checkpoint-failure-streak"
    Service = "cloudwatch"
    Purpose = "crew-home-backup-health"
  })
}

# The controller publishes the gauge above with its fenced role. Namespace-bound:
# PutMetricData takes no resource ARN, so the namespace condition is the only
# scope available, and the controller needs no other CloudWatch permission.
resource "aws_iam_role_policy" "controller_metrics" {
  name = "checkpoint-health-metrics"
  role = aws_iam_role.controller.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "PublishCheckpointHealth"
      Effect   = "Allow"
      Action   = ["cloudwatch:PutMetricData"]
      Resource = "*"
      Condition = {
        StringEquals = { "cloudwatch:namespace" = "ADP/DevBox", "aws:RequestedRegion" = var.region }
      }
    }]
  })
}
