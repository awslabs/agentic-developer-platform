"""Map sealed, selected Jira issue observations without inventing a changelog."""

import hashlib
import json
import re
from datetime import datetime
from urllib.parse import urlsplit

from .source import reference


def instant(value):
    if not isinstance(value, str):
        raise ValueError("source timestamp required")
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("source timestamp requires offset")
    return result


def map_records(records, *, tenant_id, project_id, source_connection_id, scope, observed_at):
    if (not all(isinstance(value, str) and value for value in
                (tenant_id, project_id, source_connection_id, scope, observed_at))
            or not re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*", scope) or len(records) > 100):
        raise ValueError("selected Jira board and bounded batch required")
    instant(observed_at)
    result = []
    seen = set()
    for item, raw in records:
        native = json.loads(raw)
        native_id = item["Key"]["NativeID"]
        fields = native["fields"]
        created, updated = item["CreatedAt"], item["UpdatedAt"]
        url = native.get("self")
        if url is not None:
            parsed = urlsplit(url)
            if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
                raise ValueError("unsafe Jira source URL")
        if (item["Key"]["Kind"] != "issue" or item["Key"]["Scope"] != scope
                or not isinstance(native_id, str) or not re.fullmatch(r"[1-9][0-9]*", native_id)
                or str(native.get("id")) != native_id or str(fields["project"]["id"]) != scope.split(":")[0]
                or item["Native"] != native or item["Revision"] != updated
                or instant(updated) != instant(item["Revision"]) or instant(created) > instant(updated)
                or instant(updated) > instant(observed_at)
                or instant(fields["created"]) != instant(created) or instant(fields["updated"]) != instant(updated)
                or not isinstance(item["Title"], str) or item["Title"] != fields["summary"]
                or not isinstance(item["OriginalStatus"], str)
                or item["OriginalStatus"] != fields["status"]["name"]
                or item["FieldMap"] != "provider-native-v1"
                or not isinstance(item["CommonStatus"], str) or not item["CommonStatus"]
                or native_id in seen):
            raise ValueError("unqualified Jira issue observation")
        seen.add(native_id)
        record = {
            "schema_version": "tracker-snapshot-v1", "mapping_version": "jira-snapshot/1",
            "tenant_id": tenant_id, "project_id": project_id,
            "source_connection_id": source_connection_id, "source_system": "jira",
            "record_type": "tracker_snapshot", "record_id": f"jira:{scope}:issue:{native_id}",
            "record_revision": updated, "source_event_id": f"{native_id}:{updated}",
            "native_id": native_id, "source_scope": scope,
            "jira_project_id": scope.split(":")[0], "jira_board_id": scope.split(":")[1],
            "event_time": updated, "ingested_at": observed_at,
            "created_at": created, "updated_at": updated,
            "title": item["Title"], "status": item["OriginalStatus"],
            "common_status": item["CommonStatus"],
            "history_start": observed_at, "history_coverage": "observations_only",
            "gaps": ["prior_changelog_unavailable", "transition_history_unavailable",
                     "requirements_acceptance_unavailable"],
            "native_sha256": hashlib.sha256(raw).hexdigest(),
        }
        if isinstance(native.get("key"), str) and native["key"]:
            record["native_key"] = native["key"]
        if url:
            record["source_url"] = url
        record["lineage_ref"] = reference(record)
        result.append(record)
    return result
