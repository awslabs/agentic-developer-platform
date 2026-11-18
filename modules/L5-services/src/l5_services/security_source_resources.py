"""The source installer and Product setup share one deterministic resource scope."""

import hashlib
import json
import re


def source_resources(tenant_id, product_id, project_id, configuration_id, account_id, region):
    scope = [tenant_id, product_id, project_id, configuration_id]
    if (not all(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{2,127}", value) for value in scope)
            or not isinstance(account_id, str) or not re.fullmatch(r"[0-9]{12}", account_id)
            or region != "us-east-1"):
        raise ValueError("security_source_scope_unavailable")
    digest = hashlib.sha256(json.dumps(scope, separators=(",", ":")).encode()).hexdigest()[:16]
    return {
        "iamRoles": [f"arn:aws:iam::{account_id}:role/adp/security/ADP-Security-{digest}"],
        "s3Buckets": [f"arn:aws:s3:::adp-sa-{account_id}-{region}-{digest}"],
    }
