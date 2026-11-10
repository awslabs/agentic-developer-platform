from copy import deepcopy
from datetime import UTC, datetime

from gitlab.event_parser import parse_event
from gitlab.handler import _build_sqs_message


def event():
    return {"object_kind": "note", "project": {"id": 5, "path_with_namespace": "tenant/product/repo"},
            "issue": {"iid": 12, "state": "opened"}, "user": {"id": 42},
            "object_attributes": {"id": 31, "note": "@agent-codex-developer implement this", "noteable_type": "Issue",
                                  "action": "create", "created_at": datetime.now(UTC).isoformat()}}


def test_native_event_identity_survives_redelivery_and_is_instance_scoped():
    payload = event()
    def build(instance, value):
        return _build_sqs_message(parse_event(value), instance=instance, payload=value)
    first = build("https://adp.example/gitlab", payload)
    assert first == build("https://adp.example/gitlab", deepcopy(payload))
    assert first["correlation"] != build("https://other.example/gitlab", payload)["correlation"]


def test_issue_open_mentions_work_and_edits_bots_and_partial_names_do_not():
    payload = event()
    assert parse_event(payload).mention_target == "codex-developer"
    for edit in ({"action": "update"}, {"system": True}, {"note": "@agentsmith"}, {"note": "mail@agent-dev.example"}):
        candidate = deepcopy(payload)
        candidate["object_attributes"].update(edit)
        assert not parse_event(candidate).is_actionable
    payload["user"]["bot"] = True
    assert not parse_event(payload).is_actionable
    payload["user"]["bot"] = False
    payload["object_kind"] = "issue"
    payload["object_attributes"].update(action="open", iid=12, description="@agent-codex-developer implement this")
    assert parse_event(payload).is_actionable
    payload["object_attributes"]["action"] = "update"
    assert not parse_event(payload).is_actionable


def test_gitlab_native_utc_timestamp_spelling_is_supported():
    payload = event()
    payload["object_attributes"]["created_at"] = "2026-11-09 21:00:00 UTC"
    value = _build_sqs_message(parse_event(payload), instance="https://adp.example/gitlab", payload=payload)
    assert value["arrived_at"] == "2026-11-09T21:00:00+00:00"


def test_reviewer_mr_note_preserves_the_mr_target_without_enabling_other_personas():
    payload = event()
    payload.pop("issue")
    payload["merge_request"] = {"iid": 8, "state": "opened"}
    payload["object_attributes"].update(noteable_type="MergeRequest", note="@agent-codex-reviewer review this")
    parsed = parse_event(payload)
    assert parsed.is_actionable and parsed.merge_request_iid == 8
    message = _build_sqs_message(parsed, instance="https://adp.example/gitlab", payload=payload)
    assert message["source_ref"]["pr"] == 8
    assert message["source_ref"]["issue"] == 8
    payload["object_attributes"]["note"] = "@agent-codex-developer implement this"
    assert not parse_event(payload).is_actionable
