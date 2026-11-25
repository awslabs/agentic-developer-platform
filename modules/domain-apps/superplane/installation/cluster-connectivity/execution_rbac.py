#!/usr/bin/env python3
"""Render Kubernetes permissions for registered batch or opt-in hybrid execution.

Apply with the existing target cluster operator after reviewing the output.
The group must be the Product role's existing EKS access-entry group.
"""

import argparse
import hashlib
import json
import re


def manifests(
    namespace, group, *, profile="batch", csr_names=(), serving_auth_secret=None
):
    if profile not in {"batch", "hybrid"}:
        raise ValueError("Select the batch or hybrid execution profile")
    if csr_names and profile != "hybrid":
        raise ValueError("Exact CSR approvals require the hybrid profile")
    for csr_name in csr_names:
        if (
            not isinstance(csr_name, str)
            or len(csr_name) > 253
            or not all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                for part in csr_name.split(".")
            )
        ):
            raise ValueError("Provide an exact Kubernetes CSR name")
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

    docs = [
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
                # Standard drain ignores actual DaemonSet-managed Pods wherever
                # installed, after verifying their namespace/name/owner UID.
                {"apiGroups": ["apps"], "resources": ["daemonsets"], "verbs": ["get"]},
            ],
        ),
    ]
    if profile == "hybrid":
        docs[0]["rules"].append(
            {"apiGroups": [""], "resources": ["pods/exec"], "verbs": ["create"]}
        )
        # CSR names are assigned by nodeadm and discovered after the node joins.
        # Approval is scoped to the kubelet-serving signer. The original agent
        # validates its exact operation-owned node and CSR before updating it.
        docs[2]["rules"].append(
            {
                "apiGroups": ["certificates.k8s.io"],
                "resources": ["certificatesigningrequests"],
                "verbs": ["get", "list"],
            }
        )
        approval = {
            "apiGroups": ["certificates.k8s.io"],
            "resources": ["certificatesigningrequests/approval"],
            "verbs": ["update", "patch"],
        }
        if csr_names:
            approval["resourceNames"] = sorted(set(csr_names))
        docs[2]["rules"].extend(
            [
                approval,
                {
                    "apiGroups": ["certificates.k8s.io"],
                    "resources": ["signers"],
                    "resourceNames": ["kubernetes.io/kubelet-serving"],
                    "verbs": ["approve"],
                },
            ]
        )
    if serving_auth_secret is not None:
        if not isinstance(serving_auth_secret, str) or not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", serving_auth_secret
        ):
            raise ValueError("Select the existing serving authentication Secret name")
        docs.extend(
            pair(
                "Role",
                [
                    {
                        "apiGroups": ["apps"],
                        "resources": ["deployments"],
                        "verbs": [
                            "create",
                            "get",
                            "list",
                            "watch",
                            "patch",
                            "update",
                            "delete",
                        ],
                    },
                    {
                        "apiGroups": ["apps"],
                        "resources": ["replicasets"],
                        "verbs": ["get", "list"],
                    },
                    {
                        "apiGroups": [""],
                        "resources": ["services"],
                        "verbs": ["create", "get", "list", "patch", "update", "delete"],
                    },
                    {
                        "apiGroups": [""],
                        "resources": ["services/proxy"],
                        "verbs": ["get", "create"],
                    },
                    {
                        "apiGroups": [""],
                        "resources": ["endpoints"],
                        "verbs": ["get", "list"],
                    },
                    {
                        "apiGroups": ["discovery.k8s.io"],
                        "resources": ["endpointslices"],
                        "verbs": ["get", "list"],
                    },
                    {
                        "apiGroups": [""],
                        "resources": ["secrets"],
                        "resourceNames": [serving_auth_secret],
                        "verbs": ["get"],
                    },
                ],
                namespace,
                suffix="-serving",
            )
        )
    return docs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--group", required=True)
    parser.add_argument("--profile", choices=["batch", "hybrid"], default="batch")
    parser.add_argument(
        "--csr-name",
        action="append",
        default=[],
        help="Exact previously verified kubelet-serving CSR; repeat for multiple nodes",
    )
    parser.add_argument(
        "--serving-auth-secret",
        help="Opt in to namespace serving access and read this existing authentication Secret",
    )
    args = parser.parse_args()
    print(
        json.dumps(
            {
                "apiVersion": "v1",
                "kind": "List",
                "items": manifests(
                    args.namespace,
                    args.group,
                    profile=args.profile,
                    csr_names=args.csr_name,
                    serving_auth_secret=args.serving_auth_secret,
                ),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
