"""Recheck an immutable registered target against its current domain receipt."""

import hashlib
import json
from types import SimpleNamespace

from harness_jobs.identity import OperationRefused
from superplane_contracts.registered_profiles import (
    REGISTRATION_FIELDS,
    binding_for_registered_target,
)


async def require_current(connection, request, *, org_id, workspace_id):
    if request.parameters.get("registered_spot") != "true":
        raise OperationRefused("registered target requires approved Spot operation")
    row = await connection.fetchrow(
        "SELECT row_to_json(w) AS workspace, row_to_json(c) AS cluster, "
        "row_to_json(a) AS account, row_to_json(o) AS organization "
        "FROM workspaces w JOIN clusters c ON c.id=w.cluster_id AND c.org_id=w.org_id "
        "JOIN cloud_accounts a ON a.id=w.aws_account_id AND a.org_id=w.org_id "
        "JOIN organizations o ON o.id=w.org_id "
        "WHERE w.id::text=$1 AND w.org_id::text=$2",
        str(workspace_id),
        str(org_id),
    )
    try:
        if row is None:
            raise ValueError("registered target missing")
        binding = binding_for_registered_target(
            *(
                SimpleNamespace(
                    **(row[key] if isinstance(row[key], dict) else json.loads(row[key]))
                )
                for key in ("workspace", "cluster", "account", "organization")
            )
        )
        selected = {field: binding[field] for field in REGISTRATION_FIELDS}
        digest = hashlib.sha256(
            json.dumps(selected, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        plan = json.loads(request.parameters["controller_plan"])
        if (
            digest != request.parameters["registered_binding_sha256"]
            or selected["aws_account_id"] != request.parameters["provider_account_id"]
            or selected["cluster_arn"] != plan["cluster_arn"]
            or selected["endpoint"] != plan["endpoint"]
            or selected["namespace"] != plan["namespace"]
        ):
            raise ValueError("registered target identity changed")
        return selected
    except (AttributeError, KeyError, TypeError, ValueError):
        raise OperationRefused("registered deployment destination changed") from None
