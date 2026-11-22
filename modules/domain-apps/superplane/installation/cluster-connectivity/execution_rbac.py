#!/usr/bin/env python3
"""Render opt-in Kubernetes permissions for registered AWS batch execution.

Apply with the existing target cluster operator after reviewing the output.
The group must be the Product role's existing EKS access-entry group.
"""

import argparse
import hashlib
import json
import re


def manifests(namespace, group):
    if not re.fullmatch(
        r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", namespace
    ) or namespace in {
        "default",
        "kube-system",
        "kube-public",
        "kube-node-lease",
    }:
        raise ValueError("Select a dedicated registered workspace namespace")
    if not re.fullmatch(r"adp-superplane-registration-[a-f0-9]{20}", group):
        raise ValueError("Use the existing Product registration access group")
    name = (
        "superplane-batch-"
        + hashlib.sha256((namespace + ":" + group).encode()).hexdigest()[:20]
    )
    labels = {"app.kubernetes.io/managed-by": "superplane-registered-batch-access"}
    subject = [
        {"kind": "Group", "name": group, "apiGroup": "rbac.authorization.k8s.io"}
    ]

    def pair(kind, rules, ns=None, suffix=""):
        metadata = {"name": name + suffix, "labels": labels}
        if ns:
            metadata["namespace"] = ns
        return [
            {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": kind,
                "metadata": metadata,
                "rules": rules,
            },
            {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": kind + "Binding",
                "metadata": metadata,
                "subjects": subject,
                "roleRef": {
                    "apiGroup": "rbac.authorization.k8s.io",
                    "kind": kind,
                    "name": name + suffix,
                },
            },
        ]

    return [
        *pair(
            "Role",
            [
                {
                    "apiGroups": ["batch"],
                    "resources": ["jobs"],
                    "verbs": ["create", "get", "list", "delete"],
                },
                {
                    "apiGroups": [""],
                    "resources": ["pods"],
                    "verbs": ["get", "list", "watch"],
                },
                {"apiGroups": [""], "resources": ["pods/log"], "verbs": ["get"]},
            ],
            namespace,
        ),
        *pair(
            "ClusterRole",
            [
                # Node inventory and UID/resourceVersion-fenced cordon/removal.
                {
                    "apiGroups": [""],
                    "resources": ["nodes"],
                    "verbs": ["get", "list", "patch", "delete"],
                },
                # Cleanup must detect unrelated Pods anywhere on the exact node.
                {"apiGroups": [""], "resources": ["pods"], "verbs": ["list"]},
            ],
        ),
        # Cleanup checks the actual owning DaemonSet UID before ignoring system Pods.
        *pair(
            "Role",
            [{"apiGroups": ["apps"], "resources": ["daemonsets"], "verbs": ["get"]}],
            "kube-system",
            "-system-observer",
        ),
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--group", required=True)
    args = parser.parse_args()
    print(
        json.dumps(
            {
                "apiVersion": "v1",
                "kind": "List",
                "items": manifests(args.namespace, args.group),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
