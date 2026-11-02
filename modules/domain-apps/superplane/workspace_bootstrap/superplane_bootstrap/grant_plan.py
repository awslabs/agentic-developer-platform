"""Compile service-owned bootstrap grants from the verified release and target.

The registrar's EKS administration is temporary and confined to one cluster.
The installer has named cluster-object permissions and namespaced installation
permissions. A separate workspace supervisor retains inventory/SAR reads and
the scheduling interlock; it cannot install workloads, read secrets or edit RBAC.
Requests never supply policy documents, groups or grant names.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256

from .components import _namespace_labels
from .errors import BootstrapRefused
from .kube_grants import GENERATION_ANNOTATION

ADMIN_POLICY = "arn:aws:eks::aws:cluster-access-policy/AmazonEKSClusterAdminPolicy"
RBAC = "rbac.authorization.k8s.io"


@dataclass(frozen=True)
class BootstrapRelease:
    namespace: str
    service_account: str
    controller: str
    enforce_version: str
    crds: tuple[str, ...]
    system_workloads: tuple[str, ...] = ("coredns",)
    reader_renewal: bool = False

    def __post_init__(self):
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", self.namespace):
            raise BootstrapRefused("workspace namespace must be a Kubernetes DNS label")
        if not re.fullmatch(r"v1\.[0-9]+", self.enforce_version):
            raise BootstrapRefused("bootstrap requires a pinned Pod Security version")
        if not self.system_workloads or len(set(self.system_workloads)) != len(
            self.system_workloads
        ):
            raise BootstrapRefused(
                "bootstrap requires a nonempty pinned system workload inventory"
            )
        for name in (
            self.namespace,
            self.service_account,
            self.controller,
            *self.crds,
            *self.system_workloads,
        ):
            if not isinstance(name, str) or not re.fullmatch(
                r"[a-z0-9][a-z0-9.-]{0,251}[a-z0-9]|[a-z0-9]", name
            ):
                raise BootstrapRefused(
                    "bootstrap release contains an invalid Kubernetes name"
                )
        if self.namespace in {
            "default",
            "kube-system",
            "kube-public",
            "kube-node-lease",
        }:
            raise BootstrapRefused("bootstrap requires a dedicated workspace namespace")
        if not self.crds or len(set(self.crds)) != len(self.crds):
            raise BootstrapRefused("bootstrap requires a pinned CRD inventory")


def rule(group, resources, verbs, names=()):
    value = {"apiGroups": [group], "resources": list(resources), "verbs": list(verbs)}
    if names:
        value["resourceNames"] = list(names)
    return value


def compile_grants(
    journal, release: BootstrapRelease, principals, *, controller_mode="management"
):
    """Names and usernames bind to this real reservation generation."""
    if controller_mode not in {"management", "legacy"}:
        raise BootstrapRefused("bootstrap controller mode is not recognized")
    if (
        set(principals) != {"registrar", "installer", "supervisor"}
        or len(set(principals.values())) != 3
    ):
        raise BootstrapRefused(
            "registrar, installer and supervisor require distinct service roles"
        )
    target, generation = journal.target, journal.generation
    prefix = f"arn:aws:iam::{target.account_id}:role/"
    if any(
        not isinstance(p, str) or not p.startswith(prefix) or len(p) <= len(prefix)
        for p in principals.values()
    ):
        raise BootstrapRefused(
            "bootstrap roles must belong to the verified target account"
        )
    stem = "sp-bootstrap-" + generation[:24]
    grants = []

    def entry(actor, lifetime="temporary"):
        value = {
            "key": actor + "-entry",
            "kind": "eks-entry",
            "actor": actor,
            "cluster_arn": target.cluster_arn,
            "generation": generation,
            "principal_arn": principals[actor],
            "groups": [stem + ":" + actor],
            "username": stem + ":" + actor + ":{{SessionName}}",
            "client_token": sha256((generation + ":" + actor).encode()).hexdigest(),
            "lifetime": lifetime,
        }
        grants.append(value)
        return value

    def kube(
        key,
        kind,
        name,
        contents,
        *,
        namespace=None,
        lifetime="temporary",
        actor="installer",
    ):
        metadata = {"name": name, "annotations": {GENERATION_ANNOTATION: generation}}
        if namespace:
            metadata["namespace"] = namespace
        body = {
            "apiVersion": "v1" if kind == "Namespace" else RBAC + "/v1",
            "kind": kind,
            "metadata": metadata,
            **contents,
        }
        value = {
            "key": key,
            "kind": "kubernetes",
            "actor": actor,
            "cluster_arn": target.cluster_arn,
            "generation": generation,
            "body": body,
            "lifetime": lifetime,
        }
        grants.append(value)
        return value

    def role_pair(
        key,
        rules,
        actor,
        *,
        namespace=None,
        lifetime="temporary",
        subject_group=None,
        original_allocation_id=None,
    ):
        name = stem + "-" + key
        kind = "Role" if namespace else "ClusterRole"
        kube(
            key + "-role",
            kind,
            name,
            {"rules": rules},
            namespace=namespace,
            lifetime=lifetime,
            actor=actor,
        )
        kube(
            key + "-binding",
            kind + "Binding",
            name,
            {
                "roleRef": {"apiGroup": RBAC, "kind": kind, "name": name},
                "subjects": [
                    {
                        "apiGroup": RBAC,
                        "kind": "Group",
                        "name": subject_group or stem + ":" + actor,
                    }
                ],
            },
            namespace=namespace,
            lifetime=lifetime,
            actor=actor,
        )
        if original_allocation_id is not None:
            for item in grants[-2:]:
                item["original_allocation_id"] = original_allocation_id
                item["cleanup_group"] = subject_group

    registrar = entry("registrar")
    grants.append(
        {
            **registrar,
            "key": "registrar-policy",
            "kind": "eks-policy",
            "policy_arn": ADMIN_POLICY,
            "scope": {"type": "cluster"},
        }
    )

    # The registrar establishes the namespace before namespaced RBAC can exist.
    # An existing namespace is only adopted after its admission labels are checked.
    namespace = kube(
        "workspace-namespace",
        "Namespace",
        release.namespace,
        {},
        lifetime="resource",
        actor="registrar",
    )
    namespace["body"]["metadata"]["labels"] = _namespace_labels(
        target, release.enforce_version
    )

    if controller_mode == "management" and release.reader_renewal:
        # The installed renewer has its own EKS entry, owned by app Terraform.
        # Bootstrap delegates only TokenRequest for the observed reader SA. The
        # reader itself never receives these rights. On unsuccessful bootstrap
        # these grants are revoked; successful registration retains them for
        # renewal independently of the completed execution lease.
        reader_group = "superplane:workspace-reader:" + target.workspace_id
        role_pair(
            "reader-issuer-cluster",
            [
                rule("", ["namespaces"], ["get"], [release.namespace]),
                # Discover every namespace for effective reader-RBAC checks.
                rule("", ["namespaces"], ["list"]),
            ],
            "registrar",
            lifetime="workspace",
            subject_group=reader_group,
        )
        role_pair(
            "reader-issuer-namespace",
            [
                rule("", ["serviceaccounts"], ["get"], [release.service_account]),
                rule(
                    "", ["serviceaccounts/token"], ["create"], [release.service_account]
                ),
            ],
            "registrar",
            namespace=release.namespace,
            lifetime="workspace",
            subject_group=reader_group,
        )

    entry("supervisor", "workspace")
    read_cluster = [
        rule("", ["namespaces", "nodes"], ["get", "list"]),
        rule("", ["nodes"], ["patch"]),
        rule(RBAC, ["clusterroles", "clusterrolebindings"], ["get", "list"]),
        rule("apps", ["deployments"], ["get", "list"]),
        rule("apiextensions.k8s.io", ["customresourcedefinitions"], ["get", "list"]),
        rule("authorization.k8s.io", ["subjectaccessreviews"], ["create"]),
    ]
    if getattr(journal, "original_allocation_id", None) is not None:
        read_cluster.append(
            rule(
                "admissionregistration.k8s.io",
                ["validatingadmissionpolicies", "validatingadmissionpolicybindings"],
                ["get"],
                [stem + "-retirement"],
            )
        )
    role_pair("supervisor-cluster", read_cluster, "supervisor", lifetime="workspace")
    role_pair(
        "supervisor-namespace",
        [
            rule("", ["serviceaccounts"], ["get", "list"]),
            rule(RBAC, ["roles", "rolebindings"], ["get", "list"]),
            rule("coordination.k8s.io", ["leases"], ["get"], ["superplane-controller"]),
        ],
        "supervisor",
        namespace=release.namespace,
        lifetime="workspace",
    )

    role_pair(
        "supervisor-system",
        [rule(RBAC, ["roles", "rolebindings"], ["get", "list"])],
        "supervisor",
        namespace="kube-system",
        lifetime="workspace",
    )

    entry("installer")
    controller_role = release.service_account + "-workspace"
    controller_cluster_role = (
        release.service_account + "-" + release.namespace + "-cluster"
    )
    role_pair(
        "installer-cluster",
        [
            rule("", ["namespaces"], ["get"], [release.namespace]),
            rule("", ["nodes"], ["get", "list"]),
            # A ClusterRole collection CREATE has no authorization request name,
            # so named escalate cannot cover it. Hold the controller's actual
            # cluster rules for Kubernetes' no-escalation fallback instead.
            rule("superplane.ai", ["nodepools"], ["list", "watch"]),
            rule("apps", ["deployments"], ["get", "list"]),
            rule(
                "apiextensions.k8s.io",
                ["customresourcedefinitions"],
                ["create", "list"],
            ),
            rule(
                "apiextensions.k8s.io",
                ["customresourcedefinitions"],
                ["get", "patch"],
                release.crds,
            ),
            rule(RBAC, ["clusterroles", "clusterrolebindings"], ["create", "list"]),
            rule(
                RBAC,
                ["clusterroles"],
                ["get", "patch", "bind", "escalate"],
                [controller_cluster_role],
            ),
            rule(
                RBAC,
                ["clusterrolebindings"],
                ["get", "patch"],
                [controller_cluster_role],
            ),
            rule("authorization.k8s.io", ["subjectaccessreviews"], ["create"]),
        ],
        "installer",
    )
    role_pair(
        "installer-namespace",
        [
            rule("", ["serviceaccounts"], ["create", "list"]),
            rule("", ["serviceaccounts"], ["get", "patch"], [release.service_account]),
            rule("", ["pods"], ["create", "get", "list", "watch"]),
            rule("", ["pods"], ["delete"], ["imds-probe-ipv4", "imds-probe-ipv6"]),
            rule(
                "",
                ["pods/attach"],
                ["create", "get"],
                ["imds-probe-ipv4", "imds-probe-ipv6"],
            ),
            # Likewise, Role CREATE must be covered by held RBAC rules. These
            # reads match the controller Role and remain in this namespace.
            rule("", ["pods/log"], ["get"]),
            rule("apps", ["replicasets"], ["list"]),
            rule("batch", ["jobs"], ["get"]),
            rule("superplane.ai", ["superplanenodes"], ["list", "watch"]),
            # Only recovery of a historical per-workspace controller needs
            # Deployment writes. The canonical manager lives elsewhere.
            *(
                [
                    rule("apps", ["deployments"], ["create"]),
                    rule(
                        "apps",
                        ["deployments"],
                        ["get", "patch", "watch"],
                        [release.controller],
                    ),
                ]
                if controller_mode == "legacy"
                else []
            ),
            rule(RBAC, ["roles", "rolebindings"], ["create", "list"]),
            rule(
                RBAC, ["roles"], ["get", "patch", "bind", "escalate"], [controller_role]
            ),
            rule(RBAC, ["rolebindings"], ["get", "patch"], [controller_role]),
            rule("coordination.k8s.io", ["leases"], ["get"], ["superplane-controller"]),
        ],
        "installer",
        namespace=release.namespace,
    )
    role_pair(
        "installer-system",
        [
            rule("apps", ["deployments"], ["get", "patch"], release.system_workloads),
        ],
        "installer",
        namespace="kube-system",
    )
    original_allocation = getattr(journal, "original_allocation_id", None)
    if original_allocation is not None:
        if (
            target.is_adopted
            or not isinstance(original_allocation, str)
            or not original_allocation
        ):
            raise BootstrapRefused(
                "cleanup grants require the original managed allocation"
            )
        cleanup = {
            "actor": "registrar",
            "lifetime": "workspace",
            "subject_group": stem + ":cleanup",
            "original_allocation_id": original_allocation,
        }
        from .retirement_fence import GROUP as fence_group
        from .retirement_fence import WORKLOADS, documents

        fence_name = stem + "-retirement"
        for body, suffix in zip(
            documents(fence_name, generation), ("policy", "binding"), strict=True
        ):
            grants.append(
                {
                    "key": "retirement-fence-" + suffix,
                    "kind": "kubernetes",
                    "actor": "registrar",
                    "cluster_arn": target.cluster_arn,
                    "generation": generation,
                    "body": body,
                    "lifetime": "workspace",
                    "original_allocation_id": original_allocation,
                }
            )
        role_pair(
            "cleanup-cluster",
            [
                rule(
                    fence_group,
                    [
                        "validatingadmissionpolicies",
                        "validatingadmissionpolicybindings",
                    ],
                    ["get", "patch"],
                    [fence_name],
                ),
                *[
                    rule(
                        group,
                        [
                            resource
                            for version, _kind, resource in WORKLOADS
                            if (version.split("/")[0] if "/" in version else "")
                            == group
                        ],
                        ["get", "list"],
                    )
                    for group in ("", "apps", "batch")
                ],
                rule("", ["namespaces"], ["get", "delete"], [release.namespace]),
                rule(
                    RBAC,
                    ["clusterroles", "clusterrolebindings"],
                    ["get", "delete"],
                    [
                        stem + "-cleanup-cluster",
                        stem + "-supervisor-cluster",
                        controller_cluster_role,
                        *(
                            [stem + "-reader-issuer-cluster"]
                            if release.reader_renewal
                            else []
                        ),
                    ],
                ),
            ],
            **cleanup,
        )
        role_pair(
            "cleanup-namespace",
            [
                rule("", ["secrets"], ["list"]),
                rule(
                    "",
                    ["serviceaccounts"],
                    ["get", "delete"],
                    [release.service_account],
                ),
                rule(
                    RBAC,
                    ["roles", "rolebindings"],
                    ["get", "delete"],
                    [
                        controller_role,
                        stem + "-supervisor-namespace",
                        stem + "-cleanup-namespace",
                        *(
                            [stem + "-reader-issuer-namespace"]
                            if release.reader_renewal
                            else []
                        ),
                    ],
                ),
                *(
                    [
                        rule(
                            "apps",
                            ["deployments"],
                            ["get", "delete"],
                            [release.controller],
                        )
                    ]
                    if controller_mode == "legacy"
                    else []
                ),
            ],
            namespace=release.namespace,
            **cleanup,
        )
        role_pair(
            "cleanup-system",
            [
                rule(
                    RBAC,
                    ["roles", "rolebindings"],
                    ["get", "delete"],
                    [stem + "-supervisor-system", stem + "-cleanup-system"],
                )
            ],
            namespace="kube-system",
            **cleanup,
        )
    return {"version": 1, "grants": grants}
