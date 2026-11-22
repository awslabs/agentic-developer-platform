"""Public, deterministic reference for an operation-owned hybrid activation secret."""

import hashlib
import json


def parameter_name(org_id, workspace_id, operation_id, allocation_id, instance_id):
    identity = [org_id, workspace_id, operation_id, allocation_id, instance_id]
    digest = hashlib.sha256(
        json.dumps(identity, separators=(",", ":"), ensure_ascii=True).encode()
    ).hexdigest()
    return f"/superplane/hybrid/{digest}/{instance_id}"


def parameter_arn(contract):
    name = parameter_name(
        contract["org_id"],
        contract["workspace_id"],
        contract["operation_id"],
        contract["allocation_id"],
        contract["instance_id"],
    )
    return (
        f"arn:aws:ssm:{contract['cluster_region']}:{contract['account_id']}:"
        f"parameter{name}"
    )
