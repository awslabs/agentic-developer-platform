"""Generate only the capacity and public prerequisite task sealed by a v5 plan."""

import json
import shlex

from .nebius_hybrid_plan import setup, validate


SETUP_MARKER = "/var/lib/adp-superplane/nebius-setup-complete.json"
SETUP_WRITER = """import json,os,pathlib,sys
p=pathlib.Path('/var/lib/adp-superplane/nebius-setup-complete.json')
p.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
assert not p.parent.is_symlink() and not p.exists() and not p.is_symlink()
os.chmod(p.parent,0o700)
t=p.with_suffix('.tmp')
fd=os.open(t,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
try:
 with os.fdopen(fd,'w') as f:
  json.dump(json.load(sys.stdin),f,sort_keys=True);f.flush();os.fsync(f.fileno())
 os.link(t,p,follow_symlinks=False)
finally:
 t.unlink()
"""


def completion_marker(operation, *, failed=False):
    lease = operation.grant.lease
    public = {
        "version": 1,
        "status": "failed" if failed else "complete",
        "org_id": lease.org_id,
        "workspace_id": lease.workspace_id,
        "operation_id": lease.operation_id,
        "allocation_id": operation.request.parameters["allocation_id"],
    }
    writer = SETUP_WRITER
    if failed:
        public.update(stage="setup", reason="prerequisite_failed")
        writer = writer.replace(
            SETUP_MARKER, SETUP_MARKER.replace("complete", "failed")
        )
    return (
        "printf %s "
        + shlex.quote(json.dumps(public, sort_keys=True))
        + " | sudo python3 -I -c "
        + shlex.quote(writer)
    )


def setup_with_marker(hybrid, operation):
    # A separate shell preserves errexit even when this command is an OR-list.
    # Record only fixed public failure vocabulary, never shell stderr or inputs.
    return (
        "bash -e -o pipefail -c "
        + shlex.quote(setup(hybrid))
        + " || { "
        + completion_marker(operation, failed=True)
        + "; exit 1; }\n"
        + completion_marker(operation)
    )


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
        **(
            {
                "superplane-accelerators": json.dumps(
                    data["accelerators"], separators=(",", ":")
                )
            }
            if data["accelerators"] != [f"H100:{data['max_gpus_per_node']}"]
            else {}
        ),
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
                **(
                    {"accelerators": data["accelerators"][0]}
                    if len(data["accelerators"]) == 1
                    else {
                        "any_of": [
                            {"accelerators": choice} for choice in data["accelerators"]
                        ]
                    }
                ),
                "cpus": f"{data['cpus']}+",
                "memory": f"{data['memory_gb']}+",
                "disk_size": data["disk_size"],
                "disk_tier": "medium",
                "network_tier": "standard",
                "use_spot": data["spot"],
                "labels": labels,
            },
            "setup": setup_with_marker(plan.hybrid, operation),
            "run": "remaining=$(("
            + str(deadline)
            + ' - $(date +%s))); if [ "$remaining" -gt 0 ]; then sleep "$remaining"; fi',
        }
    )
