"""Validate protected, run-bound registration probe receipts; never run probes."""

import hashlib
import json
import os
import re
import stat
from pathlib import Path

LIVE_CHECKS = frozenset({
    "registration-product-group", "registration-qualification-groups", "ca-root-verified",
    "group-token-scope", "runner-revocation", "instance-no-unreviewed-change",
})


def private_receipt(path):
    path = Path(path)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or not 0 < info.st_size <= 65536):
        raise ValueError("private registration receipt required")
    return json.loads(path.read_text())


def target_binding(env):
    """Targets come from reviewed protected configuration, independently of observations."""
    targets = json.loads(env["ADP_REGISTRATION_TARGETS_JSON"])
    ids = {"tenant_parent", "product_subgroup", "project", "qualification_parent"}
    hashes = {"approved_root_sha256", "reviewed_plan_sha256"}
    if (not isinstance(targets, dict) or set(targets) != ids | hashes
            or any(type(targets[key]) is not int or targets[key] <= 0 for key in ids)
            or len({targets[key] for key in ids - {"project"}}) != 3
            or any(not isinstance(targets[key], str) or not re.fullmatch(r"[0-9a-f]{64}", targets[key]) for key in hashes)):
        raise ValueError("reviewed registration targets required")
    canonical = json.dumps(targets, sort_keys=True, separators=(",", ":")).encode()
    return targets, hashlib.sha256(canonical).hexdigest()


def expected_observations(targets):
    return {
        "registration-product-group": {
            "tenant_parent": targets["tenant_parent"], "product_subgroup": targets["product_subgroup"],
            "project": targets["project"], "tenant_members_verified": True,
            "product_namespace_verified": True, "group_runner_type": "group_type",
            "runner_paused": True, "shared_runners": False,
        },
        "registration-qualification-groups": {
            "qualification_parent": targets["qualification_parent"],
            "tenant_members_verified": True, "distinct_parent": True,
            "group_runner_type": "group_type", "runner_paused": True,
            "cross_group_assignment": False,
        },
        "ca-root-verified": {
            "approved_root_sha256": targets["approved_root_sha256"], "https_liveness": 200,
            "chain_verified": True, "stored_bundle_readback_verified": True,
        },
        "group-token-scope": {
            "group_bound_secrets_verified": True, "runner_group_assignment_verified": True,
            "run_untagged": False, "locked": True,
            "admin_secret_policy_verified": True, "token_secret_policies_verified": True,
        },
        "runner-revocation": {
            "owned_probe_runner": True, "token_before": "accepted",
            "token_after": "rejected", "runner_absent": True,
        },
        "instance-no-unreviewed-change": {
            "reviewed_plan_sha256": targets["reviewed_plan_sha256"],
            "applied_plan_matches_review": True, "post_apply_zero_change_plan": True,
        },
    }


def verify(receipt, env, account, checkout):
    """Return versioned references only after the exact accepted live checks agree."""
    targets, targets_sha = target_binding(env)
    binding = {
        "schema_version": 1, "source_revision": checkout,
        "workflow_run_id": int(env["GITHUB_RUN_ID"]),
        "run_attempt": int(env["GITHUB_RUN_ATTEMPT"]),
        "account_id": account, "region": env["AWS_REGION"],
        "correlation": env["ADP_CORRELATION"], "targets_sha256": targets_sha,
    }
    if (not isinstance(receipt, dict) or set(receipt) != set(binding) | {"checks"}
            or any(type(receipt[key]) is not type(value) or receipt[key] != value for key, value in binding.items())):
        raise ValueError("registration receipt binding invalid")
    checks = receipt["checks"]
    if not isinstance(checks, dict) or set(checks) != LIVE_CHECKS:
        raise ValueError("six live registration checks required")
    refs = {}
    for name, required in expected_observations(targets).items():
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
        # Exact run/attempt/check path prevents a substring of a stale run from
        # qualifying. These references identify retained private probe readbacks.
        if (not isinstance(ref, str) or not re.fullmatch(
                r"s3://[a-z0-9][a-z0-9.-]{2,62}/[a-zA-Z0-9/_=.\-]+\?versionId=[a-zA-Z0-9_.~%-]{1,256}", ref)
                or f"/runs/{binding['workflow_run_id']}/attempts/{binding['run_attempt']}/{name}.json?versionId=" not in ref):
            raise ValueError("versioned live evidence reference required")
        refs[name] = ref
    if len(set(refs.values())) != len(refs):
        raise ValueError("distinct live evidence references required")
    return refs
