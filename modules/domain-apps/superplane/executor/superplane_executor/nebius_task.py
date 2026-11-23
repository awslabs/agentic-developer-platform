"""Generate only the capacity and public prerequisite task sealed by a v5 plan."""

import json

from .nebius_hybrid_plan import setup, validate


def task(plan, operation):
    data = plan.data
    validate(plan.hybrid, data["node_count"], data["cluster_arn"])
    compute = data["compute_connection"]
    deadline = int(plan.operation_deadline(operation).timestamp())
    # Labels carry correlation; the installed backend must independently enforce
    # project identity and actual selected capacity before creating resources.
    labels = {
        "superplane-capacity": plan.cluster_name,
        "superplane-org": operation.grant.lease.org_id,
        "superplane-workspace": operation.grant.lease.workspace_id,
        "superplane-operation": operation.grant.lease.operation_id,
        "superplane-allocation": operation.request.parameters["allocation_id"],
        "superplane-credential": compute["credential_id"],
        "superplane-tenant": compute["tenant_id"],
        "superplane-project": compute["project_id"],
        "superplane-region": data["region"],
        "superplane-node-count": str(data["node_count"]),
        "superplane-max-gpus-per-node": str(data["max_gpus_per_node"]),
        "superplane-disk-gb": str(data["disk_size"]),
        "superplane-cpus": str(data["cpus"]),
        "superplane-memory-gb": str(data["memory_gb"]),
        "superplane-spot-only": str(data["spot"]).lower(),
        "superplane-deadline": str(deadline),
    }
    return json.dumps(
        {
            "name": plan.cluster_name,
            "num_nodes": data["node_count"],
            "resources": {
                "cloud": "nebius",
                "region": data["region"],
                "accelerators": data["accelerators"][0],
                "cpus": f"{data['cpus']}+",
                "memory": f"{data['memory_gb']}+",
                "disk_size": data["disk_size"],
                "disk_tier": "medium",
                "network_tier": "standard",
                "use_spot": data["spot"],
                "labels": labels,
            },
            "setup": setup(plan.hybrid),
            "run": "remaining=$(("
            + str(deadline)
            + ' - $(date +%s))); if [ "$remaining" -gt 0 ]; then sleep "$remaining"; fi',
        }
    )
