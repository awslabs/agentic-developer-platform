"""Map sealed native story observations into additive admission-v2 records."""

import base64
import hashlib
import json
from datetime import datetime

from .source import reference


KINDS = {"story_issue", "story_event", "story_review", "story_merge", "story_note"}
GAPS = {"earlier_body_unavailable", "reviewed_commit_unavailable",
        "merge_commit_unavailable", "approval_history_unavailable", "event_time_unavailable"}


def map_records(records, *, tenant_id, project_id, source_connection_id,
                source_system, scope, observed_at):
    """Accept decoded Go records from a sealed current-scope batch, not provider URLs."""
    if (source_system not in ("github", "gitlab") or not all(
            isinstance(value, str) and value for value in
            (tenant_id, project_id, source_connection_id, scope, observed_at)) or
            not scope.isdecimal() or scope[0] == "0" or len(records) > 100):
        raise ValueError("selected source and bounded batch required")
    result = []
    seen = set()
    for item in records:
        story = item["Story"]
        kind, native_id, revision = item["Kind"], item["ID"], item["Revision"]
        gaps = story["Gaps"] or []
        if (kind not in KINDS or source_system == "github" and kind == "story_note"
                or source_system == "gitlab" and kind == "story_review"
                or not isinstance(native_id, str) or not native_id.isdecimal()
                or native_id.startswith("0") or not isinstance(revision, str) or not revision
                or story["SourceID"] != scope or story["NativeID"] != native_id
                or story["HistoricalMembership"] != "unknown"
                or story["RevisionKind"] not in ("provider_updated_at", "observation")
                or not isinstance(gaps, list) or not set(gaps) <= GAPS):
            raise ValueError("unqualified native story observation")
        parent = story["ParentID"]
        if kind != "story_issue" and (not isinstance(parent, str) or not parent.isdecimal()
                                      or parent.startswith("0")) or kind == "story_issue" and parent:
            raise ValueError("unqualified native parent")
        raw = base64.b64decode(item["Raw"], validate=True)
        native = json.loads(raw)
        if not isinstance(native, dict) or str(native.get("id")) != native_id:
            raise ValueError("native identity differs from decoded observation")
        identity = (kind, native_id, revision)
        if identity in seen:
            raise ValueError("duplicate native revision")
        seen.add(identity)
        event_time = item.get("Updated") or item.get("Created") or item.get("Merged") or observed_at
        for instant in (event_time, observed_at):
            if not isinstance(instant, str) or datetime.fromisoformat(instant.replace("Z", "+00:00")).tzinfo is None:
                raise ValueError("timestamp must include an offset")
        record = {
            "tenant_id": tenant_id, "project_id": project_id,
            "source_connection_id": source_connection_id, "source_system": source_system,
            "record_type": kind, "record_id": f"{source_system}:{scope}:{kind}:{native_id}",
            "record_revision": revision, "mapping_version": "story-history/1",
            "source_event_id": f"{native_id}:{revision}", "event_time": event_time,
            "ingested_at": observed_at, "native_id": native_id,
            "native_number": story["NativeNumber"], "source_scope": scope,
            "native_sha256": hashlib.sha256(raw).hexdigest(),
            "revision_kind": story["RevisionKind"],
            "historical_membership": story["HistoricalMembership"],
            "state": item["Status"], "title": item["Title"],
            "created_at": item.get("Created"), "updated_at": item.get("Updated"),
            "merged_at": item.get("Merged"), "reviewed_sha": story["ReviewedSHA"],
            "head_sha": story["HeadSHA"], "merge_sha": story["MergeSHA"],
            "gaps": gaps, "private": item["Private"],
        }
        if parent:
            record["parent_native_id"] = parent
        record["lineage_ref"] = reference(record)
        result.append(record)
    return result
