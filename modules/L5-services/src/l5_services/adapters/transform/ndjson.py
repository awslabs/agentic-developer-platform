"""Bounded frame mediation for the pinned Transform programmatic interface."""

import json
import math
from pathlib import Path, PurePosixPath


class TransformProtocolError(ValueError):
    pass


def source_path(value):
    if (not isinstance(value, str) or not value or "\\" in value or "\x00" in value
            or PurePosixPath(value).is_absolute()
            or any(part in {"", ".", "..", ".git"} for part in value.split("/"))):
        raise TransformProtocolError("Transform file path is outside the source projection")
    return value


class TransformConversation:
    def __init__(self, intent, *, workspace, agent_minutes, max_bytes=8 * 1024 * 1024):
        self.intent = intent
        self.workspace = Path(workspace).resolve(strict=True)
        self.read_paths = {source_path(path) for path in intent["read_paths"]}
        self.write_paths = {source_path(path) for path in intent["write_paths"]}
        self.excluded_paths = {path if path == ".git" else source_path(path) for path in intent["excluded_paths"]}
        self.agent_minutes = agent_minutes
        self.max_bytes = max_bytes
        self.buffer = b""
        self.total_bytes = 0
        self.native_id = None
        self.minutes_used = None
        self.state = "unknown"
        self.finished = False
        self.tool_calls = set()

    def _permission(self, event):
        name, parameters = event.get("name"), event.get("parameters")
        if name not in {"file_read", "file_write", "editor"} or not isinstance(parameters, dict):
            return False
        path = parameters.get("path")
        if not isinstance(path, str) or not path or "\x00" in path or "\\" in path:
            return False
        selected = Path(path)
        if not selected.is_absolute():
            selected = self.workspace / selected
        try:
            relative = selected.relative_to(self.workspace)
            source_path(relative.as_posix())
            current = self.workspace
            for component in relative.parts:
                current = current / component
                if current.is_symlink():
                    return False
            selected.resolve().relative_to(self.workspace)
        except (ValueError, OSError, RuntimeError):
            return False
        key = relative.as_posix()
        if any(key == excluded or key.startswith(excluded + "/") for excluded in self.excluded_paths):
            return False
        if name == "editor" and parameters.get("command") not in {
                "view", "find_line", "str_replace", "insert", "create"}:
            return False
        writes = name == "file_write" or name == "editor" and parameters["command"] not in {"view", "find_line"}
        selected_paths = self.write_paths if writes else self.read_paths | self.write_paths
        return (any(key == allowed or key.startswith(allowed + "/") for allowed in selected_paths)
                and (not writes or not parameters.get("executable", False)))

    def feed(self, chunk):
        if not isinstance(chunk, bytes):
            raise TransformProtocolError("Transform output must be bytes")
        self.total_bytes += len(chunk)
        self.buffer += chunk
        if self.total_bytes > self.max_bytes:
            raise TransformProtocolError("Transform output exceeds its bound")
        replies = []
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            try:
                event = json.loads(line)
            except (ValueError, UnicodeDecodeError) as error:
                raise TransformProtocolError("Malformed Transform frame") from error
            if not isinstance(event, dict) or not isinstance(event.get("type"), str) or self.finished:
                raise TransformProtocolError("Unexpected Transform frame")
            kind = event["type"]
            if kind in {"session_started", "resume_status"}:
                native_id = event.get("conversationId")
                if (not isinstance(native_id, str) or not native_id or len(native_id) > 512
                        or self.native_id is not None and native_id != self.native_id):
                    raise TransformProtocolError("Transform conversation identity changed")
                self.native_id = native_id
                self.state = "running"
            elif kind == "agent_minutes_update":
                used = event.get("used")
                if (type(used) not in {int, float} or not math.isfinite(used)
                        or not 0 <= used <= self.agent_minutes
                        or self.minutes_used is not None and used < self.minutes_used):
                    raise TransformProtocolError("Transform usage exceeds the admitted budget")
                self.minutes_used = used
            elif kind == "tool_permission_required":
                call_id = event.get("toolCallId")
                if (not self.native_id or not isinstance(call_id, str) or not call_id
                        or len(call_id) > 512 or call_id in self.tool_calls):
                    raise TransformProtocolError("Transform tool request identity is invalid")
                self.tool_calls.add(call_id)
                replies.append({"type": "tool_permission_response", "toolCallId": call_id,
                                "decision": "approve" if self._permission(event) else "deny"})
            elif kind == "complete":
                if event.get("status") != "completed" or not self.native_id or self.minutes_used is None:
                    raise TransformProtocolError("Transform completion lacks native identity or usage")
                self.state, self.finished = "completed", True
            elif kind == "input_required":
                self.state, self.finished = "unknown", True
            elif kind == "error":
                self.state, self.finished = "failed", True
            elif kind == "tool_call_start":
                if event.get("trusted") is True and not self._permission(event):
                    raise TransformProtocolError("Transform attempted an unmediated tool outside the file policy")
            elif kind not in {"checkpoint", "text_delta", "tool_call_result", "tool_output_delta",
                              "info", "warn", "transformation_complete"}:
                raise TransformProtocolError("Unrecognized Transform frame")
        return replies

    def readback(self):
        if self.native_id is None:
            return None
        return {"native_id": self.native_id, "attempt_token": self.intent["attempt_token"],
                "input_hash": self.intent["input_hash"], "state": self.state}
