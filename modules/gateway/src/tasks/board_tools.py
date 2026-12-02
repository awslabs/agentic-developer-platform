"""Reviewed tools for an admitted Task's own artifacts and work-item progress."""

from src.agentauth.task_tool_policy import codex_tool_name

TASK_BOARD_TOOLS = frozenset({"task_artifacts.list", "task_artifacts.read", "task_board.read", "task_board.update"})


def _object(properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def runtime_tools():
    pointer = _object(
        {
            "artifact_id": {"type": "string"},
            "content_sha256": {"type": "string"},
            "pointer": {"type": "string", "description": "RFC 6901 JSON pointer, or empty for the whole artifact."},
        }
    )
    definitions = {
        "task_artifacts.list": (
            "List a page of this Task's attached immutable artifact metadata; follow next_offset until null. "
            "Never returns URLs or other Tasks' artifacts.",
            {"offset": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 32}},
        ),
        "task_artifacts.read": (
            "Read a bounded UTF-8 window from an attached artifact, optionally selecting a JSON value. "
            "Continue at next_offset until null; verify the immutable digest.",
            {
                **pointer["properties"],
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 12288},
            },
        ),
        "task_board.read": (
            "Read this Task's immutable work plan and current durable progress. "
            "Begin at offset 0, follow next_offset until null, and use its references to load evidence.",
            {"offset": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 32}},
        ),
        "task_board.update": (
            "Record a batch of progress updates using the current board revision. Group related items to avoid unnecessary model turns. "
            "This reports agent progress only and never substitutes for independent validation. "
            "Done requires result artifact evidence and completed dependencies.",
            {
                "expected_revision": {"type": "integer", "minimum": 1},
                "updates": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 32,
                    "items": _object(
                        {
                            "item_id": {"type": "string"},
                            "status": {"type": "string", "enum": ["pending", "in_progress", "validating", "done", "blocked"]},
                            "activity": {"type": "string", "minLength": 1, "maxLength": 1000},
                            "evidence_refs": {"type": "array", "maxItems": 8, "items": pointer},
                        }
                    ),
                },
            },
        ),
    }
    return [
        {
            "permission": permission,
            "capability": "artifacts.publish",
            "definition": {
                "type": "function",
                "name": codex_tool_name(permission),
                "description": description,
                "parameters": _object(properties),
                "strict": False,
            },
        }
        for permission, (description, properties) in sorted(definitions.items())
    ]


def admitted_board_tools(task):
    """Input content cannot grant a tool: require the server-validated board too."""
    board = task.get("task_board")
    ref = task.get("input_payload", {}).get("inputs", {}).get("task_board")
    if (
        not isinstance(board, dict)
        or not isinstance(ref, dict)
        or ref.get("version") != 1
        or board.get("artifact_id") != ref.get("artifact_id")
        or board.get("content_sha256") != ref.get("content_sha256")
        or ref.get("artifact_id") not in task.get("artifact_ids", [])
    ):
        return frozenset()
    return TASK_BOARD_TOOLS
