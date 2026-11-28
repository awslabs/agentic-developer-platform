"""Read a bounded, currently authorized story from a complete history publication."""

import base64
import hashlib
import hmac
import io
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

import pyarrow.parquet as parquet
from fastapi import APIRouter, Header, HTTPException, Response
from insights.datasets import catalog, publisher


def identity(token):
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,1024}", token):
            raise ValueError
        value = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
        if (set(value) != {"source_connection_id", "source_system", "source_scope", "native_number"}
                or value["source_system"] not in ("github", "gitlab")
                or not all(isinstance(value[field], str) and value[field] for field in value)
                or not re.fullmatch(r"[1-9][0-9]*", value["source_scope"])
                or not re.fullmatch(r"[1-9][0-9]*", value["native_number"])):
            raise ValueError
        return value
    except (ValueError, TypeError, KeyError, UnicodeError):
        raise HTTPException(422, detail="invalid_story_ref") from None


def window(start, end, limit):
    try:
        start_at, end_at = (datetime.fromisoformat(value.replace("Z", "+00:00")) for value in (start, end))
        if (start_at.utcoffset() is None or end_at.utcoffset() is None
                or not timedelta(0) < end_at - start_at <= timedelta(days=30)
                or not 1 <= limit <= 100):
            raise ValueError
        return start_at, end_at
    except (ValueError, TypeError, OverflowError):
        raise HTTPException(422, detail="invalid_trace_window") from None


REFERENCE_FIELDS = ("tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision")
REFERENCE_LINKS = ("story_ref", "parent_ref", "run_ref", "run_test_ref", "test_ref", "build_ref", "commit_ref",
                   "requirement_ref", "criterion_refs", "scenario_refs")


def source_grants(authority, token, actor, tenant_id, project_id, product_id, sources):
    """Check independent sources concurrently; never cache across release checks."""
    if callable(getattr(authority, "grants", None)):
        return authority.grants(token, actor, tenant_id, project_id, product_id, sources)
    def allowed(source):
        return authority.grant(token, actor, tenant_id, project_id, product_id, source)
    if len(sources) <= 1:
        return all(allowed(source) for source in sources)
    with ThreadPoolExecutor(max_workers=min(4, len(sources))) as executor:
        return all(executor.map(allowed, sources))


def references(record):
    result = set()
    for field in REFERENCE_LINKS:
        value = record.get(field)
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, dict) and all(isinstance(item.get(key), str) for key in REFERENCE_FIELDS):
                result.add(tuple(item[key] for key in REFERENCE_FIELDS))
    return result


def dependency_identities(records):
    identities = set()
    for record in records:
        source = record["source_connection_id"]
        kind, identifier = record["record_type"], record["record_id"]
        if record.get("source_system") in ("github", "gitlab"):
            kind, identifier = "repository", record["source_scope"]
        elif (kind == "deployment_attempt"
              and record.get("source_document", {}).get("native_kind") in ("github", "gitlab")
              and record.get("source_scope") == record["source_document"].get("source_native_id")
              and isinstance(record.get("source_scope"), str)
              and re.fullmatch(r"[1-9][0-9]*", record["source_scope"])):
            # Provider deployment envelopes use source_system=deployment.
            # Authorize the exact retained repository, not the deployment ID.
            kind, identifier = "repository", record["source_scope"]
        elif source in ("adp.delivery", "adp.usage"):
            kind, identifier = "source", source
        identities.add((record["tenant_id"], record["project_id"], source, kind, identifier, "current"))
    return [dict(zip(REFERENCE_FIELDS, identity)) for identity in sorted(identities)]


def story_edges(page, nodes):
    available = {tuple(node[field] for field in REFERENCE_FIELDS): node for node in nodes}
    page_keys = {tuple(node[field] for field in REFERENCE_FIELDS) for node in page}
    edges = []
    gaps = set()
    for child in page:
        linked = []
        parent_id = child.get("parent_native_id")
        if parent_id:
            parents = [node for node in nodes if node.get("native_id") == parent_id
                       and node.get("source_connection_id") == child["source_connection_id"]
                       and node.get("source_system") == child.get("source_system")
                       and node.get("source_scope") == child.get("source_scope")
                       and node.get("event_time", "") <= child["event_time"]]
            if parents:
                linked.append(("native_parent", max(parents, key=lambda node: (
                    node["event_time"], node["record_revision"]))))
            else:
                gaps.add("native_parent_unavailable")
        for field in REFERENCE_LINKS:
            value = child.get(field)
            for ref in value if isinstance(value, list) else [value]:
                if not isinstance(ref, dict) or not all(isinstance(ref.get(key), str) for key in REFERENCE_FIELDS):
                    continue
                parent = available.get(tuple(ref[key] for key in REFERENCE_FIELDS))
                if parent is None:
                    gaps.add("linked_evidence_unavailable")
                    continue
                linked.append((field, parent))
        kind = child.get("record_type")
        if kind == "native_node":
            linked.extend(("issue_delivery_task", node) for node in nodes if node.get("record_type") == "story_issue")
        if child.get("source_connection_id") == "adp.delivery" and kind != "native_node":
            linked.extend(("delivery_task", node) for node in nodes if node.get("record_type") == "native_node"
                          and (node.get("flow_id"), node.get("node_id")) == (child.get("flow_id"), child.get("node_id")))
        if kind in ("pipeline_run", "deployment_attempt", "story_merge"):
            for parent in nodes:
                payload = parent.get("payload", {})
                bound = parent.get("record_type") == "native_pr_binding"
                merge = parent.get("record_type") == "story_merge"
                same_repository = ((payload.get("provider") if bound else parent.get("source_system")) ==
                                   (child.get("source_document", {}).get("native_kind") if kind == "deployment_attempt" else child.get("source_system"))
                                   and str(payload.get("provider_repository_id") if bound else parent.get("source_scope")) == child.get("source_scope"))
                if not same_repository or not (bound or merge):
                    continue
                if not bound and parent.get("source_connection_id") != child.get("source_connection_id"):
                    continue
                if kind == "story_merge" and bound and str(payload.get("pr_number")) == child.get("native_number"):
                    linked.append(("merged_request", parent))
                if kind != "story_merge" and child.get("source_commit") and child["source_commit"] in (
                        payload.get("head_sha") if bound else parent.get("head_sha"), parent.get("merge_sha")):
                    linked.append(("commit_identity", parent))
        if kind == "usage_line":
            linked.extend(("run_usage", node) for node in nodes if node.get("record_type") == "native_run_report"
                          and child.get("run_id") and child["run_id"] == node.get("source_event_id"))
        for kind, parent in linked:
            parent_key = tuple(parent[field] for field in REFERENCE_FIELDS)
            if parent_key not in page_keys:
                gaps.add("edge_endpoint_outside_page")
            edge = {"from": {field: parent[field] for field in REFERENCE_FIELDS},
                    "to": {field: child[field] for field in REFERENCE_FIELDS}, "kind": kind}
            if edge["from"] != edge["to"] and edge not in edges:
                edges.append(edge)
    return edges, sorted(gaps)


def distinct_pipeline_observations(records):
    """Collapse replayed records and identical provider bytes in the display."""
    # Retained batches can repeat the exact same evidence. Keep one display
    # node while preserving changed bytes/revisions and every reference target.
    records = list({catalog.encoded(record): record for record in records}.values())
    referenced = set().union(*(references(record) for record in records))
    seen, result = set(), []
    for record in records:
        if (record.get('record_type') == 'pipeline_run' and record.get('native_id')
                and record.get('native_sha256')):
            identity = tuple(record.get(field) for field in (
                'tenant_id', 'project_id', 'source_connection_id', 'source_system',
                'source_scope', 'native_id', 'native_sha256'))
            ref = tuple(record[field] for field in REFERENCE_FIELDS)
            if identity in seen and ref not in referenced:
                continue
            seen.add(identity)
        result.append(record)
    return result


def selected_story(records, selected, product_id, repository_instance=None, expired=None):
    matched = [record for record in records if record.get("record_type") == "story_issue"
               and record["source_connection_id"] == selected["source_connection_id"]
               and record.get("source_system") == selected["source_system"]
               and record.get("source_scope") == selected["source_scope"]
               and record.get("native_number") == selected["native_number"]]
    native_ids = {record["native_id"] for record in matched}
    if len(native_ids) != 1:
        raise HTTPException(409, detail="story_not_in_snapshot")
    native_id, = native_ids
    roots = {tuple(record[key] for key in REFERENCE_FIELDS) for record in matched}
    linked = set(roots)
    native = {native_id}
    native_nodes = {(record["flow_id"], record["node_id"]) for record in records
                    if record.get("record_type") == "native_node"
                    and record.get("source_connection_id") == "adp.delivery"
                    and record.get("product_id") == product_id
                    and record.get("node_id")
                    and record.get("payload", {}).get("repository_connection", {}).get("provider") == selected["source_system"]
                    and (record["payload"]["repository_connection"].get("instance") or
                         ("https://github.com" if selected["source_system"] == "github" else None)) == repository_instance
                    and str(record["payload"].get("provider_repository_id")) == selected["source_scope"]
                    and str(record["payload"].get("issue_ref")) == selected["native_number"]}
    run_ids = {record.get("source_event_id") for record in records
               if record.get("record_type") == "native_run_report"
               and record.get("source_connection_id") == "adp.delivery"
               and (record.get("flow_id"), record.get("node_id")) in native_nodes}
    bindings = [record for record in records
                  if record.get("record_type") == "native_pr_binding"
                  and record.get("source_connection_id") == "adp.delivery"
                  and (record.get("flow_id"), record.get("node_id")) in native_nodes
                  and record.get("payload", {}).get("provider") == selected["source_system"]
                  and str(record["payload"].get("provider_repository_id")) == selected["source_scope"]]
    bound_numbers = {str(record["payload"].get("pr_number")) for record in bindings}
    merges = [record for record in records if record.get("record_type") == "story_merge"
              and record.get("source_connection_id") == selected["source_connection_id"]
              and record.get("source_system") == selected["source_system"]
              and record.get("source_scope") == selected["source_scope"]
              and (record.get("parent_native_id") in native_ids or record.get("native_number") in bound_numbers)]
    bound_shas = {record["payload"]["head_sha"] for record in records
                  if record.get("record_type") == "native_pr_binding"
                  and record.get("source_connection_id") == "adp.delivery"
                  and (record.get("flow_id"), record.get("node_id")) in native_nodes
                  and record.get("payload", {}).get("provider") == selected["source_system"]
                  and str(record["payload"].get("provider_repository_id")) == selected["source_scope"]
                  and isinstance(record["payload"].get("head_sha"), str)}
    bound_shas.update(record[field] for record in merges for field in ("head_sha", "merge_sha")
                      if isinstance(record.get(field), str) and record[field])
    action_hashes = {catalog.digest(catalog.encoded({
        "tenant_id": record["tenant_id"], "project_id": record["project_id"],
        "product_id": record["product_id"], "flow_id": record["flow_id"],
        "node_id": record["node_id"], "record_type": "action",
        "record_id": record["source_event_id"], "event_time": record["event_time"],
        "payload": record["payload"],
    })) for record in records if record.get("record_type") == "native_action"
                     and record.get("source_connection_id") == "adp.delivery"
                     and record.get("product_id") == product_id
                     and (record.get("flow_id"), record.get("node_id")) in native_nodes}
    ci_revisions = {record["record_revision"] for record in records
                    if record.get("record_type") == "source_evidence"
                    and record.get("source_connection_id") == selected["source_connection_id"]
                    and record.get("source_system") == selected["source_system"]
                    and record.get("source_scope") == selected["source_scope"]
                    and record.get("subject_sha") in bound_shas}
    unqualified_ci = any(record.get("record_type") == "source_evidence"
                         and record.get("source_connection_id") == selected["source_connection_id"]
                         and record.get("subject_sha") in bound_shas
                         and (not record.get("source_scope") or not record.get("source_system"))
                         for record in records)
    selected_rows = []
    remaining = list(records)
    while remaining:
        if expired is not None and expired():
            raise HTTPException(503, detail="reader_deadline")
        previous = len(remaining)
        deferred = []
        for index, record in enumerate(remaining):
            if expired is not None and index % 128 == 0 and expired():
                raise HTTPException(503, detail="reader_deadline")
            if (record.get("source_connection_id") == selected["source_connection_id"]
                    and record.get("record_type") in ("test_run", "test_definition", "run_test",
                                                       "test_result", "source_evidence")
                    and (record.get("source_system"), record.get("source_scope")) != (
                        selected["source_system"], selected["source_scope"])):
                continue
            ref = tuple(record[key] for key in REFERENCE_FIELDS)
            parent = record.get("parent_native_id")
            native_child = (record.get("record_type") in ("story_event", "story_review", "story_merge", "story_note")
                            and record["source_connection_id"] == selected["source_connection_id"]
                            and record.get("source_system") == selected["source_system"]
                            and record.get("source_scope") == selected["source_scope"]
                            and parent in native)
            links = references(record)
            native_work = (record.get("source_connection_id") == "adp.delivery"
                           and record.get("record_type", "").startswith("native_")
                           and record.get("product_id") == product_id
                           and (record.get("flow_id"), record.get("node_id")) in native_nodes)
            deployment_work = (record.get("record_type") == "deployment_attempt"
                               and record.get("source_connection_id") == "adp.delivery"
                               and record.get("native_sha256") in action_hashes)
            provider_work = (record.get("source_connection_id") == selected["source_connection_id"]
                             and record.get("source_scope") == selected["source_scope"]
                             and (record.get("source_system") == selected["source_system"] or
                                  record.get("record_type") == "deployment_attempt" and
                                  record.get("source_document", {}).get("native_kind") == selected["source_system"])
                             and record.get("record_type") in ("pipeline_run", "deployment_attempt")
                             and record.get("source_commit") in bound_shas)
            ci_work = (record.get("source_connection_id") == selected["source_connection_id"]
                       and record.get("record_type") in ("test_run", "run_test", "test_result", "source_evidence")
                       and record.get("record_revision") in ci_revisions)
            usage_work = (record.get("record_type") == "usage_line"
                          and record.get("source_connection_id") == "adp.usage"
                          and record.get("product_id") == product_id
                          and record.get("run_id") is not None
                          and record.get("run_id") in run_ids)
            if ref in linked or native_child or native_work or deployment_work or ci_work or usage_work or provider_work or record in merges or links & linked:
                selected_rows.append(record)
                linked.add(ref)
                linked.update(links)
                if native_child:
                    native.add(record["native_id"])
            else:
                deferred.append(record)
        if len(deferred) == previous:
            break
        remaining = deferred
    return distinct_pipeline_observations(selected_rows), native_id, False, unqualified_ci


def accounting(nodes, product_id):
    latest = {}
    for record in nodes:
        if record.get("record_type") == "usage_line" and record.get("product_id") == product_id:
            latest[(record["source_connection_id"], record["record_id"])] = record
    totals = {}
    for record in latest.values():
        basis, currency = record.get("basis"), record.get("currency")
        if not isinstance(basis, str) or not basis or not isinstance(currency, str) or not currency:
            raise ValueError("unqualified usage line")
        entry = totals.setdefault(currency, {}).setdefault(basis, {"known_subtotal": Decimal(0), "complete": True})
        if record.get("amount_state") == "unknown":
            entry["complete"] = False
        elif record.get("amount_state") == "known" and isinstance(record.get("amount"), str):
            try:
                amount = Decimal(record["amount"])
            except InvalidOperation:
                raise ValueError("invalid usage amount") from None
            if not amount.is_finite():
                raise ValueError("invalid usage amount")
            entry["known_subtotal"] += amount
        else:
            raise ValueError("invalid usage state")
    return {currency: {basis: {"known_subtotal": str(value["known_subtotal"]),
                               "complete": value["complete"]} for basis, value in bases.items()}
            for currency, bases in totals.items()}


def deployment_unverified(nodes):
    return any(node.get("record_type") == "deployment_attempt" and node.get("outcome") != "succeeded"
               for node in nodes)


def trace_router(authority, sink, *, enabled, clock=time.monotonic):
    router = APIRouter()

    @router.get("/internal/v2/stories/{story_ref_token}/trace")
    def read_trace(story_ref_token: str, tenant_id: str, project_id: str, product_id: str,
                   start: str, end: str, limit: int = 25, cursor: str | None = None,
                   repository_instance: str | None = None, authority_revision: str | None = None,
                   authorization: str | None = Header(default=None), response: Response = None):
        if not enabled():
            raise HTTPException(503, detail="feature_disabled")
        entered = clock()
        selected = identity(story_ref_token)
        if selected["source_system"] == "github":
            repository_instance = "https://github.com"
        start_at, end_at = window(start, end, limit)
        if authority_revision is not None and not re.fullmatch(r"[0-9a-f]{64}", authority_revision):
            raise HTTPException(422, detail="invalid_authority_revision")
        token, actor = authority.authenticate(authorization)
        if actor["org_id"] != tenant_id or not all(
                re.fullmatch(r"[A-Za-z0-9_-]{1,255}", value) for value in (tenant_id, project_id, product_id)):
            raise HTTPException(403, detail="access_denied")
        base = publisher.prefix(sink, tenant_id, project_id, product_id)
        try:
            pointer, _ = publisher.document(sink.client, sink.bucket, base + "published.json")
            if pointer is None:
                raise HTTPException(409, detail="snapshot_pending")
            version = pointer["dataset_version"]
            manifest = publisher.verified_manifest(sink.client, sink.bucket, sink,
                                                   tenant_id, project_id, product_id, version,
                                                   max_input_bytes=64 * 1024 * 1024)
            if "history" not in manifest or manifest["generation"] != pointer["generation"]:
                raise HTTPException(409, detail="snapshot_pending")
            if clock() - entered >= 20:
                raise HTTPException(503, detail="reader_deadline")
            def admitted_sources(admitted):
                return sink.upload_manifest(tenant_id, project_id, admitted["admission_id"])[0]["sources"]
            with ThreadPoolExecutor(max_workers=min(8, max(1, len(manifest["inputs"])))) as executor:
                sealed_sources = {source for sources in executor.map(admitted_sources, manifest["inputs"]) for source in sources}
            sources = [selected["source_connection_id"]]
            if (selected["source_connection_id"] not in sealed_sources
                    or not source_grants(authority, token, actor, tenant_id, project_id, product_id, sources)):
                raise HTTPException(403, detail="access_denied")
            if selected["source_system"] == "gitlab" and (
                not repository_instance or not hasattr(authority, "source_instance")
                or authority.source_instance(token, actor, tenant_id, project_id, product_id,
                                             selected["source_connection_id"], selected["source_scope"]) != repository_instance
            ):
                raise HTTPException(403, detail="access_denied")
            source = next(item for item in manifest["objects"] if item["name"] == "history.parquet")
            content = sink.client.get_object(Bucket=sink.bucket,
                Key=base + f"versions/{version}/history.parquet")["Body"].read(source["size"] + 1)
            if len(content) != source["size"] or catalog.digest(content) != source["sha256"]:
                raise ValueError("history changed")
            records = [json.loads(row["record_json"]) for row in parquet.read_table(io.BytesIO(content)).to_pylist()]
            if clock() - entered >= 20:
                raise HTTPException(503, detail="reader_deadline")
            if len(records) != manifest["history"]["row_count"]:
                raise ValueError("history row count changed")
            connected, _native_id, _capped, unqualified_ci = selected_story(
                records, selected, product_id, repository_instance, expired=lambda: clock() - entered >= 20)
            # A project snapshot can contain unrelated repositories. Only the
            # selected story's full connected graph is an access dependency,
            # including records outside this page/window.
            sources = sorted({selected["source_connection_id"],
                              *(record["source_connection_id"] for record in connected)})
            identities = dependency_identities(connected)
            nodes = []
            for record in connected:
                if record["source_connection_id"] not in sealed_sources:
                    raise ValueError("unsealed source")
                event_time = datetime.fromisoformat(record["event_time"].replace("Z", "+00:00"))
                if start_at <= event_time <= end_at:
                    nodes.append(record)
            admission_index = {id(record): index for index, record in enumerate(nodes)}
            nodes.sort(key=lambda item: (item["event_time"], item["record_id"], item["record_revision"]))
            query = catalog.digest(catalog.encoded([story_ref_token, start, end, tenant_id, project_id, product_id,
                                                    actor["user_id"], sources, version, repository_instance,
                                                    authority_revision, identities]))
            secret = os.environ.get("INSIGHTS_PIPELINE_CURSOR_SECRET", "").encode()
            if not secret:
                raise HTTPException(503, detail="cursor_unavailable")
            offset = 0
            if cursor:
                try:
                    part, mac = cursor.split(".", 1)
                    if not hmac.compare_digest(mac, hmac.new(secret, part.encode(), hashlib.sha256).hexdigest()):
                        raise ValueError
                    position = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
                    if position["query"] != query or type(position["offset"]) is not int or not 1 <= position["offset"] < len(nodes):
                        raise ValueError
                    offset = position["offset"]
                except (ValueError, KeyError, TypeError, UnicodeError):
                    raise HTTPException(409, detail="stale_cursor") from None
            segment_end = (offset // 1000 + 1) * 1000
            segment_nodes = nodes[(offset // 1000) * 1000:segment_end]
            gaps = ["trace_capped"] if len(nodes) > segment_end else []
            if unqualified_ci:
                gaps.append("ci_repository_unqualified")
            if selected["source_system"] == "gitlab" and repository_instance is None:
                gaps.append("native_instance_unqualified")
            totals = accounting(sorted(segment_nodes, key=lambda record: admission_index[id(record)]), product_id)
            if not totals:
                gaps.append("cost_unattributed")
            elif any(not value["complete"] for bases in totals.values() for value in bases.values()):
                gaps.append("cost_incomplete")
            if not any(node.get("record_type") == "source_evidence" for node in segment_nodes):
                gaps.append("ci_evidence_unavailable")
            if deployment_unverified(segment_nodes):
                gaps.append("deployment_unverified")
            gaps = sorted(set(gaps).union(
                gap for node in segment_nodes for gap in (
                    node.get("gaps") or []
                ) + (node.get("report_details") or {}).get("gaps", [])))
            page = nodes[offset:min(offset + limit, segment_end)]
            edges, edge_gaps = story_edges(page, segment_nodes)
            gaps = sorted(set(gaps).union(edge_gaps))
            next_cursor = None
            if offset + len(page) < len(nodes):
                part = base64.urlsafe_b64encode(catalog.encoded({"query": query, "offset": offset + len(page)})).decode().rstrip("=")
                next_cursor = part + "." + hmac.new(secret, part.encode(), hashlib.sha256).hexdigest()
            if clock() - entered >= 20:
                raise HTTPException(503, detail="reader_deadline")
            if not source_grants(authority, token, actor, tenant_id, project_id, product_id, sources):
                raise HTTPException(403, detail="access_denied")
            if selected["source_system"] == "gitlab" and authority.source_instance(
                token, actor, tenant_id, project_id, product_id,
                selected["source_connection_id"], selected["source_scope"]
            ) != repository_instance:
                raise HTTPException(403, detail="access_denied")
            if clock() - entered >= 20:
                raise HTTPException(503, detail="reader_deadline")
            result = {"schema_version": "story-trace/1.0", "dataset_version": version,
                      "product_id": product_id, "project_id": project_id, "subject_ref": selected,
                      "profile_revision": None, "binding_revisions": [],
                      "dependencies": sources, "dependency_identities": identities, "nodes": page,
                      "edges": edges,
                      "freshness": {"published_at": pointer.get("published_at"),
                                    "source_observed_at": max((item.get("ingested_at") or "" for item in segment_nodes), default="") or None,
                                    "aggregated_at": max((item.get("aggregated_at") or "" for item in segment_nodes), default="") or None},
                      "gaps": gaps, "accounting_by_currency_and_basis": totals, "next_cursor": next_cursor}
            if len(catalog.encoded(result)) > 2 * 1024 * 1024:
                raise HTTPException(429, detail="response_capped")
            response.headers["Cache-Control"] = "no-store"
            return result
        except HTTPException:
            raise
        except publisher.CapacityError:
            raise HTTPException(429, detail="response_capped") from None
        except (KeyError, ValueError, StopIteration, TypeError, OSError):
            raise HTTPException(409, detail="snapshot_pending") from None

    @router.get("/internal/v2/stories/{story_ref_token}/evidence/{record_token}")
    def read_evidence(story_ref_token: str, record_token: str, tenant_id: str, project_id: str,
                      product_id: str, start: str, end: str, limit: int = 25, cursor: str | None = None,
                      repository_instance: str | None = None, authority_revision: str | None = None,
                      authorization: str | None = Header(default=None)):
        try:
            reference = json.loads(base64.urlsafe_b64decode(record_token + "=" * (-len(record_token) % 4)))
            if (not isinstance(reference, dict)
                    or set(reference) != {*REFERENCE_FIELDS, "dataset_version", "report_sha256"}
                    or not all(isinstance(value, str) and value for value in reference.values())
                    or not re.fullmatch(r"[0-9a-f]{64}", reference["report_sha256"])):
                raise ValueError
        except (ValueError, TypeError, UnicodeError):
            raise HTTPException(422, detail="invalid_evidence_ref") from None
        if len(record_token) > 4096:
            raise HTTPException(422, detail="invalid_evidence_ref")
        trace = read_trace(story_ref_token, tenant_id, project_id, product_id, start, end,
                           limit=limit, cursor=cursor, repository_instance=repository_instance,
                           authority_revision=authority_revision, authorization=authorization, response=Response())
        matches = [node for node in trace["nodes"]
                   if trace["dataset_version"] == reference["dataset_version"]
                   and all(node.get(field) == reference[field] for field in REFERENCE_FIELDS)
                   and isinstance(node.get("report"), dict)
                   and node["report"].get("sha256") == reference["report_sha256"]]
        if len(matches) != 1:
            raise HTTPException(403, detail="access_denied")
        report = matches[0]["report"]
        try:
            base = publisher.prefix(sink, tenant_id, project_id, product_id)
            pointer, _ = publisher.document(sink.client, sink.bucket, base + "published.json")
            if pointer["dataset_version"] != trace["dataset_version"]:
                raise HTTPException(409, detail="stale_cursor")
            manifest = publisher.verified_manifest(sink.client, sink.bucket, sink,
                                                   tenant_id, project_id, product_id, trace["dataset_version"],
                                                   max_input_bytes=64 * 1024 * 1024)
            attachments = [item for admitted in manifest["inputs"] for item in admitted["objects"]
                           if isinstance(item.get("report"), dict)
                           and all(item["report"].get(key) == report.get(key)
                                   for key in ("artifact_id", "version_id", "sha256"))
                           and item.get("sha256") == report.get("sha256")
                           and item.get("media_type") == catalog.REPORT_MEDIA_TYPES.get(item["report"].get("format"))]
            if not attachments or attachments[0]["size"] > 2 * 1024 * 1024:
                raise HTTPException(403, detail="access_denied")
            attachment = attachments[0]
            content = sink.client.get_object(Bucket=sink.bucket, Key=attachment["key"])["Body"].read(attachment["size"] + 1)
            if len(content) != attachment["size"] or catalog.digest(content) != attachment["sha256"]:
                raise ValueError("evidence changed")
            token, actor = authority.authenticate(authorization)
            if not all(authority.grant(token, actor, tenant_id, project_id, product_id, source)
                       for source in trace["dependencies"]):
                raise HTTPException(403, detail="access_denied")
            if identity(story_ref_token)["source_system"] == "gitlab" and authority.source_instance(
                token, actor, tenant_id, project_id, product_id, identity(story_ref_token)["source_connection_id"],
                identity(story_ref_token)["source_scope"]
            ) != repository_instance:
                raise HTTPException(403, detail="access_denied")
            return Response(content=content, media_type=attachment["media_type"],
                            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
        except HTTPException:
            raise
        except (KeyError, TypeError, ValueError, OSError):
            raise HTTPException(409, detail="snapshot_pending") from None

    return router
