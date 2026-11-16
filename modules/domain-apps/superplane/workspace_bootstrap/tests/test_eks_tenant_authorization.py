"""EKS policies are additive to RBAC; neither source may be omitted."""

import pytest

from superplane_bootstrap.errors import BootstrapRefused
from superplane_bootstrap.tenant_authorization import (
    eks_tenant_principals,
    POLICY_PREFIX,
)

ARN = "arn:aws:iam::000000000001:role/editor"


def reader(
    *, scope="namespace", policy="AmazonEKSEditPolicy", external=(), malformed=False
):
    calls = []

    def read(*args):
        calls.append(args)
        if args[1] == "list-identity-provider-configs":
            return {"identityProviderConfigs": list(external)}
        if args[1] == "list-access-entries":
            return {"accessEntries": [ARN]}
        if args[1] == "describe-access-entry":
            return {
                "accessEntry": {
                    "principalArn": ARN,
                    "type": "STANDARD",
                    "username": "editor:{{SessionName}}",
                    "kubernetesGroups": ["editors"],
                }
            }
        if args[1] == "list-associated-access-policies":
            return (
                {}
                if malformed
                else {
                    "associatedAccessPolicies": [
                        {
                            "policyArn": POLICY_PREFIX + policy,
                            "accessScope": {"type": scope, "namespaces": ["workspace"]},
                        }
                    ]
                }
            )
        raise AssertionError(args)

    return read, calls


def test_namespace_policy_principal_is_checked_even_without_rolebinding():
    read, calls = reader()
    assert eks_tenant_principals(read, "cluster", "") == [
        ("editor:{{SessionName}}", ("editors",))
    ]
    assert len(calls) == 4


@pytest.mark.parametrize(
    "kwargs",
    [
        {"scope": "cluster"},
        {"policy": "AmazonEKSClusterAdminPolicy"},
        {"policy": "UnknownPolicy"},
        {"external": [{"name": "external", "type": "oidc"}]},
        {"malformed": True},
    ],
)
def test_unknown_or_cluster_authority_cannot_prove_namespace_isolation(kwargs):
    read, _ = reader(**kwargs)
    with pytest.raises(BootstrapRefused):
        eks_tenant_principals(read, "cluster", "")


def test_provider_inventory_failure_cannot_become_empty_tenant_set():
    def denied(*args):
        raise BootstrapRefused("synthetic denied read")

    with pytest.raises(BootstrapRefused):
        eks_tenant_principals(denied, "cluster", "")


def test_named_bootstrap_principal_still_requires_tenant_rbac_review():
    # Naming an ARN is not evidence of an operation-bound temporary grant or
    # its revocation. Retained namespace authority must still reach the SARs.
    read, calls = reader()
    assert eks_tenant_principals(read, "cluster", ARN) == [
        ("editor:{{SessionName}}", ("editors",))
    ]
    assert any(call[1] == "list-associated-access-policies" for call in calls)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"scope": "cluster"},
        {"policy": "AmazonEKSClusterAdminPolicy"},
        {"malformed": True},
    ],
)
def test_named_bootstrap_principal_cannot_hide_residual_or_unknown_authority(kwargs):
    read, _ = reader(**kwargs)
    with pytest.raises(BootstrapRefused):
        eks_tenant_principals(read, "cluster", ARN)


@pytest.fixture
def service_reader():
    from types import SimpleNamespace
    from superplane_bootstrap.tenant_authorization import EKS_SERVICE_POLICIES

    cluster = "arn:aws:eks:us-west-2:000000000001:cluster/fixture"
    arn = "arn:aws:iam::000000000001:role/aws-service-role/eks.amazonaws.com/AWSServiceRoleForAmazonEKS"
    entry = {
        "principalArn": arn,
        "clusterName": "fixture",
        "type": "STANDARD",
        "accessEntryArn": "arn:aws:eks:us-west-2:000000000001:access-entry/fixture/role/000000000001/AWSServiceRoleForAmazonEKS/00000000-0000-0000-0000-000000000001",
        "username": "arn:aws:sts::000000000001:assumed-role/AWSServiceRoleForAmazonEKS/{{SessionName}}",
        "kubernetesGroups": ["eks:managed"],
        "tags": {},
    }
    role = {
        "Arn": arn,
        "RoleName": "AWSServiceRoleForAmazonEKS",
        "Path": "/aws-service-role/eks.amazonaws.com/",
        "RoleId": "AROA" + "A" * 17,
        "AssumeRolePolicyDocument": {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"Service": "eks.amazonaws.com"},
                    "Action": "sts:AssumeRole",
                }
            ],
        },
    }
    policies = [
        {"policyArn": p, "accessScope": {"type": "cluster", "namespaces": []}}
        for p in sorted(EKS_SERVICE_POLICIES)
    ]
    calls = []

    def read(service, action, *args):
        calls.append((service, action, args))
        if action == "list-identity-provider-configs":
            return {"identityProviderConfigs": []}
        if action == "list-access-entries":
            return {"accessEntries": [entry["principalArn"]]}
        if action == "describe-access-entry":
            return {"accessEntry": entry}
        if action == "list-associated-access-policies":
            return {"associatedAccessPolicies": policies}
        if service == "iam" and action == "get-role":
            assert args == ("--role-name", "AWSServiceRoleForAmazonEKS")
            return {"Role": role}
        raise AssertionError((service, action, args))

    return SimpleNamespace(
        read=read,
        entry=entry,
        role=role,
        policies=policies,
        calls=calls,
        cluster=cluster,
    )


def test_eks_service_identity_is_live_verified_without_tenant_exemption(service_reader):
    s = service_reader
    assert eks_tenant_principals(s.read, "fixture", "", cluster_arn=s.cluster) == []
    assert s.calls[-1][:2] == ("iam", "get-role")
    # Every fresh census re-reads IAM; there is no cached service exemption.
    s.role["AssumeRolePolicyDocument"]["Statement"][0]["Principal"] = {"AWS": ARN}
    with pytest.raises(BootstrapRefused, match="identity or trust"):
        eks_tenant_principals(s.read, "fixture", "", cluster_arn=s.cluster)


@pytest.mark.parametrize(
    "fault",
    [
        "custom-role",
        "foreign-account",
        "wrong-cluster",
        "entry-arn",
        "group",
        "extra-group",
        "username",
        "tags",
        "missing-policy",
        "extra-policy",
        "unknown-policy",
        "namespace-scope",
        "scope-extra",
        "role-arn",
        "role-name",
        "role-path",
        "role-id",
        "trust-principal",
        "trust-action",
        "trust-extra",
        "trust-condition",
        "no-bound-cluster",
    ],
)
def test_service_identity_never_hides_unverified_authority(service_reader, fault):
    s = service_reader
    if fault == "custom-role":
        s.entry["principalArn"] = s.entry["principalArn"].replace(
            "aws-service-role/eks.amazonaws.com/", "custom/"
        )
    elif fault == "foreign-account":
        s.entry["principalArn"] = s.entry["principalArn"].replace(
            "000000000001", "000000000002"
        )
    elif fault == "wrong-cluster":
        s.entry["clusterName"] = "other"
    elif fault == "entry-arn":
        s.entry["accessEntryArn"] = s.entry["accessEntryArn"].replace(
            "/fixture/", "/other/"
        )
    elif fault == "group":
        s.entry["kubernetesGroups"] = ["tenant-admin"]
    elif fault == "extra-group":
        s.entry["kubernetesGroups"].append("system:masters")
    elif fault == "username":
        s.entry["username"] = "service-name-is-not-proof"
    elif fault == "tags":
        s.entry["tags"] = {"adopted": "tenant"}
    elif fault == "missing-policy":
        s.policies.pop()
    elif fault == "extra-policy":
        s.policies.append(
            {
                "policyArn": POLICY_PREFIX + "AmazonEKSClusterAdminPolicy",
                "accessScope": {"type": "cluster"},
            }
        )
    elif fault == "unknown-policy":
        s.policies[0]["policyArn"] = POLICY_PREFIX + "FuturePolicy"
    elif fault == "namespace-scope":
        s.policies[0]["accessScope"] = {
            "type": "namespace",
            "namespaces": ["workspace"],
        }
    elif fault == "scope-extra":
        s.policies[0]["accessScope"]["namespaces"] = ["workspace"]
    elif fault.startswith("role-"):
        key = {
            "role-arn": "Arn",
            "role-name": "RoleName",
            "role-path": "Path",
            "role-id": "RoleId",
        }[fault]
        s.role[key] = "wrong"
    elif fault == "trust-principal":
        s.role["AssumeRolePolicyDocument"]["Statement"][0]["Principal"] = {"AWS": ARN}
    elif fault == "trust-action":
        s.role["AssumeRolePolicyDocument"]["Statement"][0]["Action"] = "sts:*"
    elif fault == "trust-extra":
        s.role["AssumeRolePolicyDocument"]["Statement"].append(
            {"Effect": "Allow", "Principal": "*", "Action": "sts:AssumeRole"}
        )
    elif fault == "trust-condition":
        s.role["AssumeRolePolicyDocument"]["Statement"][0]["Condition"] = {
            "StringEquals": {"aws:PrincipalTag/fixture": "yes"}
        }
    elif fault == "no-bound-cluster":
        s.cluster = None
    with pytest.raises(BootstrapRefused):
        eks_tenant_principals(s.read, "fixture", "", cluster_arn=s.cluster)


def test_service_role_iam_failure_is_not_verified_infrastructure(service_reader):
    s = service_reader

    def denied(service, *args):
        if service == "iam":
            raise BootstrapRefused("IAM read denied")
        return s.read(service, *args)

    with pytest.raises(BootstrapRefused, match="denied"):
        eks_tenant_principals(denied, "fixture", "", cluster_arn=s.cluster)


def test_production_inventory_dispatches_only_exact_service_role(service_reader):
    from types import SimpleNamespace
    from superplane_bootstrap.authority_backend import BootstrapGrantBackend

    s = service_reader
    backend = object.__new__(BootstrapGrantBackend)
    calls = []
    backend.clients = SimpleNamespace(
        iam=SimpleNamespace(get_role=lambda **kw: calls.append(kw) or {"Role": s.role})
    )
    assert (
        backend._aws_inventory(
            "iam", "get-role", "--role-name", "AWSServiceRoleForAmazonEKS"
        )["Role"]
        == s.role
    )
    assert calls == [{"RoleName": "AWSServiceRoleForAmazonEKS"}]
    for action, args in [
        ("delete-role", ("--role-name", "AWSServiceRoleForAmazonEKS")),
        ("get-role", ("--role-name", "other")),
    ]:
        with pytest.raises(BootstrapRefused):
            backend._aws_inventory("iam", action, *args)
    assert len(calls) == 1


def test_unverified_service_entry_is_rejected_before_any_iam_read(service_reader):
    s = service_reader
    s.entry["tags"] = {"aws:managed": "true"}
    with pytest.raises(BootstrapRefused, match="unverified authority"):
        eks_tenant_principals(s.read, "fixture", "", cluster_arn=s.cluster)
    assert not any(call[0] == "iam" for call in s.calls)
