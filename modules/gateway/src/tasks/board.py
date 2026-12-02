"""Immutable Task work plans and bounded, agent-reported progress.

The board describes work, never authority. Completion still goes through the
persona's independent completion service and the ordinary Task finalizer.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.tasks.records import canonical_json

MAX_BOARD_BYTES = 32768
MAX_BOARD_SNAPSHOT_BYTES = 65536
MAX_ARTIFACT_READ_BYTES = 12288
ARTIFACT_PATTERN = r"^art_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
ItemId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}$")]
Criterion = Annotated[str, Field(min_length=1, max_length=1000)]
Status = Literal["pending", "in_progress", "validating", "done", "blocked"]


def report_data(payload):
    """Bind a rejected command without repairing or dropping malformed values.

    Mirror only BoardUpdate's optional defaults. This also works before schema
    validation, so a malformed command can receive an exact no-effect receipt.
    """
    data = copy.deepcopy(payload)
    if isinstance(data, dict) and isinstance(data.get("updates"), list):
        for change in data["updates"]:
            if isinstance(change, dict):
                refs = change.setdefault("evidence_refs", [])
                if isinstance(refs, list):
                    for ref in refs:
                        if isinstance(ref, dict):
                            ref.setdefault("pointer", "")
    return data


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ArtifactPointer(Closed):
    artifact_id: Annotated[str, Field(pattern=ARTIFACT_PATTERN)]
    content_sha256: Digest
    pointer: Annotated[str, Field(max_length=1024)] = ""

    @model_validator(mode="after")
    def valid_pointer(self):
        pointer_tokens(self.pointer)
        return self


class BoardReference(Closed):
    artifact_id: Annotated[str, Field(pattern=ARTIFACT_PATTERN)]
    version: Literal[1]
    content_sha256: Digest

    @model_validator(mode="before")
    @classmethod
    def strict_version(cls, value):
        if isinstance(value, dict) and type(value.get("version")) is not int:
            raise ValueError("board artifact version must be an integer")
        return value


class BoardItem(Closed):
    id: ItemId
    title: Annotated[str, Field(min_length=1, max_length=200)]
    description: Annotated[str, Field(max_length=4000)] = ""
    dependencies: Annotated[list[ItemId], Field(max_length=31)] = Field(default_factory=list)
    input_refs: Annotated[list[ArtifactPointer], Field(max_length=16)] = Field(default_factory=list)
    acceptance_criteria: Annotated[list[Criterion], Field(min_length=1, max_length=10)]


class BoardDefinition(Closed):
    schema_version: Literal["1.0"]
    kind: Literal["task_board"]
    title: Annotated[str, Field(min_length=1, max_length=200)]
    acceptance_criteria: Annotated[list[Criterion], Field(max_length=10)] = Field(default_factory=list)
    items: Annotated[list[BoardItem], Field(min_length=1, max_length=32)]

    @model_validator(mode="after")
    def dependency_graph(self):
        index = {item.id: item for item in self.items}
        if len(index) != len(self.items):
            raise ValueError("duplicate board item")
        visiting, visited = set(), set()

        def visit(item_id):
            if item_id in visiting:
                raise ValueError("board dependency cycle")
            if item_id in visited:
                return
            visiting.add(item_id)
            deps = index[item_id].dependencies
            if len(set(deps)) != len(deps) or any(dep not in index for dep in deps):
                raise ValueError("invalid board dependency")
            for dep in deps:
                visit(dep)
            visiting.remove(item_id)
            visited.add(item_id)

        for item_id in index:
            visit(item_id)
        return self


class BoardItemUpdate(Closed):
    item_id: ItemId
    status: Status
    activity: Annotated[str, Field(min_length=1, max_length=1000)]
    evidence_refs: Annotated[list[ArtifactPointer], Field(max_length=8)] = Field(default_factory=list)


class SingleBoardUpdate(BoardItemUpdate):
    expected_revision: Annotated[int, Field(ge=1)]


class BoardUpdate(Closed):
    expected_revision: Annotated[int, Field(ge=1)]
    updates: Annotated[list[BoardItemUpdate], Field(min_length=1, max_length=32)]

    @model_validator(mode="after")
    def unique_items(self):
        if len({item.item_id for item in self.updates}) != len(self.updates):
            raise ValueError("a batch may update each item once")
        return self


class BoardProgressItem(BoardItem):
    status: Status
    activity: Annotated[str, Field(max_length=1000)]
    evidence_refs: Annotated[list[ArtifactPointer], Field(max_length=8)]
    updated_at: str


class BoardSnapshot(Closed):
    schema_version: Literal["1.0"]
    artifact_id: Annotated[str, Field(pattern=ARTIFACT_PATTERN)]
    content_sha256: Digest
    revision: Annotated[int, Field(ge=1)]
    title: Annotated[str, Field(min_length=1, max_length=200)]
    acceptance_criteria: Annotated[list[Criterion], Field(max_length=10)]
    items: Annotated[list[BoardProgressItem], Field(min_length=1, max_length=32)]


def pointer_tokens(pointer):
    if not isinstance(pointer, str) or (pointer and not pointer.startswith("/")) or re.search(r"~(?![01])", pointer):
        raise ValueError("invalid JSON pointer")
    return [] if pointer == "" else [part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/")]


def selected_bytes(content: bytes, content_type: str, pointer: str) -> bytes:
    tokens = pointer_tokens(pointer)
    if not pointer:
        return content
    if content_type != "application/json":
        raise ValueError("JSON pointer requires a JSON artifact")
    value = json.loads(content)
    for token in tokens:
        if isinstance(value, dict) and token in value:
            value = value[token]
        elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", token) and int(token) < len(value):
            value = value[int(token)]
        else:
            raise ValueError("JSON pointer not found")
    return value.encode("utf-8") if isinstance(value, str) else canonical_json(value)


def artifact_window(content: bytes, *, content_type: str, pointer: str, offset: int, limit: int) -> dict:
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= MAX_ARTIFACT_READ_BYTES:
        raise ValueError("invalid artifact read bounds")
    selected = selected_bytes(content, content_type, pointer)
    if offset > len(selected):
        raise ValueError("artifact read offset exceeds selection")
    end = min(offset + limit, len(selected))
    # Offsets refer to UTF-8 bytes. Never split a code point or silently skip it.
    while end > offset:
        try:
            text = selected[offset:end].decode("utf-8")
            break
        except UnicodeDecodeError as exc:
            if exc.reason != "unexpected end of data":
                raise ValueError("artifact offset is not a UTF-8 boundary") from None
            end -= 1
    else:
        if offset != len(selected):
            raise ValueError("artifact limit cannot fit the next UTF-8 character")
        text = ""
    # Control characters expand in JSON. Page by the encoded tool payload too,
    # while returning the exact next UTF-8 byte offset for the unread suffix.
    while len(canonical_json({"content": text})) > 20480:
        text = text[: len(text) // 2]
        end = offset + len(text.encode("utf-8"))
    return {
        "pointer": pointer,
        "selected_sha256": hashlib.sha256(selected).hexdigest(),
        "selected_byte_length": len(selected),
        "offset": offset,
        "next_offset": end if end < len(selected) else None,
        "content": text,
    }


def prepare_board(*, pointer: dict, content: bytes, artifacts: list[dict], timestamp: str) -> dict:
    ref = BoardReference.model_validate(pointer)
    index = {artifact["artifact_id"]: artifact for artifact in artifacts}
    bound = index.get(ref.artifact_id, {})
    if any(bound.get(key) != getattr(ref, key) for key in ("version", "content_sha256")) or bound.get("content_type") != "application/json":
        raise ValueError("board must reference an attached JSON artifact")
    if len(content) > MAX_BOARD_BYTES or hashlib.sha256(content).hexdigest() != ref.content_sha256:
        raise ValueError("board bytes do not match their bounded immutable reference")
    definition = BoardDefinition.model_validate_json(content)
    if len(canonical_json(definition.model_dump(exclude={"items"}))) > 8192 or any(
        len(canonical_json(item.model_dump())) > 8192 for item in definition.items
    ):
        raise ValueError("board header or item exceeds the incremental read limit")
    for item in definition.items:
        for evidence in item.input_refs:
            if index.get(evidence.artifact_id, {}).get("content_sha256") != evidence.content_sha256:
                raise ValueError("board evidence must reference an attached immutable artifact")
    return {
        "schema_version": "1.0",
        "artifact_id": ref.artifact_id,
        "content_sha256": ref.content_sha256,
        "revision": 1,
        "title": definition.title,
        "acceptance_criteria": definition.acceptance_criteria,
        "items": [
            {**item.model_dump(), "status": "pending", "activity": "", "evidence_refs": [], "updated_at": timestamp} for item in definition.items
        ],
    }


def apply_update(board: dict, update: dict, *, timestamp: str, evidence_is_attached) -> tuple[dict, dict]:
    """Validate item progress independently of persona completion authority."""
    command = SingleBoardUpdate.model_validate(update)
    if board["revision"] != command.expected_revision:
        raise ValueError("board revision changed; read the board before updating")
    result = copy.deepcopy(board)
    index = {item["id"]: item for item in result["items"]}
    item = index.get(command.item_id)
    if item is None:
        raise ValueError("board item was not admitted")
    if command.status != item["status"]:
        allowed = {
            "pending": {"in_progress", "blocked"},
            "in_progress": {"validating", "blocked"},
            "validating": {"done", "in_progress", "blocked"},
            "done": {"in_progress", "blocked"},
            "blocked": {"in_progress"},
        }
        if command.status not in allowed[item["status"]]:
            raise ValueError("invalid board item transition")
    if command.status in {"in_progress", "validating", "done"} and any(index[dep]["status"] != "done" for dep in item["dependencies"]):
        raise ValueError("board dependencies are incomplete")
    if (
        item["status"] == "done"
        and command.status != "done"
        and any(command.item_id in other["dependencies"] and other["status"] in {"in_progress", "validating", "done"} for other in result["items"])
    ):
        raise ValueError("dependent items must be blocked before reopening their prerequisite")
    if command.status == "done" and not command.evidence_refs:
        raise ValueError("done items require result artifact evidence")
    for ref in command.evidence_refs:
        if not evidence_is_attached(ref.model_dump(), result_only=command.status == "done"):
            raise ValueError("board evidence is not an attached immutable artifact")
    item.update(
        status=command.status, activity=command.activity, evidence_refs=[ref.model_dump() for ref in command.evidence_refs], updated_at=timestamp
    )
    result["revision"] += 1
    if len(canonical_json(item)) > 12288 or len(canonical_json(result)) > MAX_BOARD_SNAPSHOT_BYTES:
        raise ValueError("board progress exceeds its fixed snapshot limit")
    return result, {"board_revision": result["revision"], "board_item": item}


def apply_updates(board: dict, update: dict, *, timestamp: str, evidence_is_attached) -> tuple[dict, dict]:
    command = BoardUpdate.model_validate(update)
    if len(canonical_json(command.model_dump())) > 16384:
        raise ValueError("board batch exceeds its fixed input limit")
    if board["revision"] != command.expected_revision:
        raise ValueError("board revision changed; read the board before updating")
    result = board
    items = []
    for change in command.updates:
        result, event = apply_update(
            result, {**change.model_dump(), "expected_revision": result["revision"]}, timestamp=timestamp, evidence_is_attached=evidence_is_attached
        )
        items.append(event["board_item"])
    # Intermediate reductions are private. All changes become visible under one
    # CAS and one revision, or none do when any item/dependency/evidence fails.
    result["revision"] = board["revision"] + 1
    event = {"board_revision": result["revision"], "board_items": items}
    if len(canonical_json(event)) > 64000:
        raise ValueError("board batch exceeds its fixed event limit")
    return result, event


def board_page(board: dict, *, offset: int, limit: int) -> dict:
    if type(offset) is not int or not 0 <= offset <= len(board["items"]) or type(limit) is not int or not 1 <= limit <= 32:
        raise ValueError("invalid board page bounds")
    result = {key: value for key, value in board.items() if key != "items"}
    result.update(items=[], offset=offset, next_offset=None)
    for item in board["items"][offset : offset + limit]:
        candidate = {**result, "items": [*result["items"], item]}
        if len(canonical_json(candidate)) > 21504:
            if not result["items"]:
                raise ValueError("board item exceeds the incremental read limit")
            break
        result["items"].append(item)
    next_offset = offset + len(result["items"])
    result["next_offset"] = next_offset if next_offset < len(board["items"]) else None
    return result


def require_board_completion(task: dict) -> None:
    board = task.get("task_board")
    if not board:
        return
    states = {item["status"] for item in board["items"]}
    allowed = {"done"} if task["persona"] == "agent-task-gpt-developer" else {"done", "blocked"}
    if not states.issubset(allowed):
        raise ValueError("Task board contains unfinished work")
