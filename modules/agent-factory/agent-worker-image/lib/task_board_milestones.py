"""Require explicit work-item reporting before admitted repository operations.

This is a progress obligation, not completion or tool authority. It never chooses
items for the agent or changes their states. Ordinary tool authorization,
independent validation and publication checks still run separately.
"""

from __future__ import annotations

import re

from lib.task_run_client import TaskRunClientError

_MILESTONES = {
    "repository.write": "in_progress",
    "repository.commit": "in_progress",
    "validation.run": "validating",
}
_STATUSES = {"pending", "in_progress", "validating", "done", "blocked"}
_ARTIFACT = r"art_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"


def board_milestone_correction(client, *, attempt, tool):
    """Return a bounded no-effect correction, or allow the normal tool path.

    Only the gateway's current, own-Task snapshot and admitted artifact reference
    select this behavior. Model tool arguments cannot opt in, out, or name a board.
    """
    required = _MILESTONES.get(tool)
    if required is None:
        return None
    response = client.tool_authorize({"schema_version": "1.0", "attempt": attempt, "tool": tool})
    identity = {**attempt["run"], "runtime_attempt_id": attempt["runtime_attempt_id"]}
    task = response.get("task", {})
    if (response.get("schema_version") != "1.0"
            or any(response.get("identity", {}).get(key) != value for key, value in identity.items())
            or any(task.get(key) != value for key, value in identity.items())
            or tool not in task.get("tool_grants", [])):
        raise TaskRunClientError("Task board milestone authority differs")
    payload = task.get("input_payload", {})
    reference = payload.get("inputs", {}).get("task_board")
    if reference is None:
        return None
    if (not isinstance(reference, dict) or set(reference) != {"artifact_id", "version", "content_sha256"}
            or type(reference["version"]) is not int or reference["version"] != 1
            or not re.fullmatch(_ARTIFACT, str(reference["artifact_id"]))
            or not re.fullmatch(r"[a-f0-9]{64}", str(reference["content_sha256"]))
            or reference["artifact_id"] not in payload.get("artifact_ids", [])
            or not {"task_board.read", "task_board.update"}.issubset(task.get("tool_grants", []))):
        raise TaskRunClientError("Task board milestone binding unavailable")
    offset, revision, items = 0, None, {}
    while True:
        response = client.artifact({"schema_version": "1.0", "operation": "board_read",
                                   "run": attempt["run"], "offset": offset, "limit": 32})
        page = response.get("task_board", {})
        current = page.get("revision")
        if (response.get("schema_version") != "1.0" or response.get("operation") != "board_read"
                or response.get("run") != attempt["run"] or page.get("schema_version") != "1.0"
                or page.get("artifact_id") != reference["artifact_id"]
                or page.get("content_sha256") != reference["content_sha256"]
                or type(current) is not int or current < 1 or revision is not None and revision != current
                or page.get("offset") != offset or not isinstance(page.get("items"), list) or not page["items"]):
            raise TaskRunClientError("Task board milestone snapshot differs")
        revision = current
        for item in page["items"]:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]
                    or item["id"] in items or item.get("status") not in _STATUSES):
                raise TaskRunClientError("Task board milestone items invalid")
            items[item["id"]] = item["status"]
        if len(items) > 32:
            raise TaskRunClientError("Task board milestone snapshot exceeds bound")
        next_offset = page.get("next_offset", "missing")
        if next_offset is None:
            break
        if type(next_offset) is not int or next_offset != len(items) or next_offset <= offset:
            raise TaskRunClientError("Task board milestone pagination differs")
        offset = next_offset
    if required in items.values():
        return None
    return {
        "schema_version": "1.0", "status": "blocked", "code": "task_board_update_required",
        "tool": tool, "operation_started": False, "board_revision": revision, "required_status": required,
        "message": f"No {tool} operation ran. Use task_board.update to report the relevant work items as {required} "
                   "with their observed activity before requesting this operation again. Follow the board transition "
                   "and dependency rules; batch related items. Do not claim completion or invent evidence.",
    }
