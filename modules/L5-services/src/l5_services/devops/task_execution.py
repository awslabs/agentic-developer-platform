"""Resolve documented native backlog-task execution identity for release reviews."""

import re


def review_execution(task, lookup=None):
    """Resolve the task's execution without inventing a field in its readback.

    AWS's sample uses ListExecutions(taskId); GetBacklogTask.executionId is
    optional. A complete, exact singleton is required when that field is absent.
    Multiple executions need explicit qualification, never first/latest wins.
    agentSubTask is a descriptive string, not a child-execution Boolean. The
    documented parentExecutionId identifies child executions. An absent subtask
    label cannot establish or invalidate the exact task/execution relationship.
    """
    execution = task.get("executionId")
    if execution not in (None, ""):
        if (not isinstance(execution, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", execution)
                or lookup is not None):
            raise ValueError("review_execution_unverified")
        return execution
    if (not isinstance(lookup, dict) or set(lookup) != {"agent_space_id", "task_id", "pages"}
            or lookup["agent_space_id"] != task.get("agentSpaceId") or lookup["task_id"] != task.get("taskId")
            or not isinstance(lookup["pages"], list) or not 1 <= len(lookup["pages"]) <= 20):
        raise ValueError("review_execution_unverified")
    rows, seen = [], set()
    for index, page in enumerate(lookup["pages"]):
        if not isinstance(page, dict) or not isinstance(page.get("executions"), list) or len(page["executions"]) > 100:
            raise ValueError("review_execution_unverified")
        rows.extend(page["executions"])
        token = page.get("nextToken")
        if token is not None and (not isinstance(token, str) or not 1 <= len(token) <= 2048):
            raise ValueError("review_execution_unverified")
        if index == len(lookup["pages"]) - 1:
            if token:
                raise ValueError("review_execution_unverified")
        elif token is None or token in seen:
            raise ValueError("review_execution_unverified")
        seen.add(token)
    if len(rows) != 1:
        raise ValueError("review_execution_unverified")
    row = rows[0]
    if (not isinstance(row, dict) or row.get("agentSpaceId") != task.get("agentSpaceId")
            or "agentSubTask" in row and not isinstance(row["agentSubTask"], str)
            or "parentExecutionId" in row and (not isinstance(row["parentExecutionId"], str) or row["parentExecutionId"])
            or not isinstance(row.get("executionId"), str)
            or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", row["executionId"])):
        raise ValueError("review_execution_unverified")
    return row["executionId"]

