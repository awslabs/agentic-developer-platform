"""Project the retained Gateway export without changing lineage v1 records."""

import hashlib
import json
import re

KINDS = {"node", "run_report", "pr_binding", "action", "decision"}
NON_PROJECTED_KINDS = {"flow", "execution"}


def normalize(document, *, tenant_id, project_id, source_connection_id):
    if (source_connection_id != "adp.delivery" or document.get("schema_version") != "lineage-source-v1"
            or document.get("tenant_id") != tenant_id or document.get("project_id") != project_id
            or not isinstance(document.get("items"), list) or len(document["items"]) > 500
            or type(document.get("complete")) is not bool
            or (document["complete"] and document.get("next_cursor") is not None)
            or (not document["complete"] and not document.get("next_cursor"))
            or not isinstance(document.get("high_watermark"), str)):
        raise ValueError("invalid native lineage page")
    records = []
    for item in document["items"]:
        if (item.get("record_type") not in KINDS | NON_PROJECTED_KINDS or item.get("tenant_id") != tenant_id
                or item.get("project_id") != project_id or item.get("product_id") != document.get("product_id")
                or not all(isinstance(item.get(key), str) and item[key]
                           for key in ("record_id", "event_time", "flow_id"))
                or not isinstance(item.get("payload"), dict)):
            raise ValueError("native lineage item outside selected scope")
        if item["record_type"] in NON_PROJECTED_KINDS:
            continue
        if item["record_type"] == "node" and item["payload"].get("node_kind") != "story":
            continue
        payload = item["payload"]
        if item["record_type"] == "node":
            connection = payload.get("repository_connection") or {}
            if (not isinstance(connection, dict) or connection.get("provider") not in ("github", "gitlab")
                    or type(payload.get("provider_repository_id")) is not int
                    or payload["provider_repository_id"] < 1
                    or not re.fullmatch(r"[1-9][0-9]*", str(payload.get("issue_ref", "")))):
                raise ValueError("native story lacks qualified issue identity")
            if connection.get("provider") == "gitlab" and "project_id" in connection:
                if connection["project_id"] != payload["provider_repository_id"]:
                    raise ValueError("native story repository identity mismatch")
                # GitLab calls repositories projects. This is provider metadata,
                # not an ADP project reference; retain the original in the source
                # export and use an unambiguous field in the admitted projection.
                connection = {key: value for key, value in connection.items() if key != "project_id"}
                connection["provider_repository_id"] = payload["provider_repository_id"]
                payload = {**payload, "repository_connection": connection}
        revision = hashlib.sha256(json.dumps(item, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        records.append({"tenant_id": tenant_id, "project_id": project_id,
                        "source_connection_id": source_connection_id, "source_system": "adp-engine",
                        "record_type": "native_" + item["record_type"],
                        "record_id": item["record_type"] + ":" + item["record_id"],
                        "record_revision": revision, "event_time": item["event_time"],
                        "source_event_id": item["record_id"], "node_id": item.get("node_id"),
                        "flow_id": item["flow_id"], "payload": payload,
                        "mapping_version": "native-lineage/2", "product_id": document["product_id"]})
    return records
