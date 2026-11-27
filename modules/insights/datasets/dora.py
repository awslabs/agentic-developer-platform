"""DORA measurements over admitted deployment, commit and causal incident evidence.

Missing population or incident coverage is unknown, never a measured zero.
Pipeline success and PR merge timestamps are not production delivery evidence.
"""

import base64
import json
from datetime import UTC, datetime, timedelta
from statistics import median

from insights.adapters.repository_deployments import deployment_commit_record

REFERENCE = ("tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision")
METRICS = ("deployment_frequency", "lead_time_for_changes", "change_failure_rate", "failed_deployment_recovery_time")


def instant(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("dated evidence required")
    return result.astimezone(UTC)


def reference(record):
    return tuple(record.get(key) for key in REFERENCE)


def measurement(value, unit, sample_size, reasons=()):
    return {"value": value, "unit": unit, "sample_size": sample_size,
            "status": "available" if value is not None else "unavailable", "reasons": sorted(set(reasons))}


def deployment_facts(record):
    """Compare deployment evidence independently of repeated import bookkeeping."""
    if record.get("record_type") != "deployment_attempt":
        return record
    facts = dict(record)
    # Some legacy admissions use ingestion time as their generic event timestamp.
    # The metric uses observed_at; retain any independently supplied event time.
    if facts.get("event_time") == facts.get("ingested_at"):
        facts.pop("event_time", None)
    facts.pop("ingested_at", None)
    if isinstance(facts.get("source_document"), dict):
        document = dict(facts["source_document"])
        for field in ("produced_at", "policy_revision"):
            document.pop(field, None)
        facts["source_document"] = document
    return facts


def report(records, *, selected, start, end, environment, as_of):
    start_at, end_at, observed_at = map(instant, (start, end, as_of))
    if not timedelta(0) < end_at - start_at <= timedelta(days=30) or end_at > observed_at:
        raise ValueError("invalid metric window")
    source, scope = selected["source_connection_id"], selected["source_scope"]
    provider = selected["source_system"]
    if provider not in ("github", "gitlab") or not environment or len(environment) > 128:
        raise ValueError("selected repository and environment required")
    rows = [row for row in records if row.get("source_connection_id") == source
            and str(row.get("source_scope", "")) == scope
            and (row.get("source_document", {}).get("native_kind") or row.get("source_system")) == provider]
    # Admission order is retained by the history dataset. Replays of the same
    # immutable revision do not add deployments, changes, incidents or coverage.
    unique = {}
    for row in rows:
        key = reference(row)
        if key in unique:
            if deployment_facts(unique[key]) != deployment_facts(row):
                raise ValueError("conflicting immutable evidence")
            continue
        unique[key] = row
    rows = list(unique.values())
    coverage = [row for row in rows if row.get("record_type") == "delivery_coverage"
                and (row.get("environment") == environment or row.get("all_environments") is True)
                and row.get("complete") is True
                and (not row.get("observed_at") or instant(row["observed_at"]) <= observed_at)
                and row.get("evidence_ref")]

    def covered(feed, until):
        for row in coverage:
            try:
                if (row.get("feed") == feed and instant(row["start"]) <= start_at
                        and until <= instant(row["end"]) <= observed_at):
                    return True
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
        return False

    deployments = {}
    for row in rows:
        if row.get("record_type") != "deployment_attempt" or row.get("environment") != environment:
            continue
        if not row.get("deployment_id") or not row.get("receipt_sha256") or not row.get("receipt_version_id"):
            continue
        try:
            at = instant(row["observed_at"])
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if at > observed_at or row.get("outcome") not in ("succeeded", "failed", "cancelled"):
            continue
        key = str(row["deployment_id"])
        previous = deployments.get(key)
        # Repeated status readbacks do not move a deployment into a later
        # reporting window. Preserve its first observed success.
        if (previous is None or row["outcome"] == "succeeded" and (
                previous["outcome"] != "succeeded" or at < instant(previous["observed_at"]))
                or previous["outcome"] != "succeeded" and row["outcome"] != "succeeded"
                and at > instant(previous["observed_at"])):
            deployments[key] = row
        elif at == instant(previous["observed_at"]):
            if row.get("outcome") != previous.get("outcome"):
                raise ValueError("conflicting deployment observations")
            if row.get("commit_ref") and not previous.get("commit_ref"):
                deployments[key] = row
    population = [row for row in deployments.values() if start_at <= instant(row["observed_at"]) < end_at]
    successful = [row for row in population if row["outcome"] == "succeeded"]
    complete = covered("deployments", end_at)
    days = (end_at - start_at).total_seconds() / 86400
    metrics = {"deployment_frequency": measurement(
        len(successful) / days if complete else None, "deployments/day", len(successful),
        () if complete else ("deployment_coverage_incomplete",))}

    # Only an explicit commit reference can contribute to change lead time.
    # Count a commit once at its first successful deployment in this population.
    commits = {reference(row): row for row in rows if row.get("record_type") == "commit"}
    for deployment in deployments.values():
        document = deployment.get("source_document", {})
        if document.get("native_kind") in ("github", "gitlab"):
            native = json.loads(base64.b64decode(document["native_item_b64"], validate=True))
            commit = deployment_commit_record(native, tenant_id=deployment["tenant_id"],
                project_id=deployment["project_id"], source_connection_id=source)
            if commit:
                commits[reference(commit)] = commit
    changes, lead_gaps = {}, set()
    # Include earlier successful deliveries when finding the first deployment
    # of each revision. A redeploy within the requested window is not a new change.
    previously_delivered = set()
    for deployment in deployments.values():
        if deployment["outcome"] == "succeeded" and instant(deployment["observed_at"]) < start_at:
            for ref in deployment.get("commit_refs") or [deployment.get("commit_ref")]:
                if isinstance(ref, dict):
                    previously_delivered.add(ref.get("record_id"))
    for deployment in successful:
        refs = deployment.get("commit_refs") or [deployment.get("commit_ref")]
        for ref in refs:
            commit = commits.get(reference(ref)) if isinstance(ref, dict) else None
            try:
                if commit is None:
                    raise ValueError
                at = instant(commit["committed_at"])
                delivered = instant(deployment["observed_at"])
                if at > delivered:
                    raise ValueError
                key = commit["record_id"]
                if key in previously_delivered:
                    continue
                changes[key] = min(changes.get(key, float("inf")), (delivered - at).total_seconds())
            except (ValueError, KeyError, TypeError, AttributeError):
                lead_gaps.add("commit_to_deployment_link_missing")
    if not complete:
        lead_gaps.add("deployment_coverage_incomplete")
    if not changes:
        lead_gaps.add("no_eligible_changes")
    metrics["lead_time_for_changes"] = measurement(
        median(changes.values()) if not lead_gaps else None, "seconds", len(changes), lead_gaps)

    # A failed pipeline/deployment is not sufficient to establish a failed
    # production change. Use an incident with an explicit causal deployment ref.
    eligible = [row for row in successful if instant(row["observed_at"]) + timedelta(days=7) <= observed_at]
    eligible_refs = {reference(row): row for row in eligible}
    eligible_ids = {str(row["deployment_id"]): row for row in eligible}
    for row in rows:
        representative = eligible_ids.get(str(row.get("deployment_id")))
        if (row.get("record_type") == "deployment_attempt" and representative is not None
                and row.get("environment") == environment and row.get("outcome") == "succeeded"
                and row.get("receipt_sha256") and row.get("receipt_version_id")
                and instant(row["observed_at"]) <= observed_at):
            eligible_refs[reference(row)] = representative
    incidents, failures, durations = {}, set(), []
    latest_incidents = {}
    for row in rows:
        if (row.get("record_type") != "deployment_incident" or not row.get("evidence_ref")
                or row.get("environment", environment) != environment):
            continue
        at = instant(row.get("observed_at") or row.get("event_time") or row["started_at"])
        if at > observed_at:
            continue
        key = row["incident_id"]
        previous = latest_incidents.get(key)
        facts = ("started_at", "restored_at", "caused_by_deployment_ref")
        if previous and at == previous[0] and any(row.get(field) != previous[1].get(field) for field in facts):
            raise ValueError("conflicting incident evidence")
        if previous is None or at > previous[0]:
            latest_incidents[key] = (at, row)
    for _, row in latest_incidents.values():
        caused = row.get("caused_by_deployment_ref")
        if not isinstance(caused, dict) or reference(caused) not in eligible_refs:
            continue
        deployment = eligible_refs[reference(caused)]
        try:
            occurred = instant(row["started_at"])
            if not instant(deployment["observed_at"]) <= occurred <= instant(deployment["observed_at"]) + timedelta(days=7):
                continue
            incident_id = row["incident_id"]
            incidents[incident_id] = row
            failures.add(reference(deployment))
        except (KeyError, TypeError, AttributeError):
            continue
    failure_gaps = set()
    if not complete:
        failure_gaps.add("deployment_coverage_incomplete")
    until = max((instant(row["observed_at"]) + timedelta(days=7) for row in eligible), default=end_at)
    if not covered("incidents", until):
        failure_gaps.add("incident_coverage_incomplete")
    if not eligible:
        failure_gaps.add("no_mature_deployments")
    metrics["change_failure_rate"] = measurement(
        len(failures) / len(eligible) if not failure_gaps else None, "ratio", len(eligible), failure_gaps)
    recovery_gaps = set(failure_gaps)
    for incident in incidents.values():
        try:
            restored = instant(incident["restored_at"])
            started = instant(incident["started_at"])
            if restored < started or restored > observed_at:
                raise ValueError
            durations.append((restored - started).total_seconds())
        except (KeyError, TypeError, ValueError, AttributeError):
            recovery_gaps.add("incident_recovery_incomplete")
    if not durations:
        recovery_gaps.add("no_recovered_incidents")
    metrics["failed_deployment_recovery_time"] = measurement(
        median(durations) if not recovery_gaps else None, "seconds", len(durations), recovery_gaps)
    return {"metrics": metrics, "observed_deployments": len(population),
            "successful_deployments": len(successful), "mature_deployments": len(eligible),
            "coverage": "complete" if complete else "partial",
            "measurement_basis": "admitted deployment and causal incident evidence",
            "lead_time_population": "deployed revision commits; intervening commits are not inferred",
            "production_qualified": bool(population) and all(row.get("classification") == "production" for row in population),
            "evidence": [{key: row[key] for key in REFERENCE} for row in population]}
