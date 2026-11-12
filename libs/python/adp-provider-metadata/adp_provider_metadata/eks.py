"""Exact EKS service-linked access entry, requiring a separate fresh IAM read."""

import re

from . import MetadataRefused

POLICY_PREFIX = "arn:aws:eks::aws:cluster-access-policy/"
EKS_SERVICE_ROLE = "AWSServiceRoleForAmazonEKS"
EKS_SERVICE_PATH = "/aws-service-role/eks.amazonaws.com/"
EKS_SERVICE_POLICIES = {
    POLICY_PREFIX + name
    for name in (
        "AmazonEKSClusterInsightsPolicy",
        "AmazonEKSEventPolicy",
        "AmazonEKSPodIdentityPolicy",
    )
}


def eks_service_entry_role_arn(entry, policies, cluster_arn):
    """Return the sole role to read only after verifying the complete entry shape.

    None means this is not a recognized provider entry. It does not exempt a
    tenant principal. A candidate still requires fresh IAM identity/trust proof.
    """
    match = re.fullmatch(
        r"arn:aws:eks:([a-z0-9-]+):(\d{12}):cluster/([A-Za-z0-9_-]+)",
        cluster_arn or "",
    )
    if match is None:
        return None
    region, account, cluster = match.groups()
    arn = f"arn:aws:iam::{account}:role{EKS_SERVICE_PATH}{EKS_SERVICE_ROLE}"
    if entry.get("principalArn") != arn:
        return None
    expected_entry_prefix = (
        f"arn:aws:eks:{region}:{account}:access-entry/{cluster}/role/"
        f"{account}/{EKS_SERVICE_ROLE}/"
    )
    if (
        entry.get("clusterName") != cluster
        or entry.get("type") != "STANDARD"
        or not re.fullmatch(
            re.escape(expected_entry_prefix)
            + r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}",
            entry.get("accessEntryArn", ""),
        )
        or entry.get("username")
        != f"arn:aws:sts::{account}:assumed-role/{EKS_SERVICE_ROLE}/{{{{SessionName}}}}"
        or entry.get("kubernetesGroups") != ["eks:managed"]
        or entry.get("tags") != {}
        or len(policies) != len(EKS_SERVICE_POLICIES)
        or {p.get("policyArn") for p in policies} != EKS_SERVICE_POLICIES
        or any(
            p.get("accessScope")
            not in ({"type": "cluster"}, {"type": "cluster", "namespaces": []})
            for p in policies
        )
    ):
        raise MetadataRefused("EKS service access entry has unverified authority")
    return arn


def is_eks_service_access_entry(entry, policies, cluster_arn, role):
    """Classify using exact entry/policy shape and caller-supplied fresh IAM proof."""
    arn = eks_service_entry_role_arn(entry, policies, cluster_arn)
    if arn is None:
        return False
    if (
        role.get("Arn") != arn
        or role.get("Path") != EKS_SERVICE_PATH
        or role.get("RoleName") != EKS_SERVICE_ROLE
        or not re.fullmatch(r"AROA[A-Z0-9]{17}", role.get("RoleId", ""))
        or role.get("AssumeRolePolicyDocument")
        != {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"Service": "eks.amazonaws.com"},
                    "Action": "sts:AssumeRole",
                }
            ],
        }
    ):
        raise MetadataRefused("EKS service-linked role identity or trust differs")
    return True
