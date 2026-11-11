"""Observe an authorized Insights result without treating supplied timestamps as read evidence."""

import hashlib
import math
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path[:0] = [str(Path(__file__).resolve().parents[3]), str(Path(__file__).resolve().parents[4])]

import native_source
from verify_campaign import _instant


REFERENCE_FIELDS = ("tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision")


def selection(config, revision):
    gateway = config.get("gateway") if isinstance(config, dict) else None
    bindings = config.get("bindings") if isinstance(config, dict) else None
    if (not isinstance(config, dict) or config.get("source_revision") != revision or
            not isinstance(gateway, dict) or not isinstance(bindings, dict) or not bindings):
        raise ValueError("pinned served result source and frozen updates required")
    required = ("url", "authorization", "tenant_id", "project_id", "product_id", "dataset_version", "as_of")
    if (any(not isinstance(gateway.get(key), str) or not gateway[key] for key in required) or
            not isinstance(gateway.get("allowed_hosts"), list) or not gateway["allowed_hosts"] or
            any(not isinstance(host, str) or not host for host in gateway["allowed_hosts"]) or
            not re.fullmatch(r"[A-Za-z0-9_-]{1,255}", gateway["project_id"])):
        raise ValueError("pinned served result scope required")
    parsed = urlsplit(gateway["url"])
    route = f"/engineering-insights/v1/projects/{gateway['project_id']}/results"
    if (parsed.scheme != "https" or parsed.hostname not in gateway["allowed_hosts"] or
            parsed.port not in (None, 443) or parsed.username or parsed.password or parsed.fragment or
            parsed.path not in (route, "/api" + route) or
            parse_qs(parsed.query, keep_blank_values=True) != {
                "view": ["business_context"], "product_id": [gateway["product_id"]],
                "as_of": [gateway["as_of"]], "limit": ["100"]} or
            not gateway["authorization"].startswith("Bearer ") or not gateway["authorization"][7:]):
        raise ValueError("pinned authorized served result URL required")
    if any(not isinstance(update_id, str) or not update_id or
           not isinstance(reference, dict) or set(reference) != set(REFERENCE_FIELDS) or
           any(not isinstance(value, str) or not value for value in reference.values()) or
           reference["tenant_id"] != gateway["tenant_id"] or reference["project_id"] != gateway["project_id"]
           for update_id, reference in bindings.items()):
        raise ValueError("served references differ from selected native scope")
    return gateway, bindings


def collect(config, frozen, revision, read=native_source.gateway_read,
            clock=lambda: datetime.now(timezone.utc), timer=time.monotonic):
    gateway, bindings = selection(config, revision)
    if not isinstance(frozen, dict) or not isinstance(frozen.get("updates"), list):
        raise ValueError("pinned served result source and frozen updates required")
    updates = {item["update_id"]: item for item in frozen["updates"]}
    if (len(updates) != len(frozen["updates"]) or not set(bindings) <= set(updates) or
            any(not isinstance(reference, dict) or set(reference) != set(REFERENCE_FIELDS) or
                any(not isinstance(value, str) or not value for value in reference.values()) or
                reference["tenant_id"] != gateway["tenant_id"] or
                reference["project_id"] != gateway["project_id"] or
                reference != updates[update_id].get("result_ref") or
                reference["record_revision"] != updates[update_id]["revision"]
                for update_id, reference in bindings.items())):
        raise ValueError("served references differ from frozen native updates")
    started = timer()
    observed, digest = read(gateway["url"], gateway["authorization"], gateway["allowed_hosts"])
    first_seconds = timer() - started
    read_at = clock()
    started = timer()
    confirmation, confirm_digest = read(gateway["url"], gateway["authorization"], gateway["allowed_hosts"])
    confirmation_seconds = timer() - started
    if any(not math.isfinite(elapsed) or elapsed < 0 for elapsed in (first_seconds, confirmation_seconds)):
        raise ValueError("served result query duration is unavailable")
    if observed != confirmation or digest != confirm_digest:
        raise ValueError("served result changed during independent readback")
    if (not isinstance(observed, dict) or observed.get("schema_version") != "results/1.0" or
            observed.get("view") != "business_context" or observed.get("coverage") != "complete" or
            observed.get("project_id") != gateway["project_id"] or
            observed.get("product_id") != gateway["product_id"] or
            observed.get("dataset_version") != gateway["dataset_version"] or
            observed.get("as_of") != gateway["as_of"] or
            observed.get("next_cursor") is not None or
            not isinstance(observed.get("contexts"), list) or
            not re.fullmatch(r"[0-9a-f]{64}", str(digest)) or
            not isinstance(read_at, datetime) or read_at.tzinfo is None):
        raise ValueError("served result is incomplete or differs from pinned snapshot")
    observed_refs = []
    for context in observed["contexts"]:
        if (not isinstance(context, dict) or not isinstance(context.get("product_refs"), list) or
                not isinstance(context.get("subject_ref"), dict) or
                any(not isinstance(context["subject_ref"].get(field), str) or not context["subject_ref"][field]
                    for field in REFERENCE_FIELDS)):
            raise ValueError("served result has invalid references")
        if any(isinstance(ref, dict) and ref.get("record_type") == "product" and
               ref.get("record_id") == gateway["product_id"] and
               ref.get("tenant_id") == gateway["tenant_id"] and
               ref.get("project_id") == gateway["project_id"] for ref in context["product_refs"]):
            observed_refs.append(context["subject_ref"])
    if len(observed_refs) != len({tuple(ref.get(key) for key in REFERENCE_FIELDS) for ref in observed_refs}):
        raise ValueError("served result has duplicate or invalid references")
    reads = [{"update_id": update_id, "revision": updates[update_id]["revision"],
              "authorized": True, "read_at": read_at.astimezone(timezone.utc).isoformat(),
              "observer": "authenticated-insights-results-reader", "evidence_ref": "sha256:" + digest}
             for update_id, reference in bindings.items()
             if reference in observed_refs and _instant(updates[update_id]["source_at"]) <= read_at]
    return {"scope": "independent-served-result-measurement", "source_revision": revision,
            "dataset_version": gateway["dataset_version"], "reads": reads,
            "query_seconds": [first_seconds, confirmation_seconds], "response_sha256": digest}


def _published_projection(proof):
    from insights import projection
    from insights.poc.devlake.dataset import build_candidate
    from insights.poc.devlake.results_publisher import _bytes

    if not isinstance(proof, dict) or set(proof) != {"snapshot", "quality", "pointer", "api", "cli"}:
        return False
    snapshot, quality, pointer, api, cli = (proof[key] for key in
                                             ("snapshot", "quality", "pointer", "api", "cli"))
    if not all(isinstance(value, dict) for value in (snapshot, quality, pointer, api, cli)):
        return False
    try:
        tenant_id = snapshot["facts"][0]["subject_ref"]["tenant_id"]
        project_id = snapshot["facts"][0]["subject_ref"]["project_id"]
        rebuilt, measured = build_candidate(
            facts=snapshot["facts"], relationships=snapshot["relationships"],
            allocations=snapshot["allocations"], tenant_id=tenant_id,
            project_id=project_id, dataset_version=snapshot["dataset_version"],
            mapping_versions=snapshot["mapping_versions"], as_of=quality["as_of"],
            source_scope=quality["source_scope"], evidence_scope=quality["evidence_scope"])
        scope = {"tenant_id": tenant_id, "project_ids": [project_id],
                 "can_read_project": lambda tenant, project: (tenant, project) == (tenant_id, project_id)}
        full = projection.query_authorized_projection(
            snapshot["facts"], snapshot["relationships"], snapshot["allocations"], **scope)
        selected_refs = {projection._identity(context["subject_ref"]) for context in full["contexts"]
                         if any(reference["record_type"] == "product" and reference["record_id"] == api["product_id"]
                                for reference in context["product_refs"])}
        selected_facts = [fact for fact in snapshot["facts"]
                          if projection._identity(fact["subject_ref"]) in selected_refs]
        expected = projection.query_authorized_projection(
            selected_facts, snapshot["relationships"], snapshot["allocations"], **scope)
        contexts = sorted(expected["contexts"], key=lambda context: projection._identity(context["subject_ref"]))
        mappings = sorted({version["mapping_version"] for context in contexts
                           for version in context["relationship_versions"]}) or snapshot["mapping_versions"]
        return (rebuilt == snapshot and measured == quality and
                pointer.get("schema_version") == "results-publication/1.0" and
                pointer.get("dataset_version") == snapshot["dataset_version"] and
                pointer.get("snapshot_sha256") == hashlib.sha256(_bytes(snapshot)).hexdigest() and
                pointer.get("quality_sha256") == hashlib.sha256(_bytes(quality)).hexdigest() and
                isinstance(pointer.get("policy_sha256"), str) and
                re.fullmatch(r"[a-f0-9]{64}", pointer["policy_sha256"]) is not None and
                cli == {"status": "ok", "detail": api} and
                api.get("schema_version") == "results/1.0" and
                api.get("view") == "business_context" and api.get("coverage") == "complete" and
                expected["coverage"] == "complete" and bool(selected_refs) and
                api.get("project_id") == project_id and
                api.get("dataset_version") == snapshot["dataset_version"] and
                api.get("as_of") == quality["as_of"] and
                api.get("mapping_versions") == mappings and
                api.get("work_count") == expected["work_count"] and
                all(api.get(field) == {currency: format(amount, "f") for currency, amount in expected[field].items()}
                    for field in ("cost_by_currency", "allocated_by_currency", "unallocated_by_currency")) and
                isinstance(api.get("product_id"), str) and api["product_id"] and
                api.get("contexts") == contexts and
                all(api.get(field) == expected[field]
                    for field in ("grouping", "associations", "allocation_versions")) and
                api.get("next_cursor") is None)
    except (KeyError, IndexError, TypeError, ValueError):
        return False


def projection_outcome(proof, criterion_id, source_revision):
    """Compare independent API/CLI observations with one immutable publication."""
    if criterion_id not in ("S06-AC-01", "S06-AC-02", "S06-AC-03"):
        raise ValueError("unknown result projection scenario")
    if not isinstance(proof, dict) or proof.get("source_revision") != source_revision:
        return "not-run"
    current = proof.get("selected")
    if not _published_projection(current):
        return "not-run"
    if criterion_id == "S06-AC-02":
        previous = proof.get("historical")
        if not _published_projection(previous):
            return "not-run"
        current_refs = {item["subject_ref"]["record_revision"] for item in current["api"]["contexts"]}
        previous_refs = {item["subject_ref"]["record_revision"] for item in previous["api"]["contexts"]}
        if (current["snapshot"]["dataset_version"] == previous["snapshot"]["dataset_version"] or
                current["quality"]["as_of"] <= previous["quality"]["as_of"] or
                current_refs == previous_refs or
                current["api"]["cost_by_currency"] == previous["api"]["cost_by_currency"]):
            return "not-run"
    if criterion_id == "S06-AC-03":
        denial = proof.get("denial")
        if (not isinstance(denial, dict) or set(denial) != {"api_status", "api", "cli_status", "cli", "pointer"} or
                denial["api_status"] != 404 or denial["cli_status"] != 5 or
                denial["api"] != {"error": {"code": "not_found", "message": "Result unavailable"}} or
                not isinstance(denial["cli"], dict) or
                denial["cli"].get("detail") != {} or
                not isinstance(denial["cli"].get("error"), dict) or
                denial["cli"]["error"].get("code") != "not_found" or
                denial["pointer"] != current["pointer"]):
            return "not-run"
    return "pass"


def _policy_denial(observation, status, code):
    if not isinstance(observation, dict) or set(observation) != {"api_status", "api", "cli_status", "cli"}:
        return False
    api, cli = observation["api"], observation["cli"]
    return (observation["api_status"] == status and
            api == {"error": {"code": code, "message": "Result unavailable"}} and
            observation["cli_status"] == {404: 5, 409: 4, 401: 5}.get(status) and
            isinstance(cli, dict) and cli.get("detail") == {} and
            isinstance(cli.get("error"), dict) and cli["error"].get("code") == code and
            all(secret not in str(cli) for secret in ("work_count", "cost_by_currency", "contexts")))


def _api_denial(observation, status, code):
    return (isinstance(observation, dict) and set(observation) == {"api_status", "api"} and
            observation["api_status"] == status and
            observation["api"] == {"error": {"code": code, "message": "Result unavailable"}})


def _source_transition(proof, authorized):
    transition = proof.get("source_transition")
    if not isinstance(transition, dict) or set(transition) != {
            "selection", "before", "revoked", "restored"}:
        return False
    selection = transition["selection"]
    if (not isinstance(selection, dict) or set(selection) != {
            "tenant_id", "project_id", "product_id", "cell_id", "binding_id",
            "source_connection_id", "unlink_key", "create_key", "verify_key"} or
            any(not isinstance(value, str) or not value for value in selection.values()) or
            selection["project_id"] != authorized.get("project_id") or
            selection["product_id"] != authorized.get("product_id") or
            len({selection[key] for key in ("unlink_key", "create_key", "verify_key")}) != 3):
        return False
    try:
        if selection["source_connection_id"] not in {
                context["subject_ref"]["source_connection_id"] for context in authorized["contexts"]}:
            return False
        initial, removed, added = (transition[stage] for stage in ("before", "revoked", "restored"))
        before, revoked, restored = (item["binding"] for item in (initial, removed, added))
        if (before["id"] != selection["binding_id"] or revoked["id"] != before["id"] or
                not isinstance(restored["id"], str) or restored["id"] == before["id"] or
                any(binding["project_id"] != selection["project_id"] for binding in (before, revoked, restored)) or
                type(before["generation"]) is not int or before["generation"] < 1 or
                type(before["revision"]) is not int or before["revision"] < 1 or
                type(restored["revision"]) is not int or restored["revision"] <= before["revision"] or
                [binding["status"] for binding in (before, revoked, restored)] != ["healthy", "unlinked", "healthy"] or
                before["selection"]["connection_ref"]["id"] != selection["source_connection_id"] or
                removed["desired"] != before["selection"] or
                added["created"]["selection"] != before["selection"] or
                restored["selection"] != before["selection"] or
                added["created"]["id"] != restored["id"] or
                removed["unlink"]["id"] != before["id"] or removed["unlink"]["status"] != "unlinked" or
                type(initial["profile_revision"]) is not int or initial["profile_revision"] < 1 or
                removed["profile_revision"] != initial["profile_revision"] + 1 or
                added["profile_revision"] != removed["profile_revision"] + 1):
            return False
        operation = added["operation"]
        verification = added["verification"]
        return (operation["id"] == verification["operation_id"] and
                operation["tenant_id"] == selection["tenant_id"] and
                operation["product_id"] == selection["product_id"] and
                operation["project_id"] == selection["project_id"] and
                operation["kind"] == "verifyBinding" and operation["state"] == "succeeded" and
                operation["coverage"] == "complete" and verification["status"] == "succeeded" and
                verification["coverage"] == "complete")
    except (TypeError, KeyError, AttributeError):
        return False


def policy_outcome(proof, criterion_id, source_revision):
    """Qualify S13 using fresh reader decisions, never ingestion-time grants."""
    if criterion_id not in ("S13-AC-01", "S13-AC-02", "S13-AC-03"):
        raise ValueError("unknown current source policy scenario")
    if not isinstance(proof, dict) or proof.get("source_revision") != source_revision:
        return "not-run"
    authorized = proof.get("authorized")
    if (not isinstance(authorized, dict) or authorized.get("schema_version") != "results/1.0" or
            authorized.get("coverage") != "complete" or
            not isinstance(authorized.get("contexts"), list) or not authorized["contexts"] or
            not isinstance(authorized.get("project_id"), str) or
            not isinstance(authorized.get("dataset_version"), str)):
        return "not-run"
    if criterion_id == "S13-AC-01":
        refused = proof.get("refused")
        if (not isinstance(refused, dict) or set(refused) != {"source", "evidence", "private"} or
                not _policy_denial(refused["source"], 404, "not_found") or
                not _policy_denial(refused["evidence"], 404, "not_found") or
                not _policy_denial(refused["private"], 409, "projection_incomplete") or
                proof.get("restored") != authorized):
            return "not-run"
    elif criterion_id == "S13-AC-02":
        if (not isinstance(proof.get("cursor"), str) or not proof["cursor"] or
                not _source_transition(proof, authorized) or
                not _policy_denial(proof.get("revoked"), 404, "not_found") or
                not _api_denial(proof.get("revoked_cursor"), 404, "not_found") or
                proof.get("first_page", {}).get("next_cursor") != proof["cursor"] or
                proof["first_page"].get("dataset_version") != authorized["dataset_version"] or
                not isinstance(proof.get("restored"), dict) or
                proof["restored"].get("coverage") != "complete" or
                proof["restored"].get("dataset_version") != authorized["dataset_version"] or
                proof["restored"].get("contexts") == proof["first_page"].get("contexts")):
            return "not-run"
    else:
        scopes = proof.get("refused")
        foreign = scopes.get("foreign_tenant") if isinstance(scopes, dict) else None
        selected_tenants = [context["subject_ref"].get("tenant_id") for context in authorized["contexts"]
                            if isinstance(context, dict) and isinstance(context.get("subject_ref"), dict)]
        if (not isinstance(scopes, dict) or set(scopes) != {
                "foreign_project", "foreign_tenant", "stale_policy", "revoked_cell"} or
                not _policy_denial(scopes["foreign_project"], 404, "not_found") or
                not isinstance(foreign, dict) or set(foreign) != {"api_status", "api", "tenant_id"} or
                not isinstance(foreign["tenant_id"], str) or not foreign["tenant_id"] or
                len(selected_tenants) != len(authorized["contexts"]) or
                any(not isinstance(tenant, str) or not tenant for tenant in selected_tenants) or
                len(set(selected_tenants)) != 1 or
                foreign["tenant_id"] in selected_tenants or
                not _api_denial({"api_status": foreign["api_status"], "api": foreign["api"]}, 404, "not_found") or
                not _policy_denial(scopes["stale_policy"], 404, "not_found") or
                not _policy_denial(scopes["revoked_cell"], 404, "not_found") or
                proof.get("restored") != authorized):
            return "not-run"
    return "pass"
