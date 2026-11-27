"""Project retained native delivery facts onto the existing lineage v1 types."""

import json
from datetime import UTC, datetime

from schemas.validate import validate_record

SOURCE = "adp.delivery"


def _envelope(item, ingested_at):
    return {
        "tenant_id": item["tenant_id"],
        "project_id": item["project_id"],
        "source_connection_id": SOURCE,
        "source_system": "adp-engine",
        "source_event_id": item["record_type"] + ":" + item["record_id"],
        "event_time": item["event_time"],
        "ingested_at": ingested_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "schema_version": "1.0",
    }


def _story_id(item):
    return item["node_id"] or item["flow_id"]


def map_item(item, *, ingested_at=None):
    """Return only records supported by the checked-in v1 schemas.

    Do not infer deployment, merge, or test success from a bound PR or a
    completed run. An action without an authoritative receipt remains a gap.
    """
    if not item.get("project_id") or not item.get("tenant_id"):
        raise ValueError("unresolved_project_identity")
    ingested_at = ingested_at or datetime.now(UTC)
    payload = item["payload"]
    kind = item["record_type"]
    record_type = None
    fields = {}
    if kind == "node" and payload.get("node_kind") == "story":
        lineage = payload.get("lineage") or {}
        record_type = "story"
        fields = {"story_id": _story_id(item), "title": payload["title"]}
        for field in ("size", "type", "risk_class", "fixes_story_id"):
            if lineage.get(field) is not None:
                fields[field] = lineage[field]
    elif kind == "run_report":
        record_type = "task"
        fields = {
            "task_id": item["record_id"],
            "story_id": _story_id(item),
            "agent_run_id": item["record_id"],
            "executor_type": "agent",
            "executor_id": payload["persona"],
        }
        if (payload.get("terminal_receipt") or {}).get("outcome"):
            fields["outcome"] = payload["terminal_receipt"]["outcome"]
        if payload.get("task_board_snapshot"):
            fields["transcript_ref"] = "engine-run-report:" + item["record_id"]
    elif kind == "decision" and item.get("node_id"):
        record_type = "task"
        fields = {
            "task_id": "decision:" + item["record_id"],
            "story_id": _story_id(item),
            "executor_type": payload["actor_kind"],
            "outcome": payload["decision_kind"],
        }
    elif kind == "pr_binding":
        record_type = "commit_pr"
        fields = {
            "story_id": _story_id(item),
            "pr_id": payload["provider_pr_node_id"],
            "commit_sha": payload["head_sha"],
        }
        if payload.get("run_id"):
            fields["task_id"] = payload["run_id"]
    elif kind == "action":
        detail = payload.get("detail") or {}
        if payload.get("action_kind") == "deployment_verification":
            receipt = detail.get("deployment_receipt") or {}
            targets = receipt.get("targets") or []
            target_fields = ("provider", "account_id", "region", "resource_kind", "resource_id")
            if (
                receipt.get("delivery_complete") is True
                and receipt.get("docs_only") is False
                and receipt.get("operation_key")
                and targets
                and all(target.get(field) for target in targets for field in target_fields)
            ):
                identities = sorted({tuple(target[field] for field in target_fields) for target in targets})
                record_type = "deployment"
                fields = {
                    "story_ids": [_story_id(item)],
                    "deployment_id": receipt["operation_key"],
                    "environment": json.dumps(
                        [dict(zip(target_fields, identity)) for identity in identities],
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    "result": "success",
                }
        elif payload.get("action_kind") == "deployment" and all(
            detail.get(key) for key in ("deployment_id", "environment", "result")
        ):
            record_type = "deployment"
            fields = {
                "story_ids": [_story_id(item)],
                "deployment_id": detail["deployment_id"],
                "environment": detail["environment"],
                "result": detail["result"],
            }
        elif payload.get("action_kind") == "test_run" and all(
            detail.get(key)
            for key in ("test_run_id", "test_id", "commit_sha", "build_id")
        ):
            record_type = "test_run"
            fields = {
                key: detail[key]
                for key in ("test_run_id", "test_id", "commit_sha", "build_id")
            }
            for key in (
                "result",
                "environment",
                "report_ref",
                "retry_index",
                "initial_result",
                "duration_ms",
            ):
                if detail.get(key) is not None:
                    fields[key] = detail[key]
    if record_type is None:
        return None
    record = {**_envelope(item, ingested_at), **fields}
    errors = list(validate_record(record, record_type))
    if errors:
        raise ValueError("invalid_lineage_record: " + errors[0].message)
    return record_type, record
