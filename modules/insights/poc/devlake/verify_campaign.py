"""Independent evaluation of a frozen DevLake operating campaign."""

import argparse
import base64
import binascii
import hashlib
import json
import math
import os
import re
import sys
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path


def _instant(value):
    if not isinstance(value, str):
        raise ValueError("timestamps must be ISO-8601 strings")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("invalid timestamp") from error
    if parsed.tzinfo is None:
        raise ValueError("timestamp must have a timezone")
    return parsed


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value) or value < 0:
        raise ValueError("measurement must be finite and nonnegative")
    return value


CONTINUATION_STEPS = frozenset(("worker_restart", "workflow_loss", "queued_ci", "token_refresh",
                                "checkpoint_recovery", "mediated_repair", "automatic_successor"))


def unattended(receipts, batches, frozen_digest, limits_digest, campaign_id=None, revision=None):
    """Check independently supplied continuation receipts against durable campaign pins."""
    if not receipts:
        return {"status": "not_run", "missing": sorted(CONTINUATION_STEPS)}
    if set(receipts) - CONTINUATION_STEPS:
        raise ValueError("unknown unattended continuation step")
    common = None
    required = {
        "worker_restart": ("lost_worker_id", "resumed_worker_id"),
        "workflow_loss": ("lost_workflow_id", "resumed_workflow_id"),
        "queued_ci": ("ci_run_id", "queued_at", "started_at"),
        "token_refresh": ("old_session_id", "new_session_id"),
        "checkpoint_recovery": ("readback_ref",),
        "mediated_repair": ("failure_ref", "diagnosis_ref", "allowed_edit_ref", "repair_pr_ref",
                            "ci_run_id", "ci_pass_ref", "verified_merge_ref", "component_release_ref",
                            "independent_verification_ref"),
        "automatic_successor": ("successor_operation_id", "trigger", "verification_ref"),
    }
    for step, receipt in receipts.items():
        if (not isinstance(receipt, dict) or
                any(not isinstance(receipt.get(key), str) or not receipt[key]
                    for key in ("attempt_id", "observer", "evidence_ref")) or
                not isinstance(receipt.get("data"), dict)):
            raise ValueError("unattended continuation needs an independent attempt and evidence")
        data = receipt["data"]
        binding = tuple(data.get(key) for key in ("campaign_id", "revision", "correlation_id", "operation_id"))
        if (any(not isinstance(value, str) or not value for value in binding) or
                (campaign_id is not None and binding[0] != campaign_id) or
                (revision is not None and binding[1] != revision) or
                data.get("frozen_sha256") != frozen_digest or data.get("limits_sha256") != limits_digest or
                (common is not None and binding != common)):
            raise ValueError("unattended continuation pins or correlation changed")
        common = binding
        if not isinstance(data.get("workflow_id"), str) or not data["workflow_id"]:
            raise ValueError("unattended continuation workflow is missing")
        _instant(data.get("observed_at"))
        if step in ("worker_restart", "workflow_loss", "checkpoint_recovery"):
            batch_id = data.get("checkpoint_batch_id")
            if not isinstance(batch_id, str) or batch_id not in batches or batches[batch_id] != data.get("checkpoint_batch_sha256"):
                raise ValueError("unattended continuation checkpoint is missing or incompatible")
        if any(not isinstance(data.get(key), str) or not data[key] for key in required[step]):
            raise ValueError("unattended continuation step has missing observations")
        if step in ("worker_restart", "workflow_loss", "token_refresh"):
            old, new = (("lost_worker_id", "resumed_worker_id") if step == "worker_restart" else
                        ("lost_workflow_id", "resumed_workflow_id") if step == "workflow_loss" else
                        ("old_session_id", "new_session_id"))
            if data[old] == data[new]:
                raise ValueError("unattended continuation has no actual replacement")
        if step == "workflow_loss" and data["workflow_id"] != data["resumed_workflow_id"]:
            raise ValueError("unattended continuation did not reattach to resumed workflow")
        if step == "queued_ci" and not _instant(data["queued_at"]) < _instant(data["started_at"]):
            raise ValueError("queued CI has no observed wait")
    missing = sorted(CONTINUATION_STEPS - set(receipts))
    if missing:
        return {"status": "incomplete", "missing": missing}
    repair = receipts["mediated_repair"]["data"]
    successor = receipts["automatic_successor"]["data"]
    if (repair["ci_run_id"] != receipts["queued_ci"]["data"]["ci_run_id"] or
            successor["trigger"] != "automatic" or
            successor.get("source_operation_id") != common[3] or
            successor["successor_operation_id"] == common[3] or
            successor["verification_ref"] != repair["independent_verification_ref"] or
            not _instant(repair["observed_at"]) < _instant(successor["observed_at"]) or
            any(receipts[step]["data"]["workflow_id"] != receipts["workflow_loss"]["data"]["resumed_workflow_id"]
                for step in ("queued_ci", "token_refresh", "checkpoint_recovery", "mediated_repair",
                             "automatic_successor"))):
        raise ValueError("unattended repair, CI, verification or successor is disconnected")
    return {"status": "pass", "missing": []}


def freshness(frozen_updates, read_observations, limits):
    """Measure native event to first independently observed authorized read."""
    expected_count = limits["controlled_updates"]
    if len(frozen_updates) != expected_count:
        raise ValueError("frozen update count differs from the accepted sample")
    updates = {}
    for update in frozen_updates:
        identifier = update["update_id"]
        if not identifier or identifier in updates:
            raise ValueError("duplicate or empty frozen update ID")
        updates[identifier] = update
    if len({update["provider"] for update in frozen_updates}) < 2:
        raise ValueError("sample requires two providers")

    reads = {}
    for observation in read_observations:
        identifier = observation["update_id"]
        if identifier not in updates or identifier in reads:
            raise ValueError("unknown or duplicated authorized read")
        reads[identifier] = observation

    missing = sorted(updates.keys() - reads.keys())
    unavailable = []
    lags = {}
    for identifier, observation in reads.items():
        update = updates[identifier]
        if (observation.get("revision") != update["revision"] or
                observation.get("authorized") is not True or not observation.get("read_at") or
                not update.get("source_at")):
            unavailable.append(identifier)
            continue
        lag = (_instant(observation["read_at"]) - _instant(update["source_at"])).total_seconds() / 60
        if lag < 0:
            unavailable.append(identifier)
        else:
            lags[identifier] = lag

    times = [_instant(update["source_at"]) for update in frozen_updates if update.get("source_at")]
    span_hours = ((max(times) - min(times)).total_seconds() / 3600
                  if len(times) == expected_count else None)
    p95 = (sorted(lags.values())[math.ceil(0.95 * expected_count) - 1]
           if len(lags) == expected_count else None)
    status = ("incomplete" if missing or span_hours is None or span_hours < limits["minimum_observation_hours"]
              else "unavailable" if unavailable
              else "pass" if p95 <= limits["freshness_p95_minutes"] else "fail")
    return {"status": status, "expected": expected_count, "matched": len(lags),
            "missing": missing, "unavailable": sorted(unavailable), "lag_minutes": lags,
            "span_hours": span_hours, "p95_minutes": p95}


def billing_amount(value):
    try:
        if not isinstance(value, str) or not 1 <= len(value) <= 64:
            raise ValueError
        parsed = Decimal(value)
        if (not parsed.is_finite() or parsed < 0 or parsed > 10 ** 10 or
                abs(parsed.as_tuple().exponent) > 64):
            raise ValueError
        return parsed
    except (InvalidOperation, ValueError) as error:
        raise ValueError("billing amount must be bounded nonnegative decimal USD") from error


def operating_bounds(observations, approved_limits, *, verified_estimate=None):
    """Preserve known violations without accepting incomplete or unapproved bounds."""
    queries = observations.get("query_seconds")
    jobs = observations.get("jobs")
    storage = observations.get("storage_gib_per_cell")
    cost = observations.get("cost_usd")
    if verified_estimate is not None and (
            not isinstance(cost, dict) or cost.get("estimate") != verified_estimate):
        raise ValueError("operating estimate differs from independently verified calculation")
    if not approved_limits.get("approved"):
        return {"status": "unavailable", "query_seconds": None, "cost_usd": cost}
    ordered = sorted(_number(item) for item in queries or [])
    query_distribution = ({"count": len(ordered), "p95": ordered[math.ceil(0.95 * len(ordered)) - 1],
                           "max": ordered[-1]} if ordered else None)
    limits = approved_limits["limits"]
    violations = [_number(item) > limits["incremental_storage_gib_per_cell"] for item in storage or []]
    cpu_complete = True
    estimate_current = verified_estimate is not None
    for job in jobs or []:
        capacity = None
        if "cpu_capacity" in job:
            import worker_cpu_source
            capacity = worker_cpu_source.validate_measurement(job["cpu_capacity"])
            if job.get("vcpu") is not None and _number(job["vcpu"]) > capacity:
                raise ValueError("CPU peak exceeds the independently verified hardware capacity")
        if "vcpu_lower_bound" in job:
            lower_bound = _number(job["vcpu_lower_bound"])
            if capacity is not None and lower_bound > capacity:
                raise ValueError("CPU lower bound exceeds the independently verified hardware capacity")
            if job["vcpu"] is not None and lower_bound > _number(job["vcpu"]):
                raise ValueError("CPU peak is below its independently measured lower bound")
            violations.append(lower_bound > limits["worker_vcpu_per_job"])
        if job["vcpu"] is not None:
            violations.append(_number(job["vcpu"]) > limits["worker_vcpu_per_job"])
        elif capacity is None or capacity > limits["worker_vcpu_per_job"]:
            cpu_complete = False
        violations.append(_number(job["memory_mib"]) > limits["worker_memory_mib_per_job"])
    if isinstance(cost, dict) and cost.get("basis"):
        violations.extend(_number(cost[field]) > limits["total_incremental_budget_usd"]
                          for field in ("estimate", "billed") if cost.get(field) is not None)
        if "billed_lower_bound_usd" in cost:
            lower_bound = billing_amount(cost["billed_lower_bound_usd"])
            if cost.get("billed") is not None and lower_bound > Decimal(str(_number(cost["billed"]))):
                raise ValueError("billed cost is below independently observed actual charges")
            violations.append(lower_bound > Decimal(str(_number(limits["total_incremental_budget_usd"]))))
            if verified_estimate is not None and lower_bound > Decimal(str(verified_estimate)):
                estimate_current = False
        if (verified_estimate is not None and cost.get("billed") is not None and
                _number(cost["billed"]) > verified_estimate):
            estimate_current = False
    exceeded = any(violations)
    if (not queries or not jobs or not cpu_complete or
            not storage or not isinstance(cost, dict) or
            cost.get("estimate") is None or
            (not estimate_current if verified_estimate is not None else cost.get("billed") is None) or
            not cost.get("basis")):
        return {"status": "fail" if exceeded else "unavailable", "query_seconds": query_distribution, "cost_usd": cost}
    return {"status": "fail" if exceeded else "pass",
            "query_seconds": query_distribution, "cost_usd": cost}


def _evidence_check(entry, required, predicate):
    if not isinstance(entry, dict) or any(entry.get(field) is None for field in required):
        return "unavailable"
    return "pass" if predicate(entry) else "fail"


def recovery(observations, required_db_clients):
    """Assess separate source, DB, lifecycle and policy observations, never a claimed result."""
    if not required_db_clients or len(required_db_clients) != len(set(required_db_clients)):
        raise ValueError("pin every deployed DB client before evaluating renewal")
    b1 = observations.get("b1")
    b1_fields = ("native", "sealed", "exported", "served", "b2_native", "manifest_acknowledged",
                 "pinned_mapper", "stale_generation_denied", "duplicate_count")
    checks = {"sealed_b1": _evidence_check(
        b1, b1_fields,
        lambda data: (bool(data["native"]) and data["native"] == data["sealed"] ==
                      data["exported"] == data["served"] and data["b2_native"] != data["native"] and
                      data["manifest_acknowledged"] is True and data["pinned_mapper"] is True and
                      data["stale_generation_denied"] is True and data["duplicate_count"] == 0))}
    outage = observations.get("source_outage")
    checks["source_outage"] = _evidence_check(
        outage, ("duration_minutes", "checkpoint_restored", "all_updates_reconciled", "duplicate_count"),
        lambda data: (_number(data["duration_minutes"]) > 15 and data["checkpoint_restored"] is True and
                      data["all_updates_reconciled"] is True and data["duplicate_count"] == 0))
    revoked = observations.get("revocation")
    checks["revocation"] = _evidence_check(
        revoked, ("before_epoch", "after_epoch", "barrier_observed", "late_pages_discarded",
                  "read_denied", "writes_after", "provider_calls_after"),
        lambda data: (data["before_epoch"] != data["after_epoch"] and data["barrier_observed"] is True and
                      data["late_pages_discarded"] is True and data["read_denied"] is True and
                      data["writes_after"] == 0 and data["provider_calls_after"] == 0))
    clients = observations.get("db_clients")
    if not isinstance(clients, dict) or set(clients) != set(required_db_clients):
        checks["iam_renewal"] = "unavailable"
    else:
        results = [_evidence_check(
            clients[name], ("old_token_age_minutes", "new_token_age_minutes", "fresh_sts",
                            "verified_tls", "password_fallback"),
            lambda data: (_number(data["old_token_age_minutes"]) > 15 and
                          _number(data["new_token_age_minutes"]) < 15 and data["fresh_sts"] is True and
                          data["verified_tls"] is True and data["password_fallback"] is False))
            for name in required_db_clients]
        checks["iam_renewal"] = ("fail" if "fail" in results else
                                  "unavailable" if "unavailable" in results else "pass")
    modes = observations.get("modes")
    mode_fields = ("off", "connector_only", "full", "invalid_rejected", "disabled_during_work")
    checks["optional_modes"] = _evidence_check(
        modes, mode_fields,
        lambda data: (data["off"] == {"provider_calls": 0, "new_optional_resources": 0} and
                      data["connector_only"] == {"profile_available": True, "insights_resources": 0,
                                                 "db_clients": 0} and
                      data["full"] == {"grants_checked": True, "collection_available": True} and
                      data["invalid_rejected"] is True and data["disabled_during_work"] is True))
    profile = observations.get("profile")
    checks["profile_and_holds"] = _evidence_check(
        profile, ("expected_edited", "after_reenable", "holds_before", "holds_after",
                  "shared_before", "shared_after"),
        lambda data: (bool(data["expected_edited"]) and data["expected_edited"] == data["after_reenable"] and
                      data["holds_before"] == data["holds_after"] and
                      data["shared_before"] == data["shared_after"]))
    finalization = observations.get("finalization")
    if not isinstance(finalization, dict) or set(finalization) != {"failed", "aborted", "expired"}:
        checks["finalization"] = "unavailable"
    else:
        results = [_evidence_check(
            finalization[outcome], ("original_outcome", "attempted_while_off", "owned_absent",
                                   "foreign_and_holds_retained", "interrupted_resumed",
                                   "authority_loss_escalated", "failed_or_not_run_preserved"),
            lambda data: (data["original_outcome"] == outcome and data["attempted_while_off"] is True and
                          data["owned_absent"] is True and data["foreign_and_holds_retained"] is True and
                          data["interrupted_resumed"] is True and data["authority_loss_escalated"] is True and
                          data["failed_or_not_run_preserved"] is True))
            for outcome in ("failed", "aborted", "expired")]
        checks["finalization"] = ("fail" if "fail" in results else
                                   "unavailable" if "unavailable" in results else "pass")
    status = ("fail" if "fail" in checks.values() else "unavailable" if "unavailable" in checks.values()
              else "pass")
    return {"scope": "offline-evidence-evaluation", "status": status, "checks": checks}


def compatibility(observations, pinned):
    """Assess a second pinned upstream build, pre-provider gates and prior-image rollback."""
    pins = ("baseline_upstream", "candidate_upstream", "baseline_image", "candidate_image",
            "schema_manifest_sha256", "requirements_sha256", "connector_contract_sha256")
    if not isinstance(pinned, dict) or any(not pinned.get(name) for name in pins):
        raise ValueError("baseline and candidate revisions must be frozen before upgrade checks")
    if pinned["baseline_upstream"] == pinned["candidate_upstream"] or pinned["baseline_image"] == pinned["candidate_image"]:
        raise ValueError("the candidate must be a different pinned upstream and image")
    observed = observations.get("pins")
    checks = {"revision_pins": _evidence_check(
        observed, pins, lambda data: all(data[name] == pinned[name] for name in pins))}
    patches = observations.get("patches")
    patch_summary = None
    if not isinstance(patches, list) or not patches:
        checks["patch_comparison"] = "unavailable"
    else:
        complete = all(isinstance(patch, dict) and patch.get("patch_id") and
                       patch.get("status") in {"reused", "rebased", "conflicted"} and
                       patch.get("effort_minutes") is not None and patch.get("resolved") is not None
                       for patch in patches)
        if not complete:
            checks["patch_comparison"] = "unavailable"
        else:
            identifiers = [patch["patch_id"] for patch in patches]
            patch_summary = {"reused": sum(patch["status"] == "reused" for patch in patches),
                             "rebased": sum(patch["status"] == "rebased" for patch in patches),
                             "conflicted": sum(patch["status"] == "conflicted" for patch in patches),
                             "effort_minutes": sum(_number(patch["effort_minutes"]) for patch in patches)}
            checks["patch_comparison"] = ("pass" if len(set(identifiers)) == len(identifiers) and
                                          all(patch["resolved"] is True for patch in patches) else "fail")
    negatives = observations.get("negative_admission")
    for name in ("missing_schema", "incompatible_schema", "missing_guard", "incompatible_connector"):
        attempt = negatives.get(name) if isinstance(negatives, dict) else None
        checks[name] = _evidence_check(
            attempt, ("result", "provider_calls", "writes", "fallback_used"),
            lambda data: (data["result"] == "migration_required" and data["provider_calls"] == 0 and
                          data["writes"] == 0 and data["fallback_used"] is False))
    migrated = observations.get("migrated")
    checks["migrated_dml"] = _evidence_check(
        migrated, ("migration_role_applied", "receipt_sha256", "first_scope_dml",
                   "new_scope_dml", "worker_ddl_used"),
        lambda data: (data["migration_role_applied"] is True and
                      data["receipt_sha256"] == pinned["schema_manifest_sha256"] and
                      data["first_scope_dml"] is True and data["new_scope_dml"] is True and
                      data["worker_ddl_used"] is False))
    ddl = observations.get("worker_ddl")
    checks["worker_ddl"] = _evidence_check(
        ddl, ("create", "alter", "drop", "schema_unchanged"),
        lambda data: (all(data[action] == "denied" for action in ("create", "alter", "drop")) and
                      data["schema_unchanged"] is True))
    rollback = observations.get("rollback")
    checks["rollback"] = _evidence_check(
        rollback, ("restored_image", "profile_before", "profile_after", "evidence_before",
                   "evidence_after", "shared_before", "shared_after", "read_compatible", "evidence_ref"),
        lambda data: (data["restored_image"] == pinned["baseline_image"] and
                      bool(data["evidence_ref"]) and
                      bool(data["profile_before"]) and data["profile_before"] == data["profile_after"] and
                      bool(data["evidence_before"]) and data["evidence_before"] == data["evidence_after"] and
                      bool(data["shared_before"]) and data["shared_before"] == data["shared_after"] and
                      data["read_compatible"] is True))
    status = ("fail" if "fail" in checks.values() else "unavailable" if "unavailable" in checks.values()
              else "pass")
    return {"scope": "offline-evidence-evaluation", "status": status, "checks": checks,
            "patch_comparison": patch_summary}


def _same_bytes(before, after):
    try:
        original = base64.b64decode(before, validate=True)
        current = base64.b64decode(after, validate=True)
    except (TypeError, ValueError, binascii.Error):
        return False
    return original == current


def isolation(observations, pinned):
    """Compare independently observed routes, policy barriers and exact shared bytes."""
    if not isinstance(pinned, dict) or not isinstance(pinned.get("scopes"), list):
        raise ValueError("frozen isolation scopes are required")
    scopes = pinned["scopes"]
    if (len(scopes) < 4 or not pinned.get("collision_id") or not pinned.get("descriptor_sha256") or
            any(not all(scope.get(key) for key in ("scope_key", "tenant_id", "project_id", "realm_id",
                                                      "cell_id", "source_connection_id", "visibility"))
                for scope in scopes) or
            len({scope["scope_key"] for scope in scopes}) != len(scopes) or
            len({scope["cell_id"] for scope in scopes}) != len(scopes) or
            len({scope["tenant_id"] for scope in scopes}) < 2 or
            not any(len({scope["project_id"] for scope in scopes if scope["tenant_id"] == tenant}) >= 2
                    for tenant in {scope["tenant_id"] for scope in scopes}) or
            not any(first["tenant_id"] == second["tenant_id"] and
                    first["project_id"] == second["project_id"] and
                    {first["visibility"], second["visibility"]} == {"shared", "private"}
                    for first in scopes for second in scopes)):
        raise ValueError("freeze two tenants, two same-tenant Projects and a shared/private cell pair")
    routes = observations.get("routes")
    if not isinstance(routes, list) or len(routes) != len(scopes):
        route_result = "unavailable"
    else:
        by_key = {route.get("scope_key"): route for route in routes if isinstance(route, dict)}
        route_result = "fail" if len(by_key) != len(scopes) or set(by_key) != {s["scope_key"] for s in scopes} else "pass"
        for scope in scopes:
            route = by_key.get(scope["scope_key"])
            if not route:
                continue
            identity = route.get("identity")
            if (not isinstance(identity, list) or len(identity) != 6 or
                    identity[:3] != [scope["tenant_id"], scope["project_id"], scope["source_connection_id"]] or
                    identity[4] != pinned["collision_id"] or not identity[3] or not identity[5] or
                    route.get("cell_id") != scope["cell_id"] or route.get("realm_id") != scope["realm_id"] or
                    route.get("visibility") != scope["visibility"] or
                    route.get("scope_checked_before_raw_write") is not True or
                    route.get("policy_checked_before_response") is not True):
                route_result = "fail"
    checks = {"cell_and_identity_routes": route_result}
    checks["concurrent_collection"] = _evidence_check(
        observations.get("concurrency"), ("overlap_observed", "max_active_jobs"),
        lambda data: data["overlap_observed"] is True and data["max_active_jobs"] == 2)
    negative = observations.get("negative")
    for name in ("forged_route", "foreign_tenant", "same_tenant_project", "private_influence", "stale_policy"):
        attempt = negative.get(name) if isinstance(negative, dict) else None
        checks[name] = _evidence_check(
            attempt, ("result", "raw_writes", "released_bytes", "shared_mutations"),
            lambda data: (data["result"] == "denied" and data["raw_writes"] == 0 and
                          data["released_bytes"] == 0 and data["shared_mutations"] == 0))
    graph = observations.get("policy_graph")
    checks["policy_graph"] = _evidence_check(
        graph, ("descriptor_sha256", "current_epoch", "closure_verified", "private_in_shared",
                "response_rechecked"),
        lambda data: (data["descriptor_sha256"] == pinned["descriptor_sha256"] and
                      bool(data["current_epoch"]) and data["closure_verified"] is True and
                      data["private_in_shared"] == 0 and data["response_rechecked"] is True))
    revocation = observations.get("revocation")
    checks["revocation_barrier"] = _evidence_check(
        revocation, ("before_epoch", "after_epoch", "barrier_observed", "read_denied",
                     "released_bytes", "raw_writes_after", "pre_release_rechecked"),
        lambda data: (data["before_epoch"] != data["after_epoch"] and
                      data["after_epoch"] == graph.get("current_epoch") and
                      data["barrier_observed"] is True and data["read_denied"] is True and
                      data["released_bytes"] == 0 and data["raw_writes_after"] == 0 and
                      data["pre_release_rechecked"] is True)) if isinstance(graph, dict) else "unavailable"
    storage = observations.get("storage_denials")
    for name in ("db", "s3", "kms"):
        attempt = storage.get(name) if isinstance(storage, dict) else None
        checks[name + "_denial"] = _evidence_check(
            attempt, ("workload_role", "result", "foreign_bytes", "foreign_writes"),
            lambda data: (bool(data["workload_role"]) and data["result"] == "denied" and
                          data["foreign_bytes"] == 0 and data["foreign_writes"] == 0))
    shared = observations.get("shared_publication")
    shared_fields = ("before_bytes_base64", "after_bytes_base64", "before_status", "after_status",
                     "before_pointer", "after_pointer", "before_coverage", "after_coverage",
                     "before_freshness", "after_freshness", "private_rejected")
    checks["shared_publication"] = _evidence_check(
        shared, shared_fields,
        lambda data: (_same_bytes(data["before_bytes_base64"], data["after_bytes_base64"]) and
                      data["before_status"] == data["after_status"] and
                      data["before_pointer"] == data["after_pointer"] and
                      data["before_coverage"] == data["after_coverage"] and
                      data["before_freshness"] == data["after_freshness"] and
                      data["private_rejected"] is True))
    status = ("fail" if "fail" in checks.values() else "unavailable" if "unavailable" in checks.values()
              else "pass")
    return {"scope": "offline-evidence-evaluation", "status": status, "checks": checks}


def _load_document(path, label):
    try:
        document = json.loads(path.read_text())
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{label} is missing or invalid JSON") from error
    if not isinstance(document, dict):
        raise ValueError(f"{label} must be a JSON object")
    return document


COMPONENTS = ("gateway", "connector", "collector", "schema", "mapper", "configuration")


def _pilot_pins(manifest):
    pins = {field: manifest.get(field) for field in ("source_revision", "definition_revision",
                                                      "run_id", "run_attempt")}
    components = manifest.get("component_digests")
    if any(not isinstance(pins[field], str) or not pins[field].isdecimal() or len(pins[field]) > 20 or int(pins[field]) == 0
           for field in ("run_id", "run_attempt")):
        raise ValueError("numeric workflow run and attempt pins are required")
    if (any(not isinstance(value, str) or not value for value in pins.values()) or
            not isinstance(components, dict) or set(components) != set(COMPONENTS) or
            any(not isinstance(value, str) or len(value) != 64 or
                any(character not in "0123456789abcdef" for character in value)
                for value in components.values())):
        raise ValueError("source, workflow, run and component pins are required")
    return {**pins, "component_digests": components}


def required_pilot_criteria(plan):
    rows = plan.get("criteria")
    if not isinstance(rows, list) or not rows or any(
            not isinstance(row, dict) or not isinstance(row.get("criterion_id"), str)
            or not row["criterion_id"] or not isinstance(row.get("scenario_id"), str)
            or not row["scenario_id"] or not isinstance(row.get("story"), str)
            for row in rows):
        raise ValueError("acceptance plan has no valid criterion inventory")
    required = {row["criterion_id"]: row for row in rows if row["story"] != "S08"}
    if len(required) != sum(row["story"] != "S08" for row in rows):
        raise ValueError("acceptance plan repeats a required criterion")
    for criterion_id, selector in (("S07-AC-02", "test_integrated_recovery"),
                                   ("S07-AC-03", "test_compatibility_recovery"),
                                   ("S07-AC-04", "test_end_to_end_isolation"),
                                   ("S09-AC-03", "test_failed_build_retry")):
        row = required.get(criterion_id)
        if row is not None and (row.get("story") != criterion_id[:3] or
                row.get("scenario_id") != "SCN-" + criterion_id[-2:] or
                row.get("scenario_kind") != ("automatic-e2e" if criterion_id.startswith("S07")
                                            else "automatic-integration") or
                row.get("scenario_reference") !=
                "modules/insights/tests/devlake_poc/test_" + criterion_id[:3].lower() +
                ".py::" + selector):
            raise ValueError("original recovery or failed-build criterion differs from frozen mapping")
    return required


def required_closure_criteria(plan):
    pilot = required_pilot_criteria(plan)
    rows = plan["criteria"]
    closure = {row["criterion_id"]: row for row in rows}
    if (len(pilot) != 46 or len(rows) != 49 or len(closure) != 49 or
            sum(row["story"] == "S08" for row in rows) != 3 or
            sum(row["story"] == "S14" for row in rows) != 5 or
            sum(row["story"] not in ("S08", "S14") for row in rows) != 41):
        raise ValueError("closure acceptance inventory is incomplete or repeated")
    return closure


def _s09_clean_build_receipt(observation, row):
    measured = observation.get("observations")
    measured = measured.get("clean_build") if isinstance(measured, dict) else None
    if (observation.get("observer") != "independent-clean-build-source" or
            observation.get("evidence_ref") != row.get("scenario_reference") or
            not isinstance(measured, dict) or
            measured.get("scope") != "two-independent-clean-workspace-builds" or
            not isinstance(measured.get("runs"), list)):
        raise ValueError("S09 clean-build source or oracle is missing")
    runs = measured["runs"]
    if (observation["outcome"] == "pass" and (len(runs) != 2 or "failed_build" in measured) or
            observation["outcome"] == "fail" and
            (len(runs) > 1 or measured.get("failed_build") != len(runs) + 1) or
            observation["outcome"] not in ("pass", "fail")):
        raise ValueError("S09 clean-build outcome differs from inspected workspaces")
    for images in runs:
        if not isinstance(images, dict) or set(images) != {"api", "worker"}:
            raise ValueError("S09 clean-build component inspection is incomplete")
        if (not isinstance(images["api"], dict) or not isinstance(images["worker"], dict)):
            raise ValueError("S09 clean-build component inspection is incomplete")
        if images["api"].get("digest") == images["worker"].get("digest"):
            raise ValueError("S09 clean-build components are not separate")
        for image in images.values():
            if (not isinstance(image, dict) or
                    set(image) != {"digest", "schema_sha256", "patches_sha256", "upstream", "platform", "runtime"} or
                    not isinstance(image["digest"], str) or
                    not re.fullmatch(r"sha256:[0-9a-f]{64}", image["digest"]) or
                    not isinstance(image["schema_sha256"], str) or
                    not re.fullmatch(r"[0-9a-f]{64}", image["schema_sha256"]) or
                    not isinstance(image["patches_sha256"], str) or
                    not re.fullmatch(r"[0-9a-f]{64}", image["patches_sha256"]) or
                    not isinstance(image["upstream"], str) or not image["upstream"] or
                    not isinstance(image["platform"], str) or not image["platform"]):
                raise ValueError("S09 clean-build component inspection is incomplete")
        if images["api"]["patches_sha256"] != images["worker"]["patches_sha256"]:
            raise ValueError("S09 clean-build patch inventories differ")
        if images["api"]["runtime"] != {"no_dsn_health": True,
                                        "linked_provider_functions": 3, "linked_symbols": 3,
                                        "linked_function_names": ["plugins/github/api.RemoteScopes",
                                                                  "plugins/jira/api.RemoteScopes",
                                                                  "adp/providers.Discover"]} or \
                images["worker"]["runtime"] != {"verify_package": True,
                                                 "linked_extractors": 2, "linked_symbols": 2}:
            raise ValueError("S09 clean-build runtime probes are missing")
    if len(runs) == 2 and any(runs[0][component][field] != runs[1][component][field]
                              for component in ("api", "worker")
                              for field in ("schema_sha256", "patches_sha256", "upstream", "platform")):
        raise ValueError("S09 clean-build source pins differ across workspaces")


def _s09_failed_build_retry_receipt(observation, row, manifest, read_receipt):
    reference = manifest.get("criteria", {}).get("S09-AC-01")
    if not isinstance(reference, dict) or not isinstance(reference.get("ref"), str):
        raise ValueError("S09 failed build has no pinned clean-build predecessor")
    try:
        clean_raw = read_receipt(reference["ref"])
        clean = json.loads(clean_raw)
    except (OSError, KeyError, TypeError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("S09 failed build has no clean-build readback") from error
    if (not isinstance(clean, dict) or not isinstance(clean_raw, bytes) or
            hashlib.sha256(clean_raw).hexdigest() != reference.get("sha256") or
            any(clean.get(field) != observation.get(field) for field in _pilot_pins(manifest)) or
            clean.get("criterion_id") != "S09-AC-01"):
        raise ValueError("S09 failed build differs from clean-build predecessor")
    _s09_clean_build_receipt(clean, {"scenario_reference":
                             "modules/insights/tests/devlake_poc/test_s09.py::test_source_build"})
    native_reference = manifest.get("native_receipt")
    if not isinstance(native_reference, dict) or not isinstance(native_reference.get("ref"), str):
        raise ValueError("S09 build retry has no native repair predecessor")
    try:
        native_raw = read_receipt(native_reference["ref"])
        native = json.loads(native_raw)
    except (KeyError, OSError, TypeError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("S09 native repair readback is unavailable") from error
    observed = native.get("observations") if isinstance(native, dict) else None
    repair = observed.get("fixture_operation") if isinstance(observed, dict) else None
    invocation = repair.get("invocation_sha256") if isinstance(repair, dict) else None
    if (not isinstance(native_raw, bytes) or not isinstance(native, dict) or
            hashlib.sha256(native_raw).hexdigest() != native_reference.get("sha256") or
            any(native.get(field) != value for field, value in _pilot_pins(manifest).items()) or
            not isinstance(invocation, str) or not re.fullmatch(r"[0-9a-f]{64}", invocation)):
        raise ValueError("S09 build retry differs from pinned native operation")
    from s09_build_source import retry_receipt
    expected = retry_receipt(clean, {"criteria": [row]}, invocation)
    if observation != expected:
        raise ValueError("S09 failed build or successful retry is uncorrelated")


def _s07_recovery_receipt(observation, row, manifest, read_receipt):
    reference = manifest.get("native_receipt")
    if not isinstance(reference, dict) or not isinstance(reference.get("ref"), str):
        raise ValueError("S07 recovery has no pinned native readback")
    try:
        raw = read_receipt(reference["ref"])
        native = json.loads(raw)
    except (KeyError, OSError, TypeError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("S07 native readback is unavailable") from error
    if (not isinstance(raw, bytes) or not isinstance(native, dict) or
            hashlib.sha256(raw).hexdigest() != reference.get("sha256") or
            any(native.get(field) != value for field, value in _pilot_pins(manifest).items())):
        raise ValueError("S07 native readback differs from the campaign")
    observed = native.get("observations")
    observed = observed if isinstance(observed, dict) else {}
    measured = observation.get("observations")
    measured = measured.get("native_recovery") if isinstance(measured, dict) else None
    import recovery_scenario
    repair = observed.get("fixture_operation")
    if (observation.get("observer") != "independent-native-recovery-source" or
            observation.get("evidence_ref") != row.get("scenario_reference") or
            observation.get("outcome") != "pass" or not isinstance(measured, dict) or
            not isinstance(repair, dict) or
            observed.get("recovery_scenario") != recovery_scenario.receipt(repair) or
            any(repair.get(field) != manifest.get({"campaign_run_id": "run_id",
                                                    "campaign_run_attempt": "run_attempt"}.get(field, field))
                for field in recovery_scenario.PIN_FIELDS) or
            measured.get("fixture_operation") != repair or
            measured.get("recovery_scenario") != observed.get("recovery_scenario") or
            measured.get("checkpoint") != observed.get("checkpoint") or
            not isinstance(measured.get("qualification"), dict) or
            measured["qualification"].get("status") != "pass" or
            measured["qualification"].get("scenario") != row.get("scenario_id") or
            not isinstance(measured.get("checkpoint"), dict) or
            measured["qualification"].get("batch_count") != measured["checkpoint"].get("window_count") or
            any(not isinstance(measured["checkpoint"].get(field), str) or
                not re.fullmatch(r"[0-9a-f]{64}", measured["checkpoint"][field]) or
                measured["qualification"].get(field) != measured["checkpoint"][field]
                for field in ("checkpoint_sha256", "report_sha256"))):
        raise ValueError("S07 recovery, compatibility or isolation is not correlated")


def _s09_publication_receipt(observation, row):
    measured = observation.get("observations")
    measured = measured.get("publication_measurement") if isinstance(measured, dict) else None
    registry = measured.get("observations") if isinstance(measured, dict) else None
    registry = registry.get("publication_registry") if isinstance(registry, dict) else None
    if (observation.get("observer") != "independent-publication-source" or
            observation.get("evidence_ref") != row.get("scenario_reference") or
            observation.get("outcome") not in ("pass", "not-run") or
            not isinstance(measured, dict) or
            measured.get("scope") != "live-source-measurement" or
            measured.get("phase") != "publication" or
            measured.get("source_revision") != observation.get("source_revision") or
            not isinstance(registry, dict) or
            registry.get("scope") != "independent-ecr-oci-content-inspection"):
        raise ValueError("S09 publication lacks a protected independent readback")
    _instant(measured.get("observed_at"))
    images, sources = registry.get("images"), registry.get("publisher_sources")
    if (not isinstance(images, dict) or set(images) != {"api", "worker"} or
            not isinstance(sources, dict) or set(sources) != {"api", "worker"}):
        raise ValueError("S09 publication readback lacks both independently checked images")
    for component in ("api", "worker"):
        image, source = images[component], sources[component]
        if (not isinstance(image, dict) or not isinstance(source, dict) or
                not isinstance(image.get("image_digest"), str) or
                not re.fullmatch(r"sha256:[0-9a-f]{64}", image["image_digest"]) or
                not isinstance(image.get("manifest_sha256"), str) or
                image["manifest_sha256"] != image["image_digest"][7:] or
                not isinstance(image.get("schema_sha256"), str) or
                not re.fullmatch(r"[0-9a-f]{64}", image["schema_sha256"]) or
                image.get("content") != {
                    "scope": "independent-ecr-oci-content-inspection",
                    "image_digest": image["image_digest"],
                    "schema_sha256": image["schema_sha256"],
                } or
                not isinstance(source.get("artifact_id"), str) or
                not source["artifact_id"].isdecimal() or source["artifact_id"] == "0" or
                not isinstance(source.get("sha256"), str) or
                not re.fullmatch(r"[0-9a-f]{64}", source["sha256"]) or
                type(source.get("run_id")) is not int or source["run_id"] <= 0 or
                type(source.get("run_attempt")) is not int or source["run_attempt"] <= 0):
            raise ValueError("S09 publication image contents or publisher provenance differ")
    if images["api"]["image_digest"] == images["worker"]["image_digest"]:
        raise ValueError("S09 publication component digests are not distinct")
    preflight = registry.get("preflight")
    if observation["outcome"] == "pass":
        if (not isinstance(preflight, dict) or
                preflight.get("scope") != "independent-ledger-prepublication" or
                preflight.get("pilot_id") != "devlake-" + observation["source_revision"] or
                not isinstance(preflight.get("ledger_sha256"), str) or
                not re.fullmatch(r"[0-9a-f]{64}", preflight["ledger_sha256"]) or
                not isinstance(preflight.get("components"), dict) or
                set(preflight["components"]) != {"api", "worker"}):
            raise ValueError("S09 publication pass has no independent pre-publication ledger proof")
        for component in ("api", "worker"):
            proof = preflight["components"][component]
            attestation = sources[component].get("preflight")
            recheck = sources[component].get("post_readback")
            if (not isinstance(proof, dict) or not isinstance(attestation, dict) or
                    not isinstance(recheck, dict) or
                    proof.get("image_digest") != images[component]["image_digest"] or
                    proof.get("artifact_id") != sources[component]["artifact_id"] or
                    proof.get("checked_at") != attestation.get("checked_at") or
                    proof.get("post_checked_at") != recheck.get("checked_at") or
                    attestation.get("pilot_id") != preflight["pilot_id"] or
                    attestation.get("ledger_sha256") != preflight["ledger_sha256"] or
                    any(recheck.get(field) != attestation.get(field) for field in
                        ("pilot_id", "ledger_table", "ledger_sha256", "operator"))):
                raise ValueError("S09 publication pass differs from publisher preflight")
            if not (_instant(proof["checked_at"]) <= _instant(proof["post_checked_at"]) <=
                    _instant(measured["observed_at"])):
                raise ValueError("S09 publication preflight postdates independent observation")
    elif preflight is not None:
        raise ValueError("S09 publication outcome differs from qualified preflight")


def s02_evidence(manifest, read_receipt):
    """Re-evaluate S02 from independently read, campaign-pinned infrastructure receipts."""
    sources = manifest.get("s02_sources")
    if (not isinstance(sources, dict) or
            set(sources) != {"before", "after", "off", "connector-only", "collection"}):
        raise ValueError("S02 pinned infrastructure receipts are missing")
    documents = {}
    references = []
    for name, reference in sources.items():
        if (not isinstance(reference, dict) or
                not isinstance(reference.get("ref"), str) or not reference["ref"].isdecimal() or
                not isinstance(reference.get("sha256"), str) or
                not re.fullmatch(r"[a-f0-9]{64}", reference["sha256"])):
            raise ValueError("S02 pinned infrastructure receipt is invalid")
        references.append(reference["ref"])
        try:
            raw = read_receipt(reference["ref"])
        except (KeyError, OSError) as error:
            raise ValueError("S02 independent infrastructure readback is missing") from error
        if not isinstance(raw, bytes) or hashlib.sha256(raw).hexdigest() != reference["sha256"]:
            raise ValueError("S02 infrastructure readback digest differs")
        try:
            document = json.loads(raw)
        except (UnicodeError, json.JSONDecodeError) as error:
            raise ValueError("S02 infrastructure readback is invalid") from error
        expected_phase = "active" if name in ("before", "after") else "s02-mode"
        if (not isinstance(document, dict) or document.get("scope") != "live-source-measurement" or
                document.get("source_revision") != manifest.get("source_revision") or
                document.get("phase") != expected_phase or
                not isinstance(document.get("observations"), dict)):
            raise ValueError("S02 infrastructure source or release differs")
        documents[name] = document
    if len(set(references)) != len(references):
        raise ValueError("S02 requires separately dispatched infrastructure receipts")
    modes = {name: documents[name]["observations"].get("s02_mode")
             for name in ("off", "connector-only", "collection")}
    for name, measured in modes.items():
        flags = {"off": (False, False), "connector-only": (True, False),
                 "collection": (True, True)}[name]
        if (not isinstance(measured, dict) or
                measured.get("scope") != "selected-gateway-and-optional-mode-readback" or
                measured.get("mode") != name or
                not isinstance(measured.get("gateway_flags"), dict) or
                set(measured["gateway_flags"]) != {
                    "FEATURE_DEVLAKE_CONNECTORS_ENABLED", "DEVLAKE_COLLECTION_ENABLED"} or
                tuple(measured["gateway_flags"].get(field) for field in
                      ("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "DEVLAKE_COLLECTION_ENABLED")) != flags or
                not isinstance(measured.get("gateway_profile"), dict) or
                set(measured["gateway_profile"]) != {
                    "CONNECTOR_PROFILE_DISCOVERY_URL", "CONNECTOR_PROFILE_DISCOVERY_CONSUMER"} or
                (flags[0] and (not isinstance(measured["gateway_profile"]["CONNECTOR_PROFILE_DISCOVERY_URL"], str) or
                    not re.fullmatch(r"http://connector-api\.[a-z0-9-]+\.svc\.cluster\.local:8080/v1/profile-discovery",
                                     measured["gateway_profile"]["CONNECTOR_PROFILE_DISCOVERY_URL"]) or
                    not isinstance(measured["gateway_profile"]["CONNECTOR_PROFILE_DISCOVERY_CONSUMER"], str) or
                    not re.fullmatch(r"[A-Za-z0-9_-]{1,128}",
                                     measured["gateway_profile"]["CONNECTOR_PROFILE_DISCOVERY_CONSUMER"]))) or
                (not flags[0] and measured["gateway_profile"] != {
                    "CONNECTOR_PROFILE_DISCOVERY_URL": "", "CONNECTOR_PROFILE_DISCOVERY_CONSUMER": ""}) or
                not isinstance(measured.get("gateway_readback_sha256"), str) or
                not re.fullmatch(r"[a-f0-9]{64}", measured["gateway_readback_sha256"]) or
                measured.get("optional_workloads") != {
                    "connector": {"namespace_present": flags[0], "deployment_present": flags[0]},
                    "collection": {"namespace_present": flags[1], "deployment_present": flags[1]}}):
            raise ValueError("S02 Gateway and optional mode readback differs")
    if modes["connector-only"]["gateway_profile"] != modes["collection"]["gateway_profile"]:
        raise ValueError("S02 Gateway connector binding changed between modes")
    active = documents["after"]["observations"]
    cells = active.get("s02")
    sql = cells.get("sql") if isinstance(cells, dict) else None
    registrations = cells.get("cells") if isinstance(cells, dict) else None
    sql_cells = sql.get("cells") if isinstance(sql, dict) else None
    isolation = (isinstance(cells, dict) and
                 cells.get("scope") == "independent-cell-and-worker-readback" and
                 cells.get("source_revision") == manifest["source_revision"] and
                 isinstance(registrations, list) and len(registrations) == 2 and
                 isinstance(cells.get("pods"), list) and len(cells["pods"]) == 2 and
                 isinstance(sql, dict) and sql.get("scope") == "independent-cell-sql-and-acl-readback" and
                 isinstance(sql_cells, list) and len(sql_cells) == 2 and
                 all(isinstance(registered, dict) and isinstance(registrations[1 - index], dict) and
                     isinstance(item, dict) and isinstance(sql_cells[1 - index], dict) and
                     isinstance(item.get("worker_denial"), dict) and
                     registered.get("tenant_id") == registrations[0].get("tenant_id") and
                     registered.get("cell_id") != registrations[1 - index].get("cell_id") and
                     registered.get("project_id") != registrations[1 - index].get("project_id") and
                     registered.get("consumer") != registrations[1 - index].get("consumer") and
                     item.get("database") != sql_cells[1 - index].get("database") and
                     item.get("worker_denial", {}).get("foreign_database") == sql_cells[1 - index].get("database") and
                     item.get("cross_cell_connect_denied") is True and
                     isinstance(item.get("connection"), dict) and
                     item["connection"].get("verified_tls") is True and
                     item["worker_denial"].get("scope") == "worker-iam-foreign-database-connect-denied" and
                     isinstance(item["worker_denial"].get("worker_connection"), dict) and
                     item["worker_denial"]["worker_connection"].get("verified_tls") is True and
                     item["worker_denial"]["worker_connection"].get("database") == item.get("database") and
                     item.get("cell_id") == registered.get("cell_id")
                     for index, (item, registered) in enumerate(zip(sql_cells, registrations))) and
                 registrations[0].get("tenant_id") and
                 all(registered.get("project_id") and registered.get("consumer") and
                     registered.get("cell_id") for registered in registrations))
    comparison = None
    restarted_cell_id = manifest.get("s02_restarted_cell_id")
    if isinstance(restarted_cell_id, str) and restarted_cell_id:
        import infrastructure_source
        try:
            comparison = infrastructure_source.s02_compare_source_snapshots(
                documents["before"], documents["after"], restarted_cell_id)
        except (KeyError, TypeError, ValueError):
            pass
    return ({f"S02-AC-{index:02}": "not-run" for index in range(1, 6)}, comparison,
            {"cell_and_sql_denials": bool(isolation), "mode_flags_read_back": True,
             "gateway_service_identity_read_back": False, "restart_attributed": False,
             "all_deployed_clients_renewed": False})


def _criterion_document(manifest, required, read_receipt, phase, cleanup_measurement=None):
    criteria = manifest.get("criteria")
    if not isinstance(criteria, dict):
        raise ValueError(f"{phase} evidence missing {len(required)} required criteria")
    missing = sorted(set(required) - set(criteria))
    if missing:
        raise ValueError(f"{phase} evidence missing {len(missing)} required criteria (first: {missing[0]})")
    pins = _pilot_pins(manifest)
    if read_receipt is None:
        raise ValueError(f"independent {phase} observations are required before acceptance")
    results = {}
    reviewed = {}
    for criterion_id, row in required.items():
        reference = criteria[criterion_id]
        if (not isinstance(reference, dict) or not isinstance(reference.get("ref"), str) or
                not reference["ref"] or not isinstance(reference.get("sha256"), str)):
            raise ValueError(f"criterion {criterion_id} has no pinned readback")
        try:
            raw = read_receipt(reference["ref"])
        except (KeyError, OSError) as error:
            raise ValueError(f"criterion {criterion_id} independent readback is missing") from error
        if (not isinstance(raw, bytes) or
                hashlib.sha256(raw).hexdigest() != reference["sha256"]):
            raise ValueError(f"criterion {criterion_id} readback digest differs")
        try:
            observation = json.loads(raw)
        except (UnicodeError, json.JSONDecodeError) as error:
            raise ValueError(f"criterion {criterion_id} readback is invalid") from error
        if (not isinstance(observation, dict) or observation.get("criterion_id") != criterion_id or
                observation.get("scenario_id") != row["scenario_id"] or
                any(observation.get(field) != value for field, value in pins.items()) or
                not isinstance(observation.get("observer"), str) or not observation["observer"] or
                not isinstance(observation.get("evidence_ref"), str) or not observation["evidence_ref"] or
                observation.get("outcome") not in ("pass", "fail", "skipped", "not-run")):
            raise ValueError(f"criterion {criterion_id} readback provenance or outcome differs")
        execution = observation.get("observations", {}).get("scenario_execution") if isinstance(
            observation.get("observations"), dict) else None
        if (observation["observer"] == "controlled-scenario-runner" or execution is not None) and (
                not isinstance(execution, dict) or execution.get("scope") != "offline-contract" or
                execution.get("selector") != row.get("scenario_reference") or
                execution.get("status") not in ("pass", "fail", "skipped", "not-run") or
                observation["outcome"] != ("not-run" if execution["status"] == "pass" else execution["status"])):
            raise ValueError(f"criterion {criterion_id} offline scenario cannot earn a live outcome")
        if (criterion_id.startswith("S02-AC-") and observation["observer"] != "independent-cell-iam-source" and
                observation["outcome"] == "pass"):
            raise ValueError(f"criterion {criterion_id} has no independently checked S02 pass")
        if criterion_id.startswith("S02-AC-") and observation["observer"] == "independent-cell-iam-source":
            outcomes, comparison, partial_checks = s02_evidence(manifest, read_receipt)
            if (not isinstance(manifest.get("acceptance_mapping_sha256"), str) or
                    not re.fullmatch(r"[a-f0-9]{64}", manifest["acceptance_mapping_sha256"]) or
                    observation.get("requirement_revision") != manifest["acceptance_mapping_sha256"] or
                    observation["evidence_ref"] != row["scenario_reference"] or
                    observation.get("observations") != {
                        "s02_sources": manifest.get("s02_sources"), "continuity": comparison,
                        "partial_checks": partial_checks} or
                    observation["outcome"] != outcomes[criterion_id]):
                raise ValueError("S02 criterion differs from independently read infrastructure receipts")
        if criterion_id == "S08-AC-03":
            measured = observation.get("observations", {}).get("cleanup_measurement") if isinstance(
                observation.get("observations"), dict) else None
            if observation["observer"] == "independent-cleanup-source" and (
                    phase != "closure" or
                    observation["evidence_ref"] != row.get("scenario_reference") or
                    cleanup_measurement is None or measured != cleanup_measurement):
                raise ValueError("S08 cleanup criterion differs from independent readback")
            if observation["observer"] == "independent-cleanup-source":
                import shared_state_source
                if observation["outcome"] != shared_state_source.cleanup_outcome(
                        measured.get("observations", {}).get("cleanup", {})):
                    raise ValueError("S08 cleanup criterion differs from independent readback")
        if criterion_id == "S14-AC-04" and observation["observer"] == "independent-tool-cleanup-source":
            import infrastructure_source
            measured = observation.get("observations", {}).get("cleanup_measurement") if isinstance(
                observation.get("observations"), dict) else None
            if (observation["evidence_ref"] != row.get("scenario_reference") or
                    cleanup_measurement is None or measured != cleanup_measurement or
                    observation["outcome"] != infrastructure_source.tool_cleanup_criterion(
                        manifest, measured)["outcome"]):
                raise ValueError("S14 tool cleanup differs from independent readback")
        if criterion_id in ("S08-AC-01", "S08-AC-02") and (
                observation["observer"] == "independent-recommendation-review-source" or
                "recommendations" in observation.get("observations", {})):
            import recommendation_source
            reviewed[criterion_id] = observation["observations"]["recommendations"]
            recommendation_source.validate_receipt(observation, row, manifest, {"criteria": list(required.values())})
        if criterion_id == "S09-AC-01" and observation["observer"] != "controlled-scenario-runner":
            _s09_clean_build_receipt(observation, row)
        if criterion_id == "S09-AC-03" and (observation["observer"] == "independent-failed-build-retry-source" or
                                             "build_retry" in observation.get("observations", {})):
            _s09_failed_build_retry_receipt(observation, row, manifest, read_receipt)
        if criterion_id in ("S07-AC-02", "S07-AC-03", "S07-AC-04") and (
                observation["observer"] == "independent-native-recovery-source" or
                "native_recovery" in observation.get("observations", {})):
            _s07_recovery_receipt(observation, row, manifest, read_receipt)
        if criterion_id == "S09-AC-02" and observation["observer"] == "independent-publication-source":
            _s09_publication_receipt(observation, row)
        if criterion_id == "S01-AC-03" and observation["outcome"] == "pass":
            import measurement_plan
            measurement_plan.validate_receipt(observation, row, manifest)
        if criterion_id == "S01-AC-01" and observation["outcome"] == "pass":
            import evaluation_contract
            evaluation_contract.validate_receipt(observation, row, manifest)
        if criterion_id == "S01-AC-02" and (
                observation["observer"] == "independent-baseline-provider-fixture-source" or
                isinstance(observation.get("observations"), dict) and
                "provider_profile" in observation["observations"]):
            import provider_fixture_source
            provider_fixture_source.validate_receipt(observation, row, manifest)
        if criterion_id == "S14-AC-01" and (observation["observer"] ==
                "independent-seven-provider-profile-source" or
                isinstance(observation.get("observations"), dict) and
                "provider_profile" in observation["observations"]):
            import provider_fixture_source
            provider_fixture_source.validate_profile_receipt(observation, row, manifest)
        if criterion_id == "S14-AC-05" and (observation["observer"] ==
                "independent-seven-provider-supplement-source" or
                isinstance(observation.get("observations"), dict) and
                "provider_profile" in observation["observations"]):
            import provider_fixture_source
            provider_fixture_source.validate_supplement_receipt(observation, row, manifest, read_receipt)
        if criterion_id == "S14-AC-03" and (observation["observer"] ==
                "independent-normalized-collection-source" or
                isinstance(observation.get("observations"), dict) and
                "normalized_collection" in observation["observations"]):
            import collection_result_source
            collection_result_source.validate_provider_receipt(observation, row, manifest)
        if criterion_id.startswith(("S03-AC-", "S04-AC-")) and (observation["observer"] ==
                "independent-normalized-collection-source" or
                isinstance(observation.get("observations"), dict) and
                "normalized_collection" in observation["observations"]):
            import collection_result_source
            collection_result_source.validate_original_collection_receipt(observation, row, manifest)
        if criterion_id.startswith("S06-AC-") and (observation["observer"] ==
                "independent-result-projection-source" or
                isinstance(observation.get("observations"), dict) and
                "result_projection" in observation["observations"]):
            import served_result_source
            details = observation.get("observations")
            if (observation["observer"] != "independent-result-projection-source" or
                    observation["evidence_ref"] != row.get("scenario_reference") or
                    not isinstance(details, dict) or set(details) != {"result_projection"} or
                    observation["outcome"] != served_result_source.projection_outcome(
                        details["result_projection"], criterion_id, pins["source_revision"])):
                raise ValueError("S06 criterion differs from published API and CLI readback")
        if criterion_id.startswith("S13-AC-") and (observation["observer"] ==
                "independent-current-policy-source" or
                isinstance(observation.get("observations"), dict) and
                "current_policy" in observation["observations"]):
            import served_result_source
            details = observation.get("observations")
            if (observation["observer"] != "independent-current-policy-source" or
                    observation["evidence_ref"] != row.get("scenario_reference") or
                    not isinstance(details, dict) or set(details) != {"current_policy"} or
                    observation["outcome"] != served_result_source.policy_outcome(
                        details["current_policy"], criterion_id, pins["source_revision"])):
                raise ValueError("S13 criterion differs from current source policy readback")
        if criterion_id == "S07-AC-01" and observation["observer"] == "independent-operating-criterion-source":
            import operating_criterion_source
            operating_criterion_source.validate_receipt(observation, row, manifest)
        if criterion_id == "S10-AC-01" and (
                observation["observer"] in ("independent-jenkins-execution-source",
                                            "independent-two-provider-execution-source") or
                isinstance(observation.get("observations"), dict) and
                "discovery_execution" in observation["observations"]):
            import provider_fixture_source
            provider_fixture_source.validate_execution_receipt(observation, row, manifest)
        if criterion_id in ("S12-AC-01", "S12-AC-02", "S12-AC-03") and observation["outcome"] == "pass":
            import policy_realm_oracle
            policy_realm_oracle.validate_receipt(observation, row, manifest)
        operating_pass = (criterion_id == "S07-AC-01" and
                          observation["observer"] == "independent-operating-criterion-source")
        recovery_pass = (criterion_id in ("S07-AC-02", "S07-AC-03", "S07-AC-04") and
                         observation["observer"] == "independent-native-recovery-source")
        profile_pass = (criterion_id == "S14-AC-01" and
                        observation["observer"] == "independent-seven-provider-profile-source")
        normalized_pass = (criterion_id == "S14-AC-03" and
                           observation["observer"] == "independent-normalized-collection-source")
        supplement_pass = (criterion_id == "S14-AC-05" and
                           observation["observer"] == "independent-seven-provider-supplement-source")
        tool_cleanup_pass = (criterion_id == "S14-AC-04" and
                             observation["observer"] == "independent-tool-cleanup-source")
        cleanup_pass = (criterion_id == "S08-AC-03" and
                        observation["observer"] == "independent-cleanup-source")
        recommendation_pass = (criterion_id in ("S08-AC-01", "S08-AC-02") and
                               observation["observer"] == "independent-recommendation-review-source")
        result_pass = (criterion_id.startswith("S06-AC-") and
                       observation["observer"] == "independent-result-projection-source")
        policy_pass = (criterion_id.startswith("S13-AC-") and
                       observation["observer"] == "independent-current-policy-source")
        if observation["outcome"] == "pass" and not operating_pass and not recovery_pass and not profile_pass and not normalized_pass and not supplement_pass and not tool_cleanup_pass and not cleanup_pass and not recommendation_pass and not result_pass and not policy_pass and not (criterion_id.startswith("S02-AC-") and observation["observer"] == "independent-cell-iam-source") and criterion_id not in ("S01-AC-01", "S01-AC-03", "S09-AC-01", "S09-AC-02", "S09-AC-03", "S12-AC-01", "S12-AC-02", "S12-AC-03"):
            raise ValueError(f"criterion {criterion_id} has no independent live pass oracle")
        if observation["outcome"] == "pass" and criterion_id == "S09-AC-02" and observation["observer"] != "independent-publication-source":
            raise ValueError("S09 publication criterion has no independent live pass oracle")
        if observation["outcome"] == "pass" and criterion_id == "S09-AC-03" and observation["observer"] != "independent-failed-build-retry-source":
            raise ValueError("S09 failed-build criterion has no independent live pass oracle")
        results[criterion_id] = {"outcome": observation["outcome"], "scenario_id": row["scenario_id"],
                                 "evidence_ref": observation["evidence_ref"]}
    if reviewed:
        if set(reviewed) != {"S08-AC-01", "S08-AC-02"} or reviewed["S08-AC-01"] != reviewed["S08-AC-02"] or any(
                item["outcome"] != results[criterion_id]["outcome"] for criterion_id, item in
                reviewed["S08-AC-01"]["criteria"].items()):
            raise ValueError("reviewed recommendations differ from independently checked criterion results")
    counts = {outcome: sum(value["outcome"] == outcome for value in results.values())
              for outcome in ("pass", "fail", "skipped", "not-run")}
    summary = {"scope": "offline-evidence-evaluation", "phase": phase,
               "status": "pass" if counts["pass"] == len(required) else "fail",
               "independent_verification": "offline-only", "criteria": results,
               "required_passed": counts["pass"], "required_failed": counts["fail"],
               "required_skipped": counts["skipped"], "required_not_run": counts["not-run"],
               **pins}
    return summary


def _cleanup_readback(manifest, read_receipt, source_revision):
    """Verify the separately pinned finalized measurement in either consumer phase."""
    reference = manifest.get("delivery_cleanup_receipt")
    if (not isinstance(reference, dict) or not isinstance(reference.get("ref"), str) or
            not reference["ref"] or not isinstance(reference.get("sha256"), str) or
            read_receipt is None):
        raise ValueError("independent S08 cleanup readback is missing")
    try:
        raw = read_receipt(reference["ref"])
    except (KeyError, OSError) as error:
        raise ValueError("independent S08 cleanup readback is missing") from error
    if not isinstance(raw, bytes) or hashlib.sha256(raw).hexdigest() != reference["sha256"]:
        raise ValueError("independent S08 cleanup readback differs")
    try:
        cleanup = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("independent S08 cleanup readback is invalid") from error
    observed = cleanup.get("observations") if isinstance(cleanup, dict) else None
    artifact_cleanup = observed.get("cleanup") if isinstance(observed, dict) else None
    if (not isinstance(artifact_cleanup, dict) or
            cleanup.get("scope") != "live-source-measurement" or
            cleanup.get("phase") != "finalized" or
            artifact_cleanup.get("scope") != "registered-artifacts-only" or
            not isinstance(artifact_cleanup.get("states"), dict) or not artifact_cleanup["states"] or
            any(state not in ("absent", "held") for state in artifact_cleanup["states"].values()) or
            not isinstance(artifact_cleanup.get("pilot_id"), str) or not artifact_cleanup["pilot_id"] or
            not isinstance(artifact_cleanup.get("account_id"), str) or not re.fullmatch(r"[0-9]{12}", artifact_cleanup["account_id"]) or
            not isinstance(artifact_cleanup.get("region"), str) or not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", artifact_cleanup["region"]) or
            cleanup.get("source_revision") != source_revision):
        raise ValueError("independent S08 cleanup readback lacks finalized artifacts")
    try:
        _instant(cleanup.get("observed_at"))
    except ValueError as error:
        raise ValueError("independent S08 cleanup readback lacks finalized artifacts") from error
    return cleanup


def pilot_document(manifest, plan, read_receipt=None):
    """Evaluate exact external readbacks; this offline result is never live attestation."""
    cleanup = (_cleanup_readback(manifest, read_receipt, manifest.get("source_revision"))
               if "delivery_cleanup_receipt" in manifest else None)
    summary = _criterion_document(manifest, required_pilot_criteria(plan), read_receipt, "pilot",
                                  cleanup_measurement=cleanup)
    from jsonschema import Draft202012Validator
    schema = json.loads(Path(__file__).with_name("campaign.schema.json").read_text())
    if not Draft202012Validator({"$defs": schema["$defs"], "$ref": "#/$defs/pilot_summary"}).is_valid(summary):
        raise ValueError("pilot summary does not match campaign schema")
    return summary


def _closure_pilot_readback(manifest, plan, read_receipt, selected):
    reference = manifest.get("pilot_receipt")
    if "pilot_receipt" not in manifest:
        return None
    if (not isinstance(reference, dict) or not isinstance(reference.get("ref"), str) or
            not reference["ref"] or not isinstance(reference.get("sha256"), str) or
            not re.fullmatch(r"[a-f0-9]{64}", reference["sha256"]) or read_receipt is None):
        raise ValueError("independent pilot predecessor readback is missing")
    try:
        raw = read_receipt(reference["ref"])
    except (KeyError, OSError) as error:
        raise ValueError("independent pilot predecessor readback is missing") from error
    if not isinstance(raw, bytes) or hashlib.sha256(raw).hexdigest() != reference["sha256"]:
        raise ValueError("pilot predecessor readback digest differs")
    try:
        summary = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("pilot predecessor readback is invalid") from error
    if not isinstance(summary, dict) or _pilot_pins(summary) != _pilot_pins(selected):
        raise ValueError("pilot predecessor readback pins differ")
    native_pilot_artifact(summary, selected,
                          f"devlake-pilot-{selected['run_id']}-{selected['run_attempt']}", plan)
    return reference["sha256"]


def _closure_status(criteria, plan, pilot_digest, native_status):
    required = required_closure_criteria(plan)
    if (not isinstance(criteria, dict) or set(criteria) != set(required) or
            any(not isinstance(result, dict) or result.get("outcome") not in
                ("pass", "fail", "skipped", "not-run") for result in criteria.values()) or
            native_status not in (None, "pass", "fail", "incomplete") or
            pilot_digest is not None and (not isinstance(pilot_digest, str) or
                                          not re.fullmatch(r"[a-f0-9]{64}", pilot_digest))):
        raise ValueError("closure aggregation requires the exact verified result inventory")
    outcomes = {result["outcome"] for result in criteria.values()}
    missing = []
    if pilot_digest is None:
        missing.append("accepted-pilot-verdict")
    if criteria["S08-AC-03"]["outcome"] in ("skipped", "not-run"):
        missing.append("full-s08-cleanup")
    if outcomes & {"skipped", "not-run"}:
        missing.append("required-criterion-results")
    if native_status in (None, "incomplete"):
        missing.append("protected-final-machine-verdict")
    if "fail" in outcomes or native_status == "fail":
        return "fail", missing
    return ("incomplete" if missing else "pass"), missing


def closure_document(manifest, plan, read_receipt=None, native_snapshot=None, authority=None):
    """Derive closure only from independently verified criteria and native predicates."""
    required = required_closure_criteria(plan)
    pins = _pilot_pins(manifest)
    predecessors = {}
    for phase in ("pilot", "s08"):
        source = manifest.get(phase)
        selected = _pilot_pins(source) if isinstance(source, dict) else None
        if (selected is None or (phase == "s08" and selected["source_revision"] != pins["source_revision"]) or
                selected["component_digests"] != pins["component_digests"] or
                not isinstance(source.get("dispatch_revision"), str) or
                not re.fullmatch(r"[a-f0-9]{40}", source["dispatch_revision"])):
            raise ValueError(f"closure {phase} predecessor is missing or changed")
        predecessors[phase] = {**selected, "dispatch_revision": source["dispatch_revision"],
                               **({"provider_selection": source["provider_selection"]}
                                  if phase == "pilot" and "provider_selection" in source else {})}
    identities = {(item["run_id"], item["run_attempt"]) for item in (*predecessors.values(), pins)}
    if len(identities) != 3:
        raise ValueError("closure, pilot and S08 workflow attempts must be distinct")
    pilot_digest = _closure_pilot_readback(manifest, plan, read_receipt, predecessors["pilot"])
    cleanup = _cleanup_readback(manifest, read_receipt, predecessors["pilot"]["source_revision"])
    artifact_cleanup = cleanup["observations"]["cleanup"]
    if not isinstance(manifest.get("criteria"), dict) or set(manifest["criteria"]) != set(required):
        raise ValueError("closure evidence inventory differs from original criteria")
    evaluated = _criterion_document(manifest, required, read_receipt, "closure", cleanup_measurement=cleanup)
    receipt = {**evaluated,
               "pilot": predecessors["pilot"],
               "s08": predecessors["s08"], "cleanup_scope": artifact_cleanup["scope"]}
    if pilot_digest is not None:
        receipt["pilot_receipt_sha256"] = pilot_digest
    if native_snapshot is not None:
        if (not isinstance(native_snapshot, dict) or
                any(native_snapshot.get(field) != pins[field] for field in
                    ("source_revision", "definition_revision", "run_id", "run_attempt")) or
                not isinstance(native_snapshot.get("acceptance_mapping"), dict) or
                native_snapshot["acceptance_mapping"].get("mapping_sha256") !=
                manifest.get("acceptance_mapping_sha256")):
            raise ValueError("closure native snapshot differs from selected campaign")
        receipt["closure_native"] = native_snapshot
        import closure_native_source
        receipt["native_evaluation"] = closure_native_source.evaluate(manifest, native_snapshot, authority)
    receipt["status"], receipt["missing_live_proof"] = _closure_status(
        receipt["criteria"], plan, pilot_digest, receipt.get("native_evaluation", {}).get("status"))
    if receipt["status"] == "pass":
        receipt.update(scope="live-evidence-evaluation", independent_verification="confirmed",
                       dispatch_revision=native_snapshot["dispatch_revision"], gateway_revision=pins["source_revision"],
                       human_interventions=native_snapshot["human_decisions"]["decision_count"],
                       unresolved_operations=[], authority_snapshot_valid=True,
                       requirements_snapshot_matches=True, cleanup_status="confirmed",
                       decision_authority="accepted-rubric-delegated-review", business_adoption_authorized=False)
        native_closure_envelope(receipt, plan, {**pins, "dispatch_revision": receipt["dispatch_revision"]},
                                f"devlake-closure-{pins['run_id']}-{pins['run_attempt']}")
        return receipt
    from jsonschema import Draft202012Validator
    schema = json.loads(Path(__file__).with_name("campaign.schema.json").read_text())
    if not Draft202012Validator({"$defs": schema["$defs"], "$ref": "#/$defs/closure_receipt"}).is_valid(receipt):
        raise ValueError("closure receipt does not match campaign schema")
    return receipt


def closure_epic_outcomes(criteria, plan):
    """Roll every original closure observation into its frozen epic mappings."""
    required = required_closure_criteria(plan)
    if not isinstance(criteria, dict) or set(criteria) != set(required):
        raise ValueError("closure criteria including S14 supplements are missing or changed")
    epic_stories = {
        "EC-01": (1,), "EC-02": (2, 3, 9), "EC-03": (4,), "EC-04": (5,),
        "EC-05": (6,), "EC-06": (7,), "EC-07": (8,), "EC-08": (10,),
        "EC-09": (11,), "EC-10": (2, 7, 12, 13),
    }
    supplements = {
        "S14-AC-01": {"EC-08"}, "S14-AC-02": {"EC-08"},
        "S14-AC-03": {"EC-09"}, "S14-AC-04": {"EC-11"},
        "S14-AC-05": {"EC-08", "EC-09", "EC-11"},
    }
    groups = {f"EC-{index:02}": [] for index in range(1, 12)}
    for criterion_id, row in required.items():
        mapped = row.get("epic_criteria")
        outcome = criteria[criterion_id].get("outcome") if isinstance(criteria[criterion_id], dict) else None
        if (not isinstance(mapped, list) or not mapped or len(set(mapped)) != len(mapped) or
                set(mapped) != (supplements[criterion_id] if criterion_id in supplements else {
                    epic for epic, stories in epic_stories.items() if int(criterion_id[1:3]) in stories
                }) or outcome not in ("pass", "fail", "skipped", "not-run")):
            raise ValueError("closure epic mapping or original outcome is invalid")
        for epic in mapped:
            groups[epic].append(outcome)
    if any(not outcomes for outcomes in groups.values()):
        raise ValueError("closure epic mapping lacks an original criterion")
    return {epic: {"outcome": next(state for state in ("fail", "not-run", "skipped", "pass")
                               if state in outcomes)} for epic, outcomes in groups.items()}


def native_closure_envelope(summary, plan, selected, artifact_name):
    """Format an already-qualified 49-row result; never promote offline observations."""
    if not isinstance(summary, dict) or not isinstance(selected, dict):
        raise TypeError("qualified closure observations and selected workflow are required")
    epic = closure_epic_outcomes(summary.get("criteria"), plan)
    original = summary["criteria"]
    if (artifact_name != f"devlake-closure-{selected.get('run_id')}-{selected.get('run_attempt')}" or
            any(summary.get(field) != selected.get(field) for field in
                ("source_revision", "definition_revision", "dispatch_revision", "run_id", "run_attempt")) or
            summary.get("gateway_revision") != selected.get("source_revision") or
            summary.get("phase") != "closure" or summary.get("scope") != "live-evidence-evaluation" or
            summary.get("status") != "pass" or summary.get("independent_verification") != "confirmed" or
            summary.get("required_passed") != len(original) or
            any(summary.get(field) != 0 for field in ("required_failed", "required_skipped", "required_not_run",
                                                     "human_interventions")) or
            any(value.get("outcome") != "pass" for value in original.values()) or
            any(value["outcome"] != "pass" for value in epic.values()) or
            summary.get("unresolved_operations") != [] or summary.get("authority_snapshot_valid") is not True or
            summary.get("requirements_snapshot_matches") is not True or summary.get("cleanup_status") != "confirmed" or
            summary.get("decision_authority") != "accepted-rubric-delegated-review" or
            summary.get("business_adoption_authorized") is not False or
            summary.get("missing_live_proof")):
        raise ValueError("closure artifact has missing, failed or unverified native predicates")
    pins = _pilot_pins(summary)
    pilot = _pilot_pins(summary.get("pilot"))
    s08 = _pilot_pins(summary.get("s08"))
    if (pins["source_revision"] != s08["source_revision"] or
            pins["component_digests"] != pilot["component_digests"] or
            pins["component_digests"] != s08["component_digests"] or
            len({(pins["run_id"], pins["run_attempt"]), (pilot["run_id"], pilot["run_attempt"]),
                 (s08["run_id"], s08["run_attempt"])}) != 3):
        raise ValueError("closure artifact differs from pilot and S08 predecessors")
    predecessors = {}
    for phase, predecessor in (("pilot", pilot), ("s08", s08)):
        dispatch = summary[phase].get("dispatch_revision")
        if (any(not re.fullmatch(r"[a-f0-9]{40}", predecessor[field])
                for field in ("source_revision", "definition_revision")) or
                (dispatch is not None and (not isinstance(dispatch, str) or
                                          not re.fullmatch(r"[a-f0-9]{40}", dispatch)))):
            raise ValueError("closure predecessor revisions are invalid")
        predecessors[phase] = {**predecessor, **({"dispatch_revision": dispatch} if dispatch is not None else {})}
    public_fields = ("scope", "phase", "status", "independent_verification", "required_passed",
                     "required_failed", "required_skipped", "required_not_run", "source_revision",
                     "definition_revision", "dispatch_revision", "gateway_revision", "run_id", "run_attempt",
                     "component_digests", "human_interventions", "unresolved_operations",
                     "authority_snapshot_valid", "requirements_snapshot_matches", "cleanup_status",
                     "decision_authority", "business_adoption_authorized")
    return {**{field: summary[field] for field in public_fields}, **predecessors,
            "criteria": {**{key: {"outcome": value["outcome"]} for key, value in original.items()}, **epic}}


def native_pilot_artifact(summary, selected, artifact_name, plan):
    """Check the envelope independently required by the native workflow reader."""
    expected_name = f"devlake-pilot-{selected['run_id']}-{selected['run_attempt']}"
    if artifact_name != expected_name:
        raise ValueError("pilot artifact name does not match selected run and attempt")
    for field in ("source_revision", "definition_revision", "dispatch_revision", "run_id", "run_attempt"):
        if not isinstance(selected.get(field), str) or summary.get(field) != selected[field]:
            raise ValueError(f"pilot artifact {field} differs from selected workflow")
    if summary.get("gateway_revision") != selected["source_revision"]:
        raise ValueError("pilot artifact gateway revision differs from selected source")
    from provider_evidence import selection_digest
    if (summary.get("provider_evidence_verified") is not True or
            summary.get("provider_revisions_digest") != selection_digest(
                selected.get("provider_selection"), selected["source_revision"])):
        raise ValueError("pilot artifact lacks verified current provider evidence")
    required = set(required_pilot_criteria(plan))
    results = summary.get("criteria")
    if (not isinstance(results, dict) or set(results) != required or
            summary.get("status") != "pass" or summary.get("scope") != "live-evidence-evaluation" or
            any(not isinstance(result, dict) or result.get("outcome") != "pass"
                for result in results.values()) or
            summary.get("phase") != "pilot" or
            summary.get("independent_verification") != "confirmed" or
            any(summary.get(field) != 0 for field in ("required_failed", "required_skipped",
                                                     "required_not_run", "human_interventions")) or
            summary.get("required_passed") != len(required) or
            summary.get("unresolved_operations") != [] or
            summary.get("authority_snapshot_valid") is not True or
            summary.get("requirements_snapshot_matches") is not True or
            summary.get("live_profile_contract_verified") is not True or
            summary.get("recovery_scenario") != {"scenario_id": "SCN-02", "outcome": "pass"} or
            not isinstance(summary.get("unattended"), dict) or
            summary["unattended"].get("resume_qualified") is not True or
            summary["unattended"].get("repair_qualified") is not True):
        raise ValueError("pilot artifact has missing, failed or unverified native predicates")
    from jsonschema import Draft202012Validator
    schema = json.loads(Path(__file__).with_name("campaign.schema.json").read_text())
    if not Draft202012Validator({"$defs": schema["$defs"], "$ref": "#/$defs/pilot_artifact"}).is_valid(summary):
        raise ValueError("pilot artifact does not match campaign schema")
    return True


def validate_closure_artifact(summary, plan, selected):
    required = required_closure_criteria(plan)
    criteria = summary.get("criteria") if isinstance(summary, dict) else None
    if not isinstance(criteria, dict) or set(criteria) != set(required) | {
            f"EC-{number:02}" for number in range(1, 12)}:
        raise ValueError("closure artifact inventory differs from original and epic criteria")
    original = {**summary, "criteria": {key: criteria[key] for key in required}}
    expected = native_closure_envelope(
        original, plan, selected,
        f"devlake-closure-{selected.get('run_id')}-{selected.get('run_attempt')}")
    if summary != expected:
        raise ValueError("closure artifact differs from qualified native envelope")
    return summary


def live_pilot_document(manifest, plan, read_receipt, selected, artifact_name, authority=None, native_repair=None):
    """Publish only from individually approved source workflows and a separate native readback."""
    offline = pilot_document(manifest, plan, read_receipt)
    if offline["status"] != "pass":
        raise ValueError("pilot criteria have failed, skipped or not-run observations")
    proof, decisions, scenario, provider_digest = native_pilot_observation(
        manifest, read_receipt, selected, authority, native_repair)
    measured_unattended = {"resume_qualified": True, "repair_qualified": True}
    summary = {**offline, "scope": "live-evidence-evaluation", "gateway_revision": manifest["source_revision"],
               "dispatch_revision": selected["dispatch_revision"],
               "provider_evidence_verified": True, "provider_revisions_digest": provider_digest,
               "independent_verification": "confirmed",
               "recovery_scenario": {"scenario_id": scenario["scenario_id"], "outcome": scenario["outcome"]},
               "criteria": {criterion_id: {"outcome": result["outcome"]}
                            for criterion_id, result in offline["criteria"].items()},
               "unresolved_operations": [], "human_interventions": decisions["decision_count"],
               "unattended": measured_unattended, "requirements_snapshot_matches": True,
               **{field: proof.get(field) for field in ("authority_snapshot_valid",
                   "live_profile_contract_verified")}}
    native_pilot_artifact(summary, selected, artifact_name, plan)
    return summary


def native_pilot_observation(manifest, read_receipt, selected, authority, native_repair):
    """Validate the independent native source without awarding any criterion outcome."""
    reference = manifest.get("native_receipt")
    if not isinstance(reference, dict) or not isinstance(reference.get("ref"), str):
        raise ValueError("independent native readback is missing")
    raw = read_receipt(reference["ref"])
    if (not isinstance(raw, bytes) or not isinstance(reference.get("sha256"), str) or
            hashlib.sha256(raw).hexdigest() != reference["sha256"]):
        raise ValueError("independent native readback digest differs")
    try:
        proof = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("independent native readback is invalid") from error
    if (not isinstance(proof, dict) or
            any(proof.get(field) != value for field, value in _pilot_pins(manifest).items()) or
            not isinstance(proof.get("observer"), str) or not proof["observer"] or
            not isinstance(proof.get("evidence_ref"), str) or not proof["evidence_ref"]):
        raise ValueError("independent native readback has changed pins or no observation")
    observed = proof.get("observations")
    if (not isinstance(authority, dict) or authority.get("scope") != "independent-authority-readback" or
            not isinstance(authority.get("artifact_id"), str) or not authority["artifact_id"].isdecimal() or
            not isinstance(authority.get("receipt_sha256"), str) or
            not re.fullmatch(r"[0-9a-f]{64}", authority["receipt_sha256"]) or
            authority.get("dispatch_revision") != selected.get("dispatch_revision") or
            not isinstance(observed, dict) or observed.get("authority") != authority):
        raise ValueError("native authority proof has no matching independent job and artifact readback")
    if (not isinstance(native_repair, dict) or native_repair.get("scope") !=
            "independent-native-fixture-repair-observation" or
            not isinstance(observed.get("checkpoint"), dict) or
            not isinstance(observed["checkpoint"].get("operation_id_sha256"), str) or
            not re.fullmatch(r"[0-9a-f]{64}", observed["checkpoint"]["operation_id_sha256"]) or
            observed["checkpoint"]["operation_id_sha256"] == native_repair.get("invocation_sha256") or
            any(native_repair.get(name) != selected.get(name) for name in
                ("source_revision", "definition_revision")) or
            native_repair.get("campaign_run_id") != selected.get("run_id") or
            native_repair.get("campaign_run_attempt") != selected.get("run_attempt") or
            observed.get("fixture_operation") != native_repair):
        raise ValueError("native repair observation is absent, changed or tied to the timed operation")
    import recovery_scenario
    scenario = observed.get("recovery_scenario")
    if (not isinstance(scenario, dict) or scenario != recovery_scenario.receipt(native_repair) or
            any(scenario.get(field) != selected.get({"campaign_run_id": "run_id",
                                                       "campaign_run_attempt": "run_attempt"}.get(field, field))
                for field in recovery_scenario.PIN_FIELDS)):
        raise ValueError("native recovery scenario has no pinned independent outcome")
    gateway = observed.get("gateway")
    checkpoint = observed["checkpoint"]
    decisions = gateway.get("human_decisions") if isinstance(gateway, dict) else None
    if (not isinstance(decisions, dict) or
            decisions.get("scope") != "bounded-human-decision-measurement" or
            not isinstance(decisions.get("ledger_sha256"), str) or
            not re.fullmatch(r"[0-9a-f]{64}", decisions["ledger_sha256"]) or
            any(type(value) is not int or value < 0 for value in (
                decisions.get("decision_count"), gateway.get("flow_unresolved_action_count"),
                gateway.get("flow_unverified_success_count"))) or
            checkpoint.get("window_count") != 12 or
            checkpoint.get("continuation") != {"scope": "offline-evidence-evaluation",
                                                "status": "pass", "scenario": "AC-02-c3"} or
            any(not isinstance(checkpoint.get(field), dict) or
                checkpoint[field].get("status") != "pass" for field in ("freshness", "bounds"))):
        raise ValueError("native gateway or checkpoint measurements are missing or failed")
    if (decisions["decision_count"] or gateway["flow_unresolved_action_count"] or
            gateway["flow_unverified_success_count"]):
        raise ValueError("native gateway has human intervention or unresolved actions")
    measured_unattended = {"resume_qualified": True, "repair_qualified": True}
    if (proof.get("human_interventions") != decisions["decision_count"] or
            proof.get("unresolved_operations") != [] or
            proof.get("unattended") != measured_unattended):
        raise ValueError("native claimed outcomes differ from measured gateway or checkpoint")
    requirements = observed.get("requirements")
    accepted_requirements = manifest.get("requirements")
    mapping_digest = manifest.get("acceptance_mapping_sha256")
    mapping_selection = {"source_revision": manifest.get("source_revision"),
                         "mapping_sha256": mapping_digest}
    mapping = observed.get("acceptance_mapping")
    expected_binding = hashlib.sha256(json.dumps(
        mapping_selection, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if (not isinstance(mapping_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", mapping_digest) or
            not isinstance(mapping, dict) or mapping.get("scope") != "pinned-acceptance-mapping-readback" or
            mapping.get("source_revision") != manifest.get("source_revision") or
            mapping.get("mapping_sha256") != mapping_digest or
            mapping.get("criterion_count") != 49 or mapping.get("pilot_criterion_count") != 46 or
            mapping.get("selector_count") != 39 or
            not isinstance(mapping.get("selectors_sha256"), str) or
            not re.fullmatch(r"[0-9a-f]{64}", mapping["selectors_sha256"]) or
            mapping.get("plan_binding_sha256") != expected_binding or
            not isinstance(gateway, dict) or gateway.get("accepted_mapping_sha256") != expected_binding):
        raise ValueError("native acceptance mapping lacks accepted-plan readback")
    if (not isinstance(accepted_requirements, list) or not accepted_requirements or
            not isinstance(gateway.get("accepted_requirements_sha256"), str) or
            gateway["accepted_requirements_sha256"] != hashlib.sha256(json.dumps(
                [(binding["issue_number"], binding["body_sha256"])
                 for binding in sorted(accepted_requirements, key=lambda item: item["issue_number"])],
                separators=(",", ":")).encode()).hexdigest() or
            not isinstance(requirements, dict) or
            requirements.get("scope") != "pinned-requirements-readback" or
            type(requirements.get("issue_count")) is not int or
            requirements["issue_count"] != len(accepted_requirements) or
            not isinstance(requirements.get("snapshot_sha256"), str) or
            not re.fullmatch(r"[0-9a-f]{64}", requirements["snapshot_sha256"]) or
            proof.get("requirements_snapshot_matches") is not True):
        raise ValueError("native requirements snapshot has no matching independent readback")
    from provider_evidence import from_measurement, verify
    provider_receipt = manifest.get("provider_receipt")
    if (not isinstance(provider_receipt, dict) or not isinstance(provider_receipt.get("ref"), str) or
            not isinstance(provider_receipt.get("sha256"), str)):
        raise ValueError("independent provider readback is missing")
    provider_raw = read_receipt(provider_receipt["ref"])
    if (not isinstance(provider_raw, bytes) or
            hashlib.sha256(provider_raw).hexdigest() != provider_receipt["sha256"]):
        raise ValueError("independent provider readback digest differs")
    measured = from_measurement(provider_raw, provider_receipt["ref"], selected.get("provider_selection"),
                                manifest["source_revision"], manifest["run_id"], manifest["run_attempt"])
    if proof.get("provider_evidence") != measured:
        raise ValueError("native provider proof differs from independent readback")
    provider_digest = verify(measured, selected.get("provider_selection"),
                             manifest["source_revision"], manifest["run_id"], manifest["run_attempt"])
    return proof, decisions, scenario, provider_digest


def main(argv=None):
    parser = argparse.ArgumentParser(description="Verify independent DevLake campaign evidence")
    parser.add_argument("--phase", required=True, choices=("pilot", "closure"))
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--plan", required=True, type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--authority-config", type=Path)
    parser.add_argument("--native-config", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.authority_config is not None and args.phase != "closure":
            raise ValueError("explicit authority configuration is only supported for closure")
        if args.native_config is not None and (args.phase != "closure" or args.authority_config is None):
            raise ValueError("closure native configuration requires current bound job authority")
        manifest = _load_document(args.manifest, "manifest")
        plan = _load_document(args.plan, "acceptance plan")
        if not isinstance(manifest.get("criteria"), dict):
            if args.phase == "pilot":
                pilot_document(manifest, plan)
            raise ValueError("closure evidence inventory is missing")
        required = set(required_pilot_criteria(plan) if args.phase == "pilot" else required_closure_criteria(plan))
        missing = sorted(required - set(manifest["criteria"]))
        if missing:
            raise ValueError(f"{args.phase} evidence missing {len(missing)} required criteria (first: {missing[0]})")
        if os.environ.get("GITHUB_ACTIONS") != "true":
            raise ValueError("protected GitHub Actions context and independent sources are required")
        selected = {field: os.environ.get(environment) for field, environment in (
            ("source_revision", "adp_source_revision"), ("definition_revision", "adp_definition_revision"),
            ("dispatch_revision", "GITHUB_SHA"),
            ("run_id", "GITHUB_RUN_ID"), ("run_attempt", "GITHUB_RUN_ATTEMPT"))}
        try:
            selected["provider_selection"] = json.loads(os.environ.get("ADP_DEVLAKE_PROVIDER_SELECTION", ""))
        except json.JSONDecodeError as error:
            raise ValueError("protected provider selection is missing") from error
        if (os.environ.get("ADP_DEVLAKE_WORKFLOW_SHA") != selected["dispatch_revision"] or
                any(manifest.get(field) != value or not value for field, value in selected.items()
                    if field not in ("dispatch_revision", "provider_selection")) or
                not re.fullmatch(r"[0-9a-f]{40}", selected["dispatch_revision"] or "")):
            raise ValueError("launch manifest differs from selected workflow revision or run")
        try:
            bindings = json.loads(os.environ.get("ADP_DEVLAKE_SOURCE_BINDINGS", ""))
        except json.JSONDecodeError as error:
            raise ValueError("approved independent source bindings are missing") from error
        from source_reader import approved_reader
        reader = (approved_reader(manifest, plan, bindings, phase="closure") if args.phase == "closure"
                  else approved_reader(manifest, plan, bindings))
        if args.phase == "closure":
            authority = None
            if args.authority_config is not None:
                from authority_readback import observe
                from provider_profile_source import private_json
                config = private_json(args.authority_config)
                if any(config.get(field) != os.environ.get(environment) or not config.get(field)
                       for field, environment in (("correlation", "adp_correlation"),
                                                   ("contract_digest", "adp_contract_digest"))):
                    raise ValueError("closure authority differs from selected native operation")
                authority = observe(selected, config, phase="closure")
            native_snapshot = None
            if args.native_config is not None:
                import closure_native_source
                native_config = private_json(args.native_config)
                if (not native_config.get("correlation") or
                        native_config["correlation"] != os.environ.get("adp_correlation")):
                    raise ValueError("closure native snapshot differs from authorized operation")
                native_snapshot = closure_native_source.collect(manifest, selected, native_config)
            receipt = closure_document(manifest, plan, reader, native_snapshot=native_snapshot, authority=authority)
            native_failed = (native_snapshot is not None and
                             receipt.get("native_evaluation") == closure_native_source.evaluate(manifest, native_snapshot, authority) and
                             receipt["native_evaluation"]["status"] == "fail")
            qualified = receipt.get("status") == "pass"
            if qualified:
                if authority is None:
                    raise ValueError("qualified closure requires current bound job authority")
                receipt = native_closure_envelope(
                    receipt, plan, selected,
                    f"devlake-closure-{selected['run_id']}-{selected['run_attempt']}")
            elif receipt.get("status") not in ("incomplete", "fail"):
                raise ValueError("closure evaluation has no qualified, incomplete or failed result")
            elif receipt["status"] == "fail" and (
                    receipt.get("scope") != "offline-evidence-evaluation" or
                    receipt.get("independent_verification") != "offline-only" or
                    type(receipt.get("required_failed")) is not int or receipt["required_failed"] < 0 or
                    (receipt["required_failed"] == 0 and not native_failed)):
                raise ValueError("failed closure evaluation lacks failed observations")
            elif authority is not None:
                receipt["closure_authority"] = authority
            if args.output is not None:
                descriptor = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                with os.fdopen(descriptor, "w") as handle:
                    json.dump(receipt, handle, sort_keys=True)
            if qualified:
                print(f"PASS closure observations: {receipt['required_passed']} required criteria; native predicates verified")
                return 0
            if receipt["status"] == "fail":
                print(f"FAIL closure observations: {receipt['required_failed']} failed; "
                      f"{receipt['required_not_run']} not-run; native predicates "
                      f"{receipt.get('native_evaluation', {}).get('status', 'unavailable')}")
                return 3
            print(f"INCOMPLETE closure: {receipt['required_not_run']} not-run; "
                  f"{len(receipt['missing_live_proof'])} missing prerequisites")
            return 2
        artifact_name = f"devlake-pilot-{selected['run_id']}-{selected['run_attempt']}"
        from authority_readback import observe
        from provider_profile_source import private_json
        config = private_json(os.environ.get("ADP_DEVLAKE_AUTHORITY_CONFIG", ""))
        authority = observe({**_pilot_pins(manifest), "dispatch_revision": selected["dispatch_revision"]}, config)
        import native_recovery
        native_config = private_json(os.environ.get("ADP_DEVLAKE_NATIVE_SOURCE_CONFIG", ""))
        fixture_operation = native_config.get("fixture_operation")
        if (not isinstance(fixture_operation, dict) or
                fixture_operation.get("campaign_run_id") != selected["run_id"] or
                fixture_operation.get("campaign_run_attempt") != selected["run_attempt"] or
                fixture_operation.get("source_revision") != selected["source_revision"] or
                fixture_operation.get("definition_revision") != selected["definition_revision"]):
            raise ValueError("protected native fixture operation differs from pilot pins")
        native_repair = native_recovery.observe(fixture_operation)
        summary = live_pilot_document(manifest, plan, reader, selected, artifact_name, authority, native_repair)
        if args.output is not None:
            with args.output.open("x") as handle:
                json.dump(summary, handle, sort_keys=True)
        print(f"PASS pilot: {summary['required_passed']} required criteria; 0 failed/skipped/not-run")
    except OSError:
        print(f"FAIL {args.phase}: private input, source readback or output is unavailable", file=sys.stderr)
        return 1
    except ValueError as error:
        print(f"FAIL {args.phase}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
