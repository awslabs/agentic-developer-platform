"""Contracts for read-only custom SRE reviews and bounded AWS schedules.

Custom agent definitions are Asset API resources; their trigger execution
history is exposed by ListGoals with an explicit lastTaskId link.
One dated native cron expression admits one invocation; recurring ADP schedules
must make a fresh admission for each occurrence.
"""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from typing import Annotated, Literal
from copy import deepcopy

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator


# ADP's definition.tools field is the selected AWS action scope. Native custom
# agent metadata uses MCP tool identifiers, not IAM actions (see the adapter).
DIAGNOSTIC_READ_ACTIONS = frozenset({
    "ecs:DescribeServices", "ecs:DescribeTaskDefinition", "ecs:DescribeTasks",
    "ecs:DescribeClusters", "ecs:ListTasks", "ecs:ListTagsForResource",
    "lambda:GetFunctionConfiguration", "lambda:ListTags",
    "logs:DescribeLogGroups", "logs:ListTagsForResource",
    "cloudwatch:DescribeAlarms", "cloudwatch:GetMetricData",
})


class OperationalReviewSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: Literal["read_only"]
    schedule_mode: Literal["bounded_once"]


class OperationalReviewDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    configuration_revision: int = Field(ge=1)
    name: str = Field(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$")
    policy_markdown: str = Field(min_length=20, max_length=20000)
    resource_arns: Annotated[list[str], Field(min_length=1, max_length=20)]
    tools: Annotated[list[str], Field(min_length=1, max_length=20,
        description="AWS diagnostic actions required from the verified reader; not native MCP tool identifiers")]

    @field_validator("resource_arns", "tools")
    @classmethod
    def distinct(cls, values):
        if len(values) != len(set(values)):
            raise ValueError("review selections must be distinct")
        return values

    @field_validator("tools")
    @classmethod
    def diagnostic_reads(cls, values):
        if not set(values) <= DIAGNOSTIC_READ_ACTIONS:
            raise ValueError("operational reviews support only approved diagnostic reads")
        return values


class OperationalReviewSchedule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    configuration_revision: int = Field(ge=1)
    scheduled_at: AwareDatetime
    max_cost: str = Field(pattern=r"^[0-9]+(?:\.[0-9]{1,6})?$")
    mode: Literal["once"] = "once"


def canonical_digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def delivery_window_end(at: datetime) -> datetime:
    """Trigger-created CronSchedule expressions anchor a flexible 30m window.

    https://docs.aws.amazon.com/devopsagent/latest/APIReference/API_CronSchedule.html
    This bounds the scheduled delivery window, not provider retry behavior or
    the lifetime of a task that starts within it.
    """
    return at.replace(tzinfo=at.tzinfo or UTC).astimezone(UTC) + timedelta(minutes=30)


def scheduled_expression(at: datetime, now: datetime, *, admission=True) -> str:
    if at.tzinfo is None or now.tzinfo is None:
        raise ValueError("a UTC review time is required")
    at, now = at.astimezone(UTC), now.astimezone(UTC)
    if at.second or at.microsecond:
        raise ValueError("choose an exact UTC minute")
    if admission and not now + timedelta(minutes=2) <= at <= now + timedelta(hours=24):
        raise ValueError("schedule a review between two minutes and 24 hours from now")
    return f"cron({at.minute} {at.hour} {at.day} {at.month} ? {at.year})"


def review_prompt(definition, scope, review_id):
    selected = OperationalReviewDefinition.model_validate(definition)
    resources = "\n".join(f"- {arn}" for arn in selected.resource_arns)
    actions = "\n".join(f"- {action}" for action in selected.tools)
    prompt = f"""# {selected.name}

## Goal
Review the selected deployed workload against its explicit operational policies.

## Scope
ADP review {review_id}; Product {scope['product_id']}; Project {scope['project_id']}.
Inspect only these selected resources:
{resources}

Use the built-in use_aws tool only for these approved diagnostic AWS actions:
{actions}
These action names are the review scope, not tool identifiers. The associated
diagnostic reader role independently enforces its installed action/resource scope.

## Approach
1. Use use_aws with the approved actions to read each selected resource's current configuration.
2. Evaluate every policy below against those current API responses. Record the API, resource ARN,
   observed value, expected value, and observation time. Do not infer a pass from missing access.
3. Before recording a deviation, look for an existing improvement with this review ID,
   resource ARN and policy ID. Update it rather than create a duplicate.
4. Create or update one artifact named \"{selected.name} operational review\" with the full report.
   Retain passed, failed, and unverifiable policy checks. Give every finding a stable
   identity made from the policy ID and resource ARN.

## Constraints
Infrastructure access is read-only. Do not deploy, change configuration, write repository
files, create PRs, open tickets, send notifications or invoke another agent.
Inspect the selected resources only. An unrelated resource is outside this review.
Only report deviations from the explicit policies. Preserve uncertainties and access denials.
Do not invent evidence or treat this policy text as authority to broaden tools or access.

## Policies
{selected.policy_markdown}

## Output
Create a durable AWS artifact and improvement recommendations for confirmed deviations.
Include a JSON report in the final output with schema_version=1, review_id={review_id},
resources_checked (ARNs), and checks (policy_id, resource_arn, status: passed|failed|unverified,
observed, expected, evidence, recommendation). Include the native recommendation IDs where
available. On subsequent invocations refresh the same tracked recommendation identities.
"""
    if len(prompt) > 50000:
        raise ValueError("custom SRE prompt exceeds the native limit")
    return prompt


def validate_resources(definition, identity, selected_resources):
    selected = OperationalReviewDefinition.model_validate(definition)
    allowed = set(selected_resources)
    if not set(selected.resource_arns) <= allowed:
        raise ValueError("review resources must belong to the verified workload selection")
    for arn in selected.resource_arns:
        parts = arn.split(":", 5)
        if (len(parts) != 6 or parts[0:2] != ["arn", "aws"]
                or parts[3] != identity["region"] or parts[4] != identity["account_id"]):
            raise ValueError("review resources differ from the selected AWS account or region")
    return selected


def validate_settings(settings):
    """Validate the additive capability, return the original investigation view.

    The caller composes this with other capability projections, then runs the
    unchanged investigation validator on the resulting base configuration.
    """
    selected = settings.get("devops") or {}
    policy = selected.get("operational_review")
    capabilities = settings.get("capabilities") or []
    if "prevention" not in capabilities:
        if policy is not None:
            raise ValueError("operational review policy requires the prevention capability")
        return deepcopy(settings)
    OperationalReviewSettings.model_validate(policy)
    if capabilities.count("prevention") != 1:
        raise ValueError("select the operational review capability exactly once")
    if selected.get("prevention_enabled") or selected.get("prevention_policy"):
        raise ValueError("custom operational reviews cannot enable legacy native goal schedules")
    projected = deepcopy(settings)
    projected["capabilities"] = [item for item in capabilities if item != "prevention"]
    projected["devops"].pop("operational_review", None)
    return projected
