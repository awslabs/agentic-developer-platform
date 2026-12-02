"""The explicitly selected management service, before workspace execution is enabled.

This mode serves durable organization administration and registration reads. It
does not run legacy bootstrap/credential loops or advertise execution capability.
The allowlist also gates internal routes, so a machine credential cannot enable a
legacy mutation indirectly.
"""

import os

from fastapi import HTTPException, Request


def management_only() -> bool:
    value = os.environ.get("SUPERPLANE_MANAGEMENT_ONLY", "false")
    if value not in {"true", "false"}:
        raise ValueError("SUPERPLANE_MANAGEMENT_ONLY must be true or false")
    return value == "true"


MANAGEMENT_ROUTES = frozenset(
    {
        ("GET", "/internal/readers/{workspace_id}"),
        ("GET", "/health"),
        ("GET", "/readyz"),
        ("GET", "/orgs/current"),
        ("PATCH", "/orgs/current"),
        ("GET", "/workspaces"),
        ("POST", "/workspaces"),
        # Registration inspects an existing target and enforces its own current
        # execution-readiness checks before writing the workspace receipt.
        ("POST", "/workspaces/register-existing-cluster"),
        ("POST", "/workspaces/preview"),
        ("POST", "/workspaces/adopt"),
        ("POST", "/workspaces/{workspace_id}/retirement/preview"),
        ("POST", "/workspaces/{workspace_id}/retirement/access/preview"),
        ("POST", "/workspaces/{workspace_id}/retirement/access"),
        ("POST", "/workspaces/{workspace_id}/retirement"),
        ("GET", "/workspaces/{workspace_id}/lifecycle-proposals"),
        (
            "POST",
            "/workspaces/{workspace_id}/lifecycle-proposals/{artifact_id}/preview",
        ),
        (
            "POST",
            "/workspaces/{workspace_id}/lifecycle-proposals/{artifact_id}/continue",
        ),
        # Cancellation and status remain available while paid dispatch is paused.
        # The original workload binding and current workspace grants still apply.
        ("GET", "/workspaces/{workspace_id}/batch-jobs/{job_id}"),
        ("POST", "/workspaces/{workspace_id}/batch-jobs/{job_id}/cancellation"),
        ("POST", "/workspaces/{workspace_id}/deployments/{dep_id}/cancellation"),
        ("GET", "/workspaces/{workspace_id}/deployments"),
        # Catalog discovery reads installed policy without admitting paid work.
        # Each handler retains current workspace authorization and reports the
        # selected execution mode separately from profile availability.
        ("GET", "/workspaces/{workspace_id}/deployment-profiles"),
        ("GET", "/workspaces/{workspace_id}/batch-profiles"),
        ("POST", "/workspaces/{workspace_id}/deployments/preview"),
        ("POST", "/workspaces/{workspace_id}/deployments"),
        ("POST", "/workspaces/{workspace_id}/deployments/{dep_id}/teardown-preview"),
        ("DELETE", "/workspaces/{workspace_id}/deployments/{dep_id}"),
        ("GET", "/capabilities"),
        ("GET", "/operations/{operation_id}"),
        ("GET", "/operations/by-idempotency/{idempotency_key}"),
        ("POST", "/operation-approvals"),
        ("GET", "/operation-approvals/{approval_id}"),
        ("POST", "/operation-approvals/{approval_id}/decision"),
        ("GET", "/workspaces/{workspace_id}"),
        # Quota configuration retains its READ/SPEND checks while dispatch is paused.
        ("GET", "/workspaces/{workspace_id}/quota"),
        ("PATCH", "/workspaces/{workspace_id}/quota"),
        # These routes require paused dispatch and publish only a bounded
        # recovery observer. Workspace authorization and the original expired
        # operation checks still run before Gateway can issue the task.
        ("POST", "/workspaces/{workspace_id}/bootstrap-recovery/observe"),
        # Original-human review may prepare recovery while execution stays off.
        # Resume remains behind normal runtime activation.
        ("POST", "/workspaces/{workspace_id}/settled-bootstrap-recovery/review"),
        ("POST", "/workspaces/{workspace_id}/settled-bootstrap-recovery/decision"),
        (
            "POST",
            "/workspaces/{workspace_id}/lifecycle-recovery/{operation_id}/observe",
        ),
        ("GET", "/workspaces/{workspace_id}/provider-connections"),
        ("POST", "/workspaces/{workspace_id}/provider-connections"),
        ("POST", "/workspaces/{workspace_id}/provider-connections/{connection_id}"),
        (
            "POST",
            "/workspaces/{workspace_id}/provider-connections/{connection_id}/validation",
        ),
        (
            "POST",
            "/workspaces/{workspace_id}/provider-connections/{connection_id}/rotation",
        ),
        ("DELETE", "/workspaces/{workspace_id}/provider-connections/{connection_id}"),
        ("GET", "/users"),
        ("GET", "/events"),
        ("GET", "/events/{event_id}"),
        ("GET", "/internal/installation"),
        ("GET", "/internal/installation/organization-bootstrap"),
        (
            "GET",
            "/internal/installation/workspaces/{workspace_id}/credential-evidence/{connection_id}",
        ),
        ("GET", "/internal/observations/clusters"),
        ("POST", "/internal/observations/leases"),
        ("POST", "/internal/observations/leases/release"),
        ("POST", "/internal/controller/reconcile"),
        # Deliver only an authenticated immutable closed-operation receipt.
        # This neither admits work nor resumes an expired execution.
        ("POST", "/internal/controller/recovery/settlement"),
    }
)


DIRECT_ISSUE_ROUTES = frozenset(
    {
        # Direct agents use the existing namespace credential export. The
        # handler still refuses legacy dedicated exports in management mode.
        ("POST", "/workspaces/{workspace_id}/kubeconfig"),
        ("POST", "/workspaces/{workspace_id}/capacity-requests/preview"),
        ("POST", "/workspaces/{workspace_id}/capacity-requests"),
        (
            "POST",
            "/workspaces/{workspace_id}/capacity-requests/{capacity_request_id}/allocations",
        ),
        ("GET", "/workspaces/{workspace_id}/capacity-requests/{capacity_request_id}"),
        (
            "GET",
            "/workspaces/{workspace_id}/capacity-requests/{capacity_request_id}/workload",
        ),
        (
            "POST",
            "/workspaces/{workspace_id}/capacity-requests/{capacity_request_id}/workload-receipt",
        ),
        ("POST", "/workspaces/{workspace_id}/batch-jobs/preview"),
        ("POST", "/workspaces/{workspace_id}/batch-jobs"),
        ("GET", "/workspaces/{workspace_id}/deployments/{dep_id}/execution"),
        ("POST", "/workspaces/{workspace_id}/deployments/{dep_id}/execution"),
    }
)


async def enforce_management_surface(request: Request) -> None:
    if management_only():
        route = request.scope.get("route")
        from app.config import settings

        selected = (request.method, getattr(route, "path", None))
        if (
            selected in DIRECT_ISSUE_ROUTES
            and settings.superplane_direct_execution_enabled
        ):
            return
        if selected not in MANAGEMENT_ROUTES:
            raise HTTPException(503, "Workspace execution is not activated")
