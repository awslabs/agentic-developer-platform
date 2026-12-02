"""Sealed known-identity acquisition cleanup after native unknown settlement.

No component inventory is synthesized. The ordinary acquisition engine retains
its prefix journal, namespace, SQL fences and independent revocation checks.
"""

import copy
import json

from .acquisition_recovery import KIND
from .closed_cleanup_permit import digest, require


def validate_qualification(value):
    from harness_jobs import settled_bootstrap

    require(value["evidence_kind"] == KIND)
    closure = settled_bootstrap.validate(value["settled_bootstrap"])
    require(closure["kind"] == settled_bootstrap.KIND)
    plan, progress = value["retained_plan"], value["retained_progress"]
    prefix = value["acquisition_prefix"]
    require(plan["version"] == 1 and 4 <= len(prefix) <= len(plan["grants"]))
    require(prefix == plan["grants"][: len(prefix)])
    require(value["plan_sha256"] == digest(plan))
    require(value["acquiring_progress_sha256"] == digest(progress))
    keys = {s["key"] for s in prefix}
    markers = (
        {"prerequisite_inventory"} if "prerequisite_inventory" in progress else set()
    )
    require(set(progress) == keys | markers | {"phase"})
    require(progress["phase"] in {"acquiring", "revoking"})
    # This service-held path requires every attempted grant's original identity.
    # A lost create without an identity needs its separate native reconciliation.
    require(
        all(
            set(progress[key]) == {"phase", "identity"}
            and isinstance(progress[key]["identity"], dict)
            and progress[key]["identity"]
            for key in keys
        )
    )
    entries = {s["key"] for s in plan["grants"] if s["kind"] == "eks-entry"}
    require(entries == {"registrar-entry", "supervisor-entry", "installer-entry"})
    require(entries <= keys)
    namespace = prefix[2]
    require(
        namespace["key"] == "workspace-namespace"
        and namespace["lifetime"] == "resource"
    )
    require(
        value["retained_namespace"]
        == {"grant": namespace, "progress": progress[namespace["key"]]}
    )
    require(progress[namespace["key"]]["phase"] in {"adopted", "granted"})
    for spec in prefix:
        require(
            spec["generation"] == value["generation"]
            and spec["cluster_arn"] == value["cluster_arn"]
        )
        status = progress[spec["key"]]
        if spec["kind"] == "kubernetes":
            require(status["identity"].get("uid") and status["identity"].get("digest"))
        if spec != namespace:
            require(status["phase"] in {"granted", "revoke_intent", "revoked"})
            require(status["identity"].get("generation") == value["generation"])
    return closure


def journal_bound(qualification, rows):
    from harness_jobs import settled_bootstrap

    require(len(rows) == 1)
    row = settled_bootstrap.journal_bound(qualification["settled_bootstrap"], rows[0])
    require(
        all(
            row[k] == qualification[k]
            for k in (
                "generation",
                "claim",
                "operation_id",
                "org_id",
                "workspace_id",
                "cluster_arn",
            )
        )
    )
    require(json.loads(row["plan_json"]) == qualification["retained_plan"])
    return row


def cleanup_revalidator(qualification, descriptor, *, read_snapshot, read_expiry):
    from .closed_cleanup_boundary import expired

    expected = copy.deepcopy(qualification)
    validate_qualification(expected)
    initial = expected["retained_progress"]
    keys = {s["key"] for s in expected["acquisition_prefix"]}
    markers = {k: v for k, v in initial.items() if k not in keys | {"phase"}}

    def revalidate():
        first = read_expiry()
        expired(descriptor, first)
        row = journal_bound(expected, read_snapshot()["journals"])
        progress = json.loads(row["progress_json"])
        require(progress["phase"] in {initial["phase"], "revoking", "revoked"})
        complete = progress["phase"] == "revoked"
        require(
            row["revoked"] is complete
            and (not complete or progress.get("complete") is True)
        )
        require(
            set(progress)
            == keys | set(markers) | {"phase"} | ({"complete"} if complete else set())
        )
        require(all(progress[k] == v for k, v in markers.items()))
        for key in keys:
            before, after = initial[key], progress[key]
            require(
                set(after) == set(before) and after["identity"] == before["identity"]
            )
            allowed = (
                {before["phase"]}
                if key == "workspace-namespace" or before["phase"] == "revoked"
                else {before["phase"], "revoke_intent", "revoked"}
            )
            require(after["phase"] in allowed)
            require(
                not complete
                or key == "workspace-namespace"
                or after["phase"] == "revoked"
            )
        require(first == read_expiry())
        return copy.deepcopy(expected)

    revalidate()
    return revalidate
