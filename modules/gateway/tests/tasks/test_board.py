"""Work plans are immutable content; item progress does not grant authority."""

import copy
import hashlib
import json

import pytest

from src.tasks.board import (
    BoardDefinition,
    apply_update,
    apply_updates,
    artifact_window,
    board_page,
    prepare_board,
    require_board_completion,
    selected_bytes,
)
from src.tasks.records import canonical_json

ARTIFACT = "art_10000000-0000-4000-8000-000000000001"
OTHER = "art_10000000-0000-4000-8000-000000000002"
NOW = "2026-11-13T10:00:00Z"


def definition():
    return {
        "schema_version": "1.0",
        "kind": "task_board",
        "title": "Generic work",
        "items": [
            {"id": "first", "title": "First item", "acceptance_criteria": ["Evidence is recorded"]},
            {"id": "second", "title": "Dependent item", "dependencies": ["first"], "acceptance_criteria": ["Combined checks pass"]},
        ],
    }


def initial(value=None):
    content = canonical_json(value or definition())
    pointer = {"artifact_id": ARTIFACT, "version": 1, "content_sha256": hashlib.sha256(content).hexdigest()}
    return prepare_board(pointer=pointer, content=content, artifacts=[{**pointer, "content_type": "application/json"}], timestamp=NOW)


def update(board, item="first", status="in_progress", evidence=None, **overrides):
    command = {
        "expected_revision": board["revision"],
        "item_id": item,
        "status": status,
        "activity": "Observed activity",
        "evidence_refs": evidence or [],
        **overrides,
    }
    return apply_update(board, command, timestamp=NOW, evidence_is_attached=lambda ref, **kwargs: ref["artifact_id"] == OTHER)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b["items"].append(copy.deepcopy(b["items"][0])),
        lambda b: b["items"][0].update(dependencies=["missing"]),
        lambda b: b["items"][0].update(dependencies=["second"]),
        lambda b: b["items"][0].update(status="done"),
        lambda b: b.update(permissions=["aws.admin"]),
    ],
)
def test_definition_rejects_cycles_unknown_items_progress_and_authority(mutate):
    board = definition()
    mutate(board)
    with pytest.raises(ValueError):
        BoardDefinition.model_validate(board)


def test_definition_is_not_mutated_and_progress_remains_separate():
    board = initial()
    original = copy.deepcopy(board)
    result, event = update(board)
    assert board == original
    assert result["revision"] == 2
    assert result["items"][0]["status"] == "in_progress"
    assert event == {"board_revision": 2, "board_item": result["items"][0]}
    assert result["content_sha256"] == original["content_sha256"]


def test_no_unadmitted_item_stale_revision_or_shortcut_completion():
    board = initial()
    for override in ({"item_id": "invented"}, {"expected_revision": 7}, {"status": "done"}, {"item_id": "second"}):
        with pytest.raises(ValueError):
            update(board, **override)
    assert board["revision"] == 1


def test_done_needs_bound_result_evidence_and_does_not_complete_task():
    board, _ = update(initial())
    board, _ = update(board, status="validating")
    with pytest.raises(ValueError, match="result artifact"):
        update(board, status="done")
    with pytest.raises(ValueError, match="attached"):
        update(board, status="done", evidence=[{"artifact_id": ARTIFACT, "content_sha256": "a" * 64}])
    board, _ = update(board, status="done", evidence=[{"artifact_id": OTHER, "content_sha256": "a" * 64}])
    with pytest.raises(ValueError, match="unfinished"):
        require_board_completion({"persona": "agent-task-gpt-developer", "task_board": board})
    board, _ = update(board, item="second")
    with pytest.raises(ValueError, match="dependent"):
        update(board, status="in_progress")


def test_blocked_report_is_honest_but_developer_cannot_claim_complete():
    board, _ = update(initial(), status="blocked")
    board, _ = update(board, item="second", status="blocked")
    require_board_completion({"persona": "agent-task-gpt-architect", "task_board": board})
    with pytest.raises(ValueError):
        require_board_completion({"persona": "agent-task-gpt-developer", "task_board": board})


def test_board_reference_and_all_input_references_are_digest_bound():
    value = definition()
    value["items"][0]["input_refs"] = [{"artifact_id": OTHER, "content_sha256": "b" * 64, "pointer": "/items/0"}]
    with pytest.raises(ValueError, match="attached"):
        initial(value)
    content = canonical_json(definition())
    ref = {"artifact_id": ARTIFACT, "version": 1, "content_sha256": "a" * 64}
    with pytest.raises(ValueError, match="immutable"):
        prepare_board(pointer=ref, content=content, artifacts=[{**ref, "content_type": "application/json"}], timestamp=NOW)
    with pytest.raises(ValueError):
        prepare_board(pointer={**ref, "version": True}, content=content, artifacts=[], timestamp=NOW)


def test_json_selection_pages_unicode_without_splitting_or_skipping_bytes():
    content = json.dumps({"a/b": {"~": "first 🌏 second"}}).encode()
    expected = "first 🌏 second".encode()
    assert selected_bytes(content, "application/json", "/a~1b/~0") == expected
    pieces, offset = [], 0
    while True:
        part = artifact_window(content, content_type="application/json", pointer="/a~1b/~0", offset=offset, limit=7)
        pieces.append(part["content"])
        assert part["selected_sha256"] == hashlib.sha256(expected).hexdigest()
        if part["next_offset"] is None:
            break
        offset = part["next_offset"]
    assert "".join(pieces).encode() == expected
    with pytest.raises(ValueError, match="boundary"):
        artifact_window(content, content_type="application/json", pointer="/a~1b/~0", offset=7, limit=7)


@pytest.mark.parametrize("pointer", ["/missing", "/items/01", "/items/-", "bad", "/bad~2"])
def test_pointer_never_falls_back_to_entire_sensitive_document(pointer):
    with pytest.raises(ValueError):
        selected_bytes(b'{"items":["allowed"]}', "application/json", pointer)


def test_board_pages_keep_whole_items_and_authoritative_revision():
    board = initial()
    first = board_page(board, offset=0, limit=1)
    second = board_page(board, offset=first["next_offset"], limit=1)
    assert first["revision"] == second["revision"] == 1
    assert first["items"] + second["items"] == board["items"]
    assert second["next_offset"] is None


def test_board_read_and_snapshot_remain_bounded_with_many_items():
    value = definition()
    value["items"] = [{"id": f"item-{n}", "title": "Item", "description": "x" * 600, "acceptance_criteria": ["Observed result"]} for n in range(32)]
    board = initial(value)
    page = board_page(board, offset=0, limit=32)
    assert len(canonical_json(page)) <= 21504
    all_items = page["items"]
    while page["next_offset"] is not None:
        page = board_page(board, offset=page["next_offset"], limit=32)
        all_items += page["items"]
    assert all_items == board["items"]


def test_seven_work_items_use_three_atomic_progress_calls_not_twenty_one():
    value = definition()
    value["items"] = [{"id": f"finding-{n}", "title": "Finding", "acceptance_criteria": ["Validated evidence"]} for n in range(7)]
    board = initial(value)
    for state in ("in_progress", "validating", "done"):
        evidence = [{"artifact_id": OTHER, "content_sha256": "c" * 64}] if state == "done" else []
        command = {
            "expected_revision": board["revision"],
            "updates": [
                {"item_id": item["id"], "status": state, "activity": "Processing related work", "evidence_refs": evidence} for item in board["items"]
            ],
        }
        board, event = apply_updates(board, command, timestamp=NOW, evidence_is_attached=lambda *args, **kwargs: True)
        assert len(event["board_items"]) == 7
    assert board["revision"] == 4
    require_board_completion({"persona": "agent-task-gpt-developer", "task_board": board})


def test_batch_failure_leaves_every_item_and_revision_unchanged():
    board = initial()
    before = copy.deepcopy(board)
    command = {
        "expected_revision": 1,
        "updates": [
            {"item_id": "first", "status": "in_progress", "activity": "Starting"},
            {"item_id": "second", "status": "in_progress", "activity": "Premature dependency start"},
        ],
    }
    with pytest.raises(ValueError, match="dependencies"):
        apply_updates(board, command, timestamp=NOW, evidence_is_attached=lambda *args, **kwargs: True)
    assert board == before
    command["updates"][1]["item_id"] = "first"
    with pytest.raises(ValueError, match="once"):
        apply_updates(board, command, timestamp=NOW, evidence_is_attached=lambda *args, **kwargs: True)
