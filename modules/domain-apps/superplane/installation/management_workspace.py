"""Explicit API configuration and issuer node grants for management namespaces."""

import hashlib
import json
import uuid

from .config import LABEL, identity, require


def actor_roles(env):
    config = env.get("management_workspace")
    if config is None:
        return []
    selected = [
        a["document"]
        for a in env.get("credential_controller", {}).get("authorities", [])
        if a["document"]["cluster_id"] == config["cluster_id"]
    ]
    require(
        len(selected) == 1
        and selected[0]["target"] == selected[0]["management_target"],
        "management target requires its installed authority",
    )
    return sorted({selected[0][actor]["role_arn"] for actor in ("issuer", "projector")})


def iam_statements(env):
    roles = actor_roles(env)
    if not roles:
        return []
    from .producer_role import expected_arn

    require(
        env.get("api_producer_role") is not None
        and env["management_workspace"]["bootstrap_role_arn"] == expected_arn(env),
        "management access requires the maintained API producer role",
    )
    return [
        {"Effect": "Allow", "Action": "sts:AssumeRole", "Resource": roles},
        {"Effect": "Allow", "Action": "iam:GetRole", "Resource": [expected_arn(env)]},
    ]


def project(env, docs, pod):
    config = env["management_workspace"]
    require(
        isinstance(config, dict)
        and set(config)
        == {"version", "bootstrap_role_arn", "bootstrap_role_id", "cluster_id"}
        and config["version"] == 1,
        "management_workspace configuration differs",
    )
    require(
        env.get("direct_execution") is True,
        "management namespaces require explicit original issue execution",
    )
    accounts = [
        d
        for d in docs
        if d["kind"] == "ServiceAccount" and d["metadata"]["name"] == "superplane-api"
    ]
    require(
        len(accounts) == 1
        and config["bootstrap_role_arn"]
        == accounts[0]["metadata"]
        .get("annotations", {})
        .get("eks.amazonaws.com/role-arn"),
        "management source must be the installed API IRSA role",
    )
    authorities = env.get("credential_controller", {}).get("authorities", [])
    uuid.UUID(config["cluster_id"])
    selected = [
        a["document"]
        for a in authorities
        if a["document"]["cluster_id"] == config["cluster_id"]
    ]
    require(
        len(selected) == 1
        and selected[0]["target"] == selected[0]["management_target"],
        "management target requires an installed same-cluster credential authority",
    )
    secrets = {a["projection"]["mutator_secret"] for a in selected}
    require(
        len(secrets) == 1,
        "management workspace projection must use one installed mutator Secret",
    )
    serialized = json.dumps(config, sort_keys=True, separators=(",", ":"))
    name = (
        "superplane-management-workspace-"
        + hashlib.sha256(serialized.encode()).hexdigest()[:12]
    )
    metadata = {
        "name": name,
        "namespace": env["namespace"],
        "labels": {LABEL: identity(env)},
    }
    docs.append(
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": metadata,
            "immutable": True,
            "data": {"config.json": serialized},
        }
    )
    api = next(c for c in pod["containers"] if c["name"] == "superplane-api")
    for volume, mount, source in (
        (
            "management-workspace",
            "/var/run/superplane/management-workspace",
            {"configMap": {"name": name, "defaultMode": 420}},
        ),
        (
            "management-members",
            "/var/run/superplane/workspace-credentials",
            {"secret": {"secretName": next(iter(secrets)), "defaultMode": 288}},
        ),
    ):
        pod["volumes"].append({"name": volume, **source})
        api["volumeMounts"].append(
            {"name": volume, "mountPath": mount, "readOnly": True}
        )
    api["env"].extend(
        [
            {
                "name": "SUPERPLANE_MANAGEMENT_WORKSPACE_CONFIG_FILE",
                "value": "/var/run/superplane/management-workspace/config.json",
            },
            {
                "name": "SUPERPLANE_WORKSPACE_CREDENTIALS_DIR",
                "value": "/var/run/superplane/workspace-credentials",
            },
        ]
    )
    # Only the installed issuer receives these privileges. No reader, mutator,
    # Product principal or issue agent receives cluster-wide Node credentials.
    role = "superplane-management-allocation-nodes"
    docs.append(
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "ClusterRole",
            "metadata": {"name": role, "labels": {LABEL: identity(env)}},
            "rules": [
                {
                    "apiGroups": [""],
                    "resources": ["nodes"],
                    "verbs": ["get", "patch", "delete"],
                },
                {
                    "apiGroups": ["cilium.io"],
                    "resources": ["ciliumnodes"],
                    "verbs": ["get"],
                },
                {
                    "apiGroups": ["certificates.k8s.io"],
                    "resources": ["certificatesigningrequests"],
                    "verbs": ["get", "list"],
                },
                {
                    "apiGroups": ["certificates.k8s.io"],
                    "resources": ["certificatesigningrequests/approval"],
                    "verbs": ["update"],
                },
                {
                    "apiGroups": ["certificates.k8s.io"],
                    "resources": ["signers"],
                    "resourceNames": ["kubernetes.io/kubelet-serving"],
                    "verbs": ["approve"],
                },
            ],
        }
    )
    docs.append(
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "ClusterRoleBinding",
            "metadata": {"name": role, "labels": {LABEL: identity(env)}},
            "roleRef": {
                "apiGroup": "rbac.authorization.k8s.io",
                "kind": "ClusterRole",
                "name": role,
            },
            "subjects": [
                {
                    "kind": "Group",
                    "apiGroup": "rbac.authorization.k8s.io",
                    "name": group,
                }
                for group in sorted({a["issuer"]["group"] for a in selected})
            ],
        }
    )
