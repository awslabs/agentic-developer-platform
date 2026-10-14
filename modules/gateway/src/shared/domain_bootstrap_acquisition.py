"""Stopped grant acquisition, before component installation, with retained namespace.

This boundary never describes RBAC as absent until native revocation completes.
The exact qualified worker persists each grant intent before its provider call.
"""

import hashlib
import json
import re

KIND = "bootstrap-acquisition-revoked-v1"
PREFIX = (
    "registrar-entry",
    "registrar-policy",
    "workspace-namespace",
    "supervisor-entry",
    "supervisor-cluster-role",
    "supervisor-cluster-binding",
    "supervisor-namespace-role",
    "supervisor-namespace-binding",
    "supervisor-system-role",
    "supervisor-system-binding",
    "installer-entry",
    "installer-cluster-role",
    "installer-cluster-binding",
    "installer-namespace-role",
    "installer-namespace-binding",
    "installer-system-role",
    "installer-system-binding",
)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def require(value):
    if not value:
        raise ValueError("bootstrap grant acquisition boundary is unproven")


def journal_identity(row, *, complete):
    plan, progress = json.loads(row["plan_json"]), json.loads(row["progress_json"])
    grants = plan.get("grants", [])
    require(plan.get("version") == 1 and len(grants) >= len(PREFIX))
    require(tuple(g.get("key") for g in grants[: len(PREFIX)]) == PREFIX)
    require(len({g.get("key") for g in grants}) == len(grants))
    require(all(g.get("generation") == row["generation"] and g.get("cluster_arn") == row["cluster_arn"] for g in grants))
    require(re.fullmatch(r"[a-f0-9]{64}", row["generation"]) and re.fullmatch(r"[a-f0-9]{64}", row["claim"]))
    require(hashlib.sha256((row["operation_id"] + ":" + row["claim"]).encode()).hexdigest() == row["generation"])
    require(row["revoked"] is complete)
    require(progress.get("phase") in ({"revoked"} if complete else {"acquiring", "revoking"}))
    require(not complete or progress.get("complete") is True)
    keys = set(progress) - {"phase", "complete"}
    require(4 <= len(keys) <= len(PREFIX) and keys == set(PREFIX[: len(keys)]))
    require(set(progress) == keys | {"phase"} | ({"complete"} if complete else set()))
    namespace = progress["workspace-namespace"]
    # Acquisition has passed namespace verification. It remains a resource;
    # native cleanup cannot remove it or change its adoption record.
    require(set(namespace) == {"phase", "identity"} and namespace["phase"] in {"adopted", "granted"})
    namespace_identity = namespace["identity"]
    require(namespace_identity.get("uid") and re.fullmatch(r"[a-f0-9]{64}", namespace_identity.get("generation", "")))
    require(namespace_identity.get("labels", {}).get("superplane.aws-e/bootstrap-owner") == row["workspace_id"])
    ns = grants[2]
    require(ns.get("kind") == "kubernetes" and ns.get("lifetime") == "resource" and ns.get("actor") == "registrar")
    require(ns.get("body", {}).get("kind") == "Namespace" and ns["body"].get("apiVersion") == "v1")
    require(ns["body"].get("metadata", {}).get("labels", {}).get("superplane.aws-e/bootstrap-owner") == row["workspace_id"])
    stem = "sp-bootstrap-" + row["generation"][:24]
    entries = {g["actor"]: g for g in grants[: len(PREFIX)] if g.get("kind") == "eks-entry"}
    require(set(entries) == {"registrar", "supervisor", "installer"})
    for actor, entry in entries.items():
        require(entry["key"] == actor + "-entry" and entry.get("groups") == [stem + ":" + actor])
        require(entry.get("username") == stem + ":" + actor + ":{{SessionName}}")
        require(entry.get("client_token") == hashlib.sha256((row["generation"] + ":" + actor).encode()).hexdigest())
        require(entry.get("lifetime") == ("workspace" if actor == "supervisor" else "temporary"))
    require(
        grants[1]
        == {
            **entries["registrar"],
            "key": "registrar-policy",
            "kind": "eks-policy",
            "policy_arn": "arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy",
            "scope": {"type": "cluster"},
        }
    )
    for index, spec in enumerate(grants[: len(keys)]):
        key = spec["key"]
        if key == "workspace-namespace":
            continue
        status = progress[key]
        require(set(status) <= {"phase", "identity"})
        require(status.get("phase") in ({"revoked"} if complete else {"granted", "grant_intent", "revoke_intent", "revoked"}))
        if status["phase"] == "grant_intent":
            require(index == len(keys) - 1 and "identity" not in status)
        identity = status.get("identity")
        require(identity is not None or index == len(keys) - 1 and status["phase"] != "granted")
        if identity is None:
            continue
        require(identity.get("generation") == row["generation"])
        if spec["kind"].startswith("eks-"):
            entry = entries[spec["actor"]]
            require(identity.get("groups") == entry["groups"] and identity.get("username") == entry["username"])
            require(identity.get("arn", "").startswith(row["cluster_arn"].replace(":cluster/", ":access-entry/") + "/"))
            if spec["kind"] == "eks-policy":
                require(identity["arn"] == progress["registrar-entry"]["identity"]["arn"])
                require(identity.get("policy_arn") == spec["policy_arn"] and identity.get("associated_at"))
                require(identity.get("scope") in ({"type": "cluster"}, {"type": "cluster", "namespaces": []}))
        else:
            require(spec["kind"] == "kubernetes" and spec["lifetime"] in {"temporary", "workspace"})
            require(spec["body"]["kind"] in {"Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding"})
            require(identity.get("uid") and re.fullmatch(r"[a-f0-9]{64}", identity.get("digest", "")))
    return {
        **{k: row[k] for k in ("operation_id", "org_id", "workspace_id", "cluster_arn", "generation", "claim")},
        "plan_sha256": digest(plan),
        "acquisition_prefix": grants[: len(keys)],
        "retained_namespace": {"grant": ns, "progress": namespace},
        **({"revoked_progress_sha256": digest(progress)} if complete else {"acquiring_progress_sha256": digest(progress)}),
    }
