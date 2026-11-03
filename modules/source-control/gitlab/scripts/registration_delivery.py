"""Validate private, run-bound results of the six *live* registration probes.

This module does not run the probes. A successful Terraform step or a passing
unit test cannot substitute for a receipt produced by the protected live harness.
The workflow must retain the underlying API/TLS/IAM readbacks in private evidence.
"""

import json
import os
import re
import stat
from pathlib import Path

LIVE_CHECKS = frozenset({
    "tenant_scope", "qualification_isolation", "ca_trust",
    "token_scope", "rotation", "revocation",
})

# Each observation is a result of a distinct live oracle, not an Actions step.
# The evidence store is private; neither token nor PEM values belong here.
EXPECTED = {
    "tenant_scope": {"tenant_parent": 37, "product_subgroup": 48, "project": 5,
                     "group_runner_type": "group_type", "shared_runners": False},
    "qualification_isolation": {"qualification_parent": 106, "cross_group_assignment": False},
    "ca_trust": {"https_liveness": 200, "approved_root_verified": True,
                 "manager_ca_read": "allowed", "unrelated_ca_read": "denied"},
    "token_scope": {"manager_own_token_read": "allowed", "manager_other_token_read": "denied",
                    "exporter_token_read": "denied", "registrar_admin_scope": "registrar_only"},
    "rotation": {"old_token_before": "accepted", "old_token_after": "rejected",
                 "new_manager_runner_verified": True},
    "revocation": {"latest_token_after": "rejected", "runner_absent": True,
                   "secret_deletion_scheduled": True},
}


def private_receipt(path):
    path = Path(path)
    info = path.lstat()  # A symlink is not a protected receipt.
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or not 0 < info.st_size <= 65536):
        raise ValueError("private registration receipt required")
    return json.loads(path.read_text())


def verify(receipt, env, account, checkout):
    """Return immutable evidence references only after all live oracles agree."""
    if not isinstance(receipt, dict) or set(receipt) != {
        "schema_version", "source_revision", "workflow_run_id", "run_attempt",
        "account_id", "region", "correlation", "checks",
    }:
        raise ValueError("registration receipt binding invalid")
    binding = {
        "schema_version": 1,
        "source_revision": checkout,
        "workflow_run_id": int(env["GITHUB_RUN_ID"]),
        "run_attempt": int(env["GITHUB_RUN_ATTEMPT"]),
        "account_id": account,
        "region": env["AWS_REGION"],
        "correlation": env["ADP_CORRELATION"],
    }
    if any(type(receipt[key]) is not type(value) or receipt[key] != value for key, value in binding.items()):
        raise ValueError("registration receipt binding invalid")
    checks = receipt["checks"]
    if not isinstance(checks, dict) or set(checks) != LIVE_CHECKS:
        raise ValueError("six live registration checks required")
    refs = {}
    for name, required in EXPECTED.items():
        row = checks[name]
        if not isinstance(row, dict) or set(row) != {"verdict", "observed", "evidence_ref"}:
            raise ValueError("live registration check incomplete")
        observed = row["observed"]
        if (row["verdict"] != "pass" or not isinstance(observed, dict)
                or set(observed) != set(required)
                or any(type(observed[key]) is not type(value) or observed[key] != value
                       for key, value in required.items())):
            raise ValueError("live registration oracle did not pass")
        ref = row["evidence_ref"]
        # A versioned private store is mandatory; no local file or Actions step
        # URL can stand in for the retained live API/IAM/TLS observations.
        if (not isinstance(ref, str) or not re.fullmatch(
                r"s3://[a-z0-9][a-z0-9.-]{2,62}/[a-zA-Z0-9/_=.\-]+\?versionId=[a-zA-Z0-9_.~%-]{1,256}", ref)
                or str(binding["workflow_run_id"]) not in ref
                or name not in ref):
            raise ValueError("versioned live evidence reference required")
        refs[name] = ref
    if len(set(refs.values())) != len(refs):
        raise ValueError("distinct live evidence references required")
    return refs
