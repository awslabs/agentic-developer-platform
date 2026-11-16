"""User-visible milestones from the current durable bootstrap generation."""

import json
import math
from datetime import UTC, datetime, timedelta

STEPS = (
    ("request", "Request accepted"),
    ("plan", "Prepare deployment plan"),
    ("infrastructure", "Provision EKS cluster"),
    ("configure", "Configure workspace"),
    ("verify", "Verify access and health"),
    ("ready", "Workspace ready"),
)
FAILURES = {
    "permission_denied": "A required operation was denied. Review the access failure before continuing.",
    "authentication_expired": "Authentication expired during this step. Restore the original session before continuing.",
    "request_timeout": "A required service did not respond in time. Review the operation before retrying.",
    "step_refused": "This step could not complete. Review the recovery details before continuing.",
}
SUBSTEPS = (
    ("3.1", "Start worker and check cluster", "configure"),
    ("3.2", "Prepare workspace access", "configure"),
    ("3.3", "Check cluster prerequisites", "configure"),
    ("3.4", "Install workspace components", "configure"),
    ("3.5", "Check controller and system health", "verify"),
    ("3.6", "Verify tenant isolation", "verify"),
    ("3.7", "Remove temporary access and recheck", "verify"),
    ("4", "Register workspace", "verify"),
    ("5", "Confirm workspace is ready", "ready"),
)


def _date(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _number(value):
    return (
        value
        if type(value) in {int, float} and math.isfinite(value) and value >= 0
        else None
    )


def _attempt(journals, operation_id, active):
    # Never union milestones across attempts, or let an older generation's last
    # timestamp supersede the current claim. Tokens remain inside the database.
    rows = [
        row for row in journals if row.get("operation_id", operation_id) == operation_id
    ]
    current = [row for row in rows if row.get("current_claim") is True]
    if len(current) > 1:
        raise ValueError("ambiguous current bootstrap generation")
    candidates = current or rows
    records = []
    for row in candidates:
        record = json.loads(row.get("observation_json") or "{}")
        if (
            isinstance(record, dict)
            and record.get("version") == 1
            and _date(record.get("started_at"))
        ):
            records.append(record)
    if not records:
        return None, "unrecorded"
    record = max(records, key=lambda value: _date(value["started_at"]))
    return record, "current" if current or active else "previous"


def project_progress(*, workspace, artifacts, journals, operation, now, cluster=None):
    """Expose named milestones and bounded timings, never raw grants or metrics."""
    metadata = [json.loads(row["artifact_metadata_json"]) for row in artifacts]
    next_phases = {item.get("next_phase") for item in metadata}
    # Canonical bootstrap stores lowercase values; existing rows and controller
    # heartbeats can still use the older title-case spelling.
    active = (
        workspace.status in {"active", "Active"} and workspace.cluster_id is not None
    )
    state = operation.get("state") if operation else None
    expiry = _date(operation.get("expires_at")) if operation else None
    closed = _date(operation.get("closed_at")) if operation else None
    executing = state == "running" and expiry is not None and expiry > now
    heartbeat = _date(getattr(cluster, "last_heartbeat", None))
    healthy = (
        getattr(cluster, "health_status", None) in {"healthy", "Healthy"}
        and heartbeat is not None
        and now - timedelta(minutes=5) <= heartbeat <= now + timedelta(seconds=30)
    )
    ready = active and state == "succeeded" and healthy
    record, attempt = _attempt(journals, workspace.provisioning_operation_id, active)
    updated = _date(record.get("updated_at")) if record else None
    observed_steps = record.get("steps", {}) if record else {}
    if not isinstance(observed_steps, dict):
        raise ValueError("malformed bootstrap observations")
    failed_stage = record.get("failed_stage") if record else None
    substeps = []
    for key, label, parent in SUBSTEPS:
        raw = observed_steps.get(key, {})
        if not isinstance(raw, dict):
            raise ValueError("malformed bootstrap step")
        value = {"id": key, "label": label, "state": "pending", "parent": parent}
        start, end = _date(raw.get("started_at")), _date(raw.get("completed_at"))
        recorded_state = raw.get("state")
        if recorded_state == "failed":
            value["detail"] = FAILURES.get(
                raw.get("failure_code"), FAILURES["step_refused"]
            )
        if start and recorded_state in {"running", "completed", "failed"}:
            value.update(state=recorded_state, started_at=start.isoformat())
            if end and end >= start:
                value["completed_at"] = end.isoformat()
            elapsed = _number(raw.get("elapsed_seconds"))
            if recorded_state == "running":
                if attempt == "current" and executing:
                    elapsed = max(0, (now - start).total_seconds())
                else:
                    value["state"] = "paused"
                    elapsed = max(0, ((updated or start) - start).total_seconds())
            if elapsed is not None:
                value["elapsed_seconds"] = round(elapsed, 3)
            done, total = raw.get("completed_items"), raw.get("total_items")
            if type(done) is int and type(total) is int and 0 <= done <= total <= 1000:
                value.update(completed_items=done, total_items=total)
        # Registration is durable evidence of the preceding bootstrap gates.
        # A heartbeat and successful operation remain separate final checks.
        if (
            not record
            and not active
            and key != "5"
            and "bootstrap-workspace" in next_phases
        ):
            value["state"] = "unknown"
        if active and key != "5":
            value["state"] = "completed"
            if recorded_state == "running":
                # Registration proves completion, not the missing finish time.
                value.pop("elapsed_seconds", None)
        if key == "5" and ready:
            value["state"] = "completed"
        substeps.append(value)

    # Previous-attempt observations remain visible, but do not complete phases
    # or masquerade as execution of a freshly admitted successor.
    evidence_current = attempt == "current"
    configured = active or (
        evidence_current
        and all(
            s["state"] == "completed" for s in substeps if s["parent"] == "configure"
        )
    )
    verified = active or (
        evidence_current
        and all(s["state"] == "completed" for s in substeps if s["parent"] == "verify")
    )
    completed = [
        bool(workspace.provisioning_operation_id),
        active
        or bool(
            next_phases & {"apply-infrastructure", "bootstrap-workspace", "complete"}
        ),
        active or bool(next_phases & {"bootstrap-workspace", "complete"}),
        configured,
        verified,
        ready,
    ]
    steps = [
        {
            "id": key,
            "label": label,
            "state": "completed" if done else "pending",
            "substeps": [
                {k: v for k, v in sub.items() if k != "parent"}
                for sub in substeps
                if sub["parent"] == key
            ],
        }
        for (key, label), done in zip(STEPS, completed)
    ]
    current = next((step for step in steps if step["state"] != "completed"), None)
    message = "Workspace deployment is complete." if ready else "Waiting to start."
    current_substep = None
    if current:
        if (
            state in {"failed", "cancelled"}
            or workspace.status == "Failed"
            or (failed_stage and attempt == "current")
        ):
            current["state"] = "failed"
            message = "Deployment stopped. Review recovery options before continuing."
        elif not active and state == "unknown" and closed and closed <= now:
            current["state"] = "paused"
            message = "Deployment is paused for recovery. Completed steps are retained."
        elif not active and expiry and expiry <= now:
            current["state"] = "paused"
            message = (
                "Deployment needs attention. Review recovery options before continuing."
            )
        elif executing:
            current["state"] = "running"
            message = current["label"] + " is in progress."
        elif active:
            current["state"] = "waiting" if state == "succeeded" else "unknown"
            message = "Waiting for a fresh healthy controller heartbeat and successful provisioning result."
        elif state in {"succeeded", "pending"}:
            current["state"] = "waiting"
            message = (
                "Review and approve the next deployment phase."
                if state == "succeeded"
                else "Waiting for a deployment worker."
            )
        else:
            current["state"] = "unknown"
            message = (
                "Current execution status is unavailable. Completed steps are retained."
            )
        child = next(
            (s for s in current["substeps"] if s["state"] != "completed"), None
        )
        if child and attempt != "previous" and (record is not None or active):
            current_substep = child["id"]
            if attempt != "previous" and child["state"] in {"pending", "running"}:
                child["state"] = current["state"]
            if child["state"] == "running":
                message = child["label"] + " is in progress."
    return {
        "steps": steps,
        "completed": sum(step["state"] == "completed" for step in steps),
        "total": len(steps),
        "current_step": current["id"] if current else None,
        "current_substep": current_substep,
        "message": message,
        "observed_at": now.isoformat(),
        "last_progress_at": updated.isoformat() if updated else None,
        "execution_expires_at": expiry.isoformat() if expiry else None,
        "bootstrap_attempt": attempt,
    }


async def read_progress(composition, workspace, *, cluster=None):
    scope = (str(workspace.org_id), str(workspace.id))
    async with composition.domain_connect() as connection:
        artifacts = await connection.fetch(
            "SELECT artifact_metadata_json FROM workspace_lifecycle_artifacts "
            "WHERE org_id=$1 AND workspace_id=$2 ORDER BY created_at LIMIT 101",
            *scope,
        )
        journals = await connection.fetch(
            "SELECT a.operation_id,a.observation_json, "
            "(r.state='reserved' AND a.claim=encode(sha256(convert_to("
            "'superplane-workspace-bootstrap-claim:v1:' || r.attempt_token, 'UTF8')), 'hex')) AS current_claim "
            "FROM workspace_bootstrap_authority a LEFT JOIN workspace_bootstrap_reservations r "
            "ON r.workspace_id=a.workspace_id AND r.identity_json::jsonb->>'org_id'=a.org_id "
            "WHERE a.org_id=$1 AND a.workspace_id=$2 LIMIT 101",
            *scope,
        )
    if len(artifacts) > 100 or len(journals) > 100:
        raise ValueError("workspace progress history exceeds its read limit")
    async with composition.operation_connect() as connection:
        operation = await connection.fetchrow(
            "SELECT o.state,l.expires_at,l.closed_at FROM harness_operations o "
            "LEFT JOIN harness_operation_leases l USING(operation_id) "
            "WHERE o.org_id=$1 AND o.workspace_id=$2 AND o.operation_id=$3",
            *scope,
            workspace.provisioning_operation_id,
        )
    return project_progress(
        workspace=workspace,
        artifacts=artifacts,
        journals=journals,
        operation=operation,
        now=datetime.now(UTC),
        cluster=cluster,
    )
