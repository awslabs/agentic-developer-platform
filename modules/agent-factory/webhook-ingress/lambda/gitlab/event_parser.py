"""GitLab event type detection and payload extraction.

Parses GitLab webhook payloads to detect note events on issues and extract
@-mention patterns for agent dispatch.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

# Pattern to detect @agent mentions in note bodies.
# Matches @agent or @agent-<persona> (e.g. @agent-developer, @agent-reviewer).
MENTION_PATTERN = re.compile(r"(?<![\w@.-])@agent(?:-([a-zA-Z0-9_-]+))?(?![\w.-])")


@dataclass
class ParsedGitLabEvent:
    """Parsed result from a GitLab webhook event."""

    is_actionable: bool
    event_type: str  # "mention" or ""
    project_id: int
    project_path: str
    issue_iid: int | None
    note_id: int | None
    author_username: str
    author_name: str
    body: str
    mention_target: str  # The persona after @agent- (or "agent" if bare @agent)
    reason: str  # Why the event was skipped (empty if actionable)
    merge_request_iid: int | None = None


def parse_event(payload: dict[str, Any]) -> ParsedGitLabEvent:
    """Only new issue mentions; edits and bot echoes never start another run."""
    project = payload.get("project") or {}
    attrs = payload.get("object_attributes") or {}
    user = payload.get("user") or {}
    kind = payload.get("object_kind")
    is_mr_note = kind == "note" and attrs.get("noteable_type") == "MergeRequest"
    issue = attrs if kind == "issue" else (payload.get("merge_request") if is_mr_note else payload.get("issue")) or {}
    body = (attrs.get("description") if kind == "issue" else attrs.get("note")) or ""
    reason = ""
    if kind not in {"note", "issue"}:
        reason = f"unsupported object_kind: {kind}"
    elif kind == "note" and attrs.get("noteable_type") not in {"Issue", "MergeRequest"}:
        reason = f"note on {attrs.get('noteable_type')}, not Issue"
    elif kind == "note" and attrs.get("action", "create") != "create":
        reason = "not a new note"
    elif kind == "issue" and attrs.get("action") != "open":
        reason = "not a newly opened issue"
    elif user.get("bot") or attrs.get("system"):
        reason = "system or bot event"
    elif issue.get("state") == "closed":
        reason = "issue is closed"
    elif not isinstance(body, str):
        reason = "invalid mention body"
    match = MENTION_PATTERN.search(body) if isinstance(body, str) else None
    if not reason and not match:
        reason = "no @agent mention found in note body"
    if not reason and is_mr_note and match and match.group(1) != "codex-reviewer":
        reason = "MR notes require Codex Reviewer, not Issue personas"
    if not reason and (type(issue.get("iid")) is not int or issue["iid"] < 1):
        reason = "missing issue IID"
    return ParsedGitLabEvent(
        is_actionable=not reason, event_type="mention" if not reason else "",
        project_id=project.get("id", 0), project_path=project.get("path_with_namespace", ""),
        issue_iid=issue.get("iid"), note_id=attrs.get("id") if kind == "note" else None,
        author_username=user.get("username", ""), author_name=user.get("name", ""),
        body=body if isinstance(body, str) else "",
        mention_target=(match.group(1) or "agent") if match else "", reason=reason,
        merge_request_iid=issue.get("iid") if is_mr_note else None,
    )
