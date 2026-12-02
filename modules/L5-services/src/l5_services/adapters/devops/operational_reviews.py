"""Supported Asset/Trigger APIs for read-only AWS custom SRE reviews."""

from datetime import UTC, datetime, timedelta
from dataclasses import dataclass
import json
import re

from l5_services.devops.operational_reviews import OperationalReviewDefinition, canonical_digest, delivery_window_end, scheduled_expression
from l5_services.devops.results import TERMINAL_STATUS, evidence_bytes
from l5_services.devops.task_execution import review_execution


class ReviewContractError(ValueError):
    pass


@dataclass(frozen=True)
class ReviewTask:
    """Resolved execution evidence beside the unchanged provider task."""
    native: dict
    execution_id: str
    execution_lookup: dict | None = None
    trigger_goal: dict | None = None


def has_output(value):
    """Require actual content, not an empty journal envelope or lifecycle flag.

    Journal content is a provider Document, not a qualified custom-report
    schema. Keep the full evidence for acceptance; do not infer a clean review
    from COMPLETED alone while its output may still be propagating.
    """
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, dict):
        return any(has_output(item) for item in value.values())
    if isinstance(value, list):
        return any(has_output(item) for item in value)
    return False


def pages(method, field, *, size_key="maxResults", **selection):
    result, seen, token = [], set(), None
    for _ in range(10):
        page = method(**selection, **{size_key: 100}, **({"nextToken": token} if token else {}))
        items = page.get(field)
        if not isinstance(items, list) or len(items) > 100 or any(not isinstance(item, dict) for item in items):
            raise ReviewContractError("native review listing is not a bounded page")
        result.extend(items)
        token = page.get("nextToken")
        if not token:
            return result
        if not isinstance(token, str) or token in seen:
            raise ReviewContractError("native review listing repeats a cursor")
        seen.add(token)
    raise ReviewContractError("native review listing exceeds ten pages")


class OperationalReviewAdapter:
    def __init__(self, client, space_id, *, space_arn=None, clock=None):
        self.client, self.space_id = client, space_id
        self.space_arn = space_arn
        self.clock = clock or (lambda: datetime.now(UTC))

    def check_space(self):
        space = self.client.get_agent_space(agentSpaceId=self.space_id).get("agentSpace") or {}
        if space.get("agentSpaceId") != self.space_id:
            raise ReviewContractError("custom review space changed")

    @staticmethod
    def metadata(review):
        # AWS's operational-review sample assigns the built-in use_aws MCP
        # tool. IAM action strings may be accepted as Asset metadata but do not
        # identify runtime tools. Keep their separate scope in the definition
        # and prompt; the verified reader policy is the permission boundary.
        OperationalReviewDefinition.model_validate(review.definition)
        return {"name": review.name, "tools": ["use_aws"], "skills": [], "memory_stores": []}

    def asset(self, review, asset_id=None):
        self.check_space()
        asset_id = asset_id or (review.native_asset_ref or {}).get("asset_id")
        if not asset_id:
            raise ReviewContractError("custom review asset identity unavailable")
        asset = self.client.get_asset(agentSpaceId=self.space_id, assetId=asset_id).get("asset") or {}
        metadata = asset.get("metadata")
        if (asset.get("assetId") != asset_id or asset.get("assetType") != "custom_agent"
                or type(asset.get("version")) is not int or asset["version"] < 1
                or not isinstance(metadata, dict)
                or any(metadata.get(key, []) != value for key, value in self.metadata(review).items())):
            raise ReviewContractError("custom review asset differs from the admitted definition")
        file = self.client.get_asset_file(agentSpaceId=self.space_id, assetId=asset_id,
                                          assetVersion=asset["version"], path="AGENT.md").get("file") or {}
        if file.get("path") != "AGENT.md" or file.get("content") != {"text": review.prompt}:
            raise ReviewContractError("custom review prompt differs from the admitted definition")
        return {"asset_id": asset_id, "version": asset["version"],
                "definition_hash": review.definition_hash, "prompt_sha256": canonical_digest(review.prompt)}

    def create(self, review):
        self.check_space()
        response = self.client.create_asset(agentSpaceId=self.space_id, assetType="custom_agent",
            metadata=self.metadata(review), content={"file": {"path": "AGENT.md", "body": {"text": review.prompt}}},
            clientToken=review.review_id)
        asset_id = (response.get("asset") or {}).get("assetId")
        if not asset_id:
            raise ReviewContractError("native custom review creation outcome is unknown")
        return self.asset(review, asset_id)

    def reconcile(self, review):
        candidates = [item for item in pages(self.client.list_assets, "items", agentSpaceId=self.space_id,
            assetType="custom_agent") if (item.get("metadata") or {}).get("name") == review.name]
        if not candidates:
            return None
        if len(candidates) != 1:
            raise ReviewContractError("multiple native assets match the review identity")
        return self.asset(review, candidates[0].get("assetId"))

    @staticmethod
    def action(review):
        return {"actionType": "create:task", "task": {"agent": "custom:" + review.native_asset_ref["asset_id"]}}

    def trigger(self, review, scheduled, trigger_id, *, status=None):
        value = self.client.get_trigger(agentSpaceId=self.space_id, triggerId=trigger_id).get("trigger") or {}
        expected = {"schedule": {"expression": scheduled_expression(scheduled.scheduled_at, self.clock(), admission=False)}}
        if (value.get("triggerId") != trigger_id or value.get("agentSpaceId") != self.space_id
                or value.get("type") != "TIME_BASED" or value.get("condition") != expected
                or value.get("action") != self.action(review) or value.get("status") not in {"Active", "Inactive"}
                or status is not None and value.get("status") != status):
            raise ReviewContractError("native trigger differs from the owned single review schedule")
        return value

    def create_trigger(self, review, scheduled):
        if self.asset(review) != review.native_asset_ref:
            raise ReviewContractError("custom review changed before scheduling")
        expression = scheduled_expression(scheduled.scheduled_at, self.clock())
        response = self.client.create_trigger(agentSpaceId=self.space_id, type="TIME_BASED",
            condition={"schedule": {"expression": expression}}, action=self.action(review), status="Active",
            clientToken=scheduled.run_id)
        identifier = (response.get("trigger") or {}).get("triggerId")
        if not identifier:
            raise ReviewContractError("native scheduled review creation outcome is unknown")
        self.trigger(review, scheduled, identifier, status="Active")
        return identifier

    def reconcile_trigger(self, review, scheduled):
        expression = scheduled_expression(scheduled.scheduled_at, self.clock(), admission=False)
        matches = [item for item in pages(self.client.list_triggers, "items", agentSpaceId=self.space_id)
                   if item.get("condition") == {"schedule": {"expression": expression}}
                   and item.get("action") == self.action(review) and item.get("type") == "TIME_BASED"]
        if not matches:
            return None
        if len(matches) != 1:
            raise ReviewContractError("multiple native triggers match the owned review")
        identifier = matches[0].get("triggerId")
        self.trigger(review, scheduled, identifier)
        return identifier

    def goal(self, scheduled):
        """AWS exposes a trigger's task through its same-ID Goal.lastTaskId.

        Task.metadata has no documented trigger keys. The live CUSTOM task
        also carries an assetId omitted by some SDK models; neither that field
        nor task titles are needed for this modeled, direct provider linkage.
        """
        if (not isinstance(self.space_arn, str)
                or not re.fullmatch(r"arn:aws:aidevops:[a-z0-9-]+:[0-9]{12}:agentspace/" + re.escape(self.space_id), self.space_arn)):
            raise ReviewContractError("custom review requires its admitted native space ARN")
        matches = [item for item in pages(self.client.list_goals, "goals", size_key="limit", agentSpaceId=self.space_id)
                   if item.get("goalId") == scheduled.native_trigger_id]
        if not matches:
            return None
        if len(matches) != 1:
            raise ReviewContractError("native trigger has multiple goal records")
        goal = matches[0]
        if goal.get("agentSpaceArn") != self.space_arn or goal.get("goalType") != "CUSTOMER_DEFINED":
            raise ReviewContractError("native trigger goal differs from the admitted custom review")
        task_id = goal.get("lastTaskId")
        if task_id is not None and (not isinstance(task_id, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", task_id)):
            raise ReviewContractError("native trigger goal has an invalid task identity")
        return goal

    def linked_task(self, task, scheduled, goal):
        """Require the exact native trigger/goal/task chain, never prose or time."""
        return (isinstance(goal, dict) and goal.get("goalId") == scheduled.native_trigger_id
                and self.space_arn is not None and goal.get("agentSpaceArn") == self.space_arn
                and goal.get("goalType") == "CUSTOMER_DEFINED"
                and isinstance(goal.get("lastTaskId"), str) and bool(goal["lastTaskId"])
                and task.get("taskId") == goal["lastTaskId"] and task.get("agentSpaceId") == self.space_id
                and task.get("taskType") == "CUSTOM")

    def task(self, review, scheduled):
        if not scheduled.native_trigger_id:
            return None
        self.trigger(review, scheduled, scheduled.native_trigger_id)
        goal = self.goal(scheduled)
        if goal is None or goal.get("lastTaskId") is None:
            return None
        task_id = goal["lastTaskId"]
        task = self.client.get_backlog_task(agentSpaceId=self.space_id, taskId=task_id).get("task") or {}
        if (task.get("agentSpaceId") != self.space_id or task.get("taskId") != task_id
                or not self.linked_task(task, scheduled, goal)
                or scheduled.native_task_id is not None and task_id != scheduled.native_task_id):
            raise ReviewContractError("native review task changed or is not attributable to this trigger")
        lookup = None
        if task.get("executionId") in (None, ""):
            lookup = {"agent_space_id": self.space_id, "task_id": task_id, "pages": []}
            token, seen = None, set()
            for _ in range(20):
                page = self.client.list_executions(agentSpaceId=self.space_id, taskId=task_id, limit=100,
                                                  **({"nextToken": token} if token else {}))
                if not isinstance(page, dict):
                    raise ReviewContractError("native review execution listing is not a page")
                lookup["pages"].append(page)
                token = page.get("nextToken")
                if not token:
                    break
                if not isinstance(token, str) or len(token) > 2048 or token in seen:
                    raise ReviewContractError("native review execution listing has an invalid cursor")
                seen.add(token)
            else:
                raise ReviewContractError("native review execution listing exceeds twenty pages")
        execution = review_execution(task, lookup)
        if scheduled.native_execution_id is not None and execution != scheduled.native_execution_id:
            raise ReviewContractError("native review execution changed after admission")
        return ReviewTask(task, execution, lookup, goal)

    def pause_trigger(self, review, scheduled):
        observed = self.trigger(review, scheduled, scheduled.native_trigger_id)
        if observed["status"] == "Active":
            self.client.update_trigger(agentSpaceId=self.space_id, triggerId=scheduled.native_trigger_id,
                                       status="Inactive", clientToken=canonical_digest([scheduled.run_id, "retire"]))
        return self.trigger(review, scheduled, scheduled.native_trigger_id, status="Inactive")

    def retirement_proof(self, scheduled, observed, trigger, goal):
        """Classify scheduled occurrences, never provider delivery retries.

        A dated cron anchors a flexible delivery window of up to 30 minutes.
        AWS may reject disabling it after its anchor minute has passed.
        Keep its actual Active status; exhaustion is an ADP observation, not
        an AWS status or evidence that every possible delivery retry stopped.
        """
        task = observed.native
        execution = review_execution(task, observed.execution_lookup)
        if (not self.linked_task(task, scheduled, observed.trigger_goal)
                or not self.linked_task(task, scheduled, goal)
                or execution != observed.execution_id
                or scheduled.native_task_id not in (None, task["taskId"])
                or scheduled.native_execution_id not in (None, execution)):
            raise ReviewContractError("trigger retirement task or execution changed")
        now = self.clock().astimezone(UTC)
        at = scheduled.scheduled_at.replace(tzinfo=scheduled.scheduled_at.tzinfo or UTC).astimezone(UTC)
        ended = at + timedelta(minutes=1)
        delivery_ended = delivery_window_end(at)
        state = "paused" if trigger["status"] == "Inactive" else None
        if (state is None and trigger["status"] == "Active" and now >= delivery_ended
                and task.get("status") in TERMINAL_STATUS
                and scheduled.native_task_id == task["taskId"] and scheduled.native_execution_id == execution):
            state = "schedule_exhausted"
        if state is None:
            return None
        return {"state": state, "provider_trigger_status": trigger["status"],
                "no_future_scheduled_occurrences": True, "delivery_retries": "not_asserted_absent",
                "scheduled_at": at.isoformat(), "scheduled_minute_ended_at": ended.isoformat(),
                "delivery_window_ends_at": delivery_ended.isoformat(),
                "maximum_flexible_window_seconds": 1800,
                "observed_at": now.isoformat(), "native_task_id": task["taskId"],
                "native_execution_id": execution, "native_task_status": task.get("status")}

    def retire_trigger(self, review, scheduled, observed):
        """Observe retirement without cancelling a still-eligible delivery.

        Passing the cron's anchor minute does not exhaust its flexible window.
        A terminal task inside that window waits for retirement proof; an
        already-running task remains observable under the original deadline.
        """
        trigger = self.trigger(review, scheduled, scheduled.native_trigger_id)
        proof = self.retirement_proof(scheduled, observed, trigger, self.goal(scheduled))
        if proof is None:
            return {"state": "pending", "provider_trigger_status": trigger["status"],
                    "no_future_scheduled_occurrences": False, "delivery_retries": "not_asserted_absent",
                    "delivery_window_ends_at": delivery_window_end(scheduled.scheduled_at).isoformat(),
                    "maximum_flexible_window_seconds": 1800}
        return proof

    def observe_retired_invocation(self, review, scheduled):
        """GET/List-only admission proof for a separately authorized next run.

        Never discover missing retained IDs or pause the old trigger. An
        Inactive trigger alone does not prove its already-created task ended.
        """
        if not all(isinstance(value, str) and value for value in (
                scheduled.native_trigger_id, scheduled.native_task_id, scheduled.native_execution_id)):
            raise ReviewContractError("predecessor lacks retained native identities")
        if self.asset(review) != review.native_asset_ref:
            raise ReviewContractError("predecessor review definition changed")
        observed = self.task(review, scheduled)
        if (observed is None or observed.native.get("status") not in TERMINAL_STATUS
                or observed.native.get("taskId") != scheduled.native_task_id
                or observed.execution_id != scheduled.native_execution_id):
            raise ReviewContractError("predecessor native task is not terminal")
        trigger = self.trigger(review, scheduled, scheduled.native_trigger_id)
        goal = self.goal(scheduled)
        proof = self.retirement_proof(scheduled, observed, trigger, goal)
        if proof is None:
            raise ReviewContractError("predecessor schedule still has future occurrences")
        return json.loads(evidence_bytes({"trigger": trigger, "trigger_goal": goal, "trigger_retirement": proof}))

    def collect(self, review, scheduled, observed):
        task = observed.native
        execution = review_execution(task, observed.execution_lookup)
        trigger = self.trigger(review, scheduled, scheduled.native_trigger_id)
        current_goal = self.goal(scheduled)
        if (task.get("agentSpaceId") != self.space_id or task.get("status") != "COMPLETED"
                or not self.linked_task(task, scheduled, observed.trigger_goal)
                or not self.linked_task(task, scheduled, current_goal) or execution != observed.execution_id
                or scheduled.native_execution_id is not None and execution != scheduled.native_execution_id):
            raise ReviewContractError("native custom review has not completed")
        retirement = self.retirement_proof(scheduled, observed, trigger, current_goal)
        if retirement is None:
            raise ReviewContractError("native custom review trigger has future scheduled occurrences")
        records = pages(self.client.list_journal_records, "records", size_key="limit",
                        agentSpaceId=self.space_id, executionId=execution, order="ASC")
        if any(item.get("agentSpaceId") != self.space_id or item.get("executionId") != execution for item in records):
            raise ReviewContractError("review trajectory contains another execution")
        summaries = pages(self.client.list_recommendations, "recommendations", size_key="limit",
                          agentSpaceId=self.space_id, taskId=task["taskId"])
        recommendations = []
        for summary in summaries:
            identifier, version = summary.get("recommendationId"), summary.get("version")
            if not identifier or type(version) is not int or summary.get("taskId") != task["taskId"]:
                raise ReviewContractError("review recommendation lacks exact native task identity")
            detail = self.client.get_recommendation(agentSpaceId=self.space_id, recommendationId=identifier,
                                                    recommendationVersion=version).get("recommendation") or {}
            if (detail.get("recommendationId") != identifier or detail.get("version") != version
                    or detail.get("taskId") != task["taskId"]):
                raise ReviewContractError("review recommendation readback differs from its task")
            recommendations.append(detail)
        if not recommendations and not any(has_output(item.get("content")) for item in records):
            raise ReviewContractError("native custom review output is not available yet")
        # Collection may span multiple paginated reads. Recheck the complete
        # exact trigger/goal/task/execution chain before publishing evidence.
        final = self.task(review, scheduled)
        if (final is None or final.native.get("status") != "COMPLETED"
                or final.native["taskId"] != task["taskId"] or final.execution_id != execution):
            raise ReviewContractError("native custom review changed during collection")
        observed, task = final, final.native
        trigger = self.trigger(review, scheduled, scheduled.native_trigger_id)
        current_goal = self.goal(scheduled)
        retirement = self.retirement_proof(scheduled, final, trigger, current_goal)
        if retirement is None:
            raise ReviewContractError("native custom review trigger changed during collection")
        result = {"kind": "devops_operational_review", "review_id": review.review_id,
                  "definition_hash": review.definition_hash, "native_asset_ref": review.native_asset_ref,
                  "native_trigger_id": scheduled.native_trigger_id, "task": task,
                  "trigger": trigger, "trigger_goal": current_goal, "trigger_retirement": retirement,
                  "native_execution_id": execution,
                  **({"execution_lookup": observed.execution_lookup} if observed.execution_lookup is not None else {}),
                  "journal_records": records, "operational_recommendations": recommendations,
                  "observed_at": self.clock().astimezone(UTC).isoformat(),
                  "costs": [{"kind": "unknown", "currency": "USD"}]}
        encoded = evidence_bytes(result)
        if len(encoded) > 8 * 1024 * 1024:
            raise ReviewContractError("native custom review evidence exceeds collection bounds")
        return json.loads(encoded)
