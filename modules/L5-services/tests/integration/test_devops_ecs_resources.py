"""ECS proof, immutable legacy selections and managed-reader recovery boundaries."""

import hashlib
import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError

from l5_services.adapters.devops.aws_access import AWSAccessAdapter, AccessDenied
from l5_services.adapters.devops.resource_role import ensure_resource_role
from l5_services.devops.resource_scope import ResourceSelection, managed_role_spec

SPACE = "arn:aws:aidevops:us-east-1:123456789012:agentspace/space-one"


@pytest.fixture
def selection():
    value = ResourceSelection(
        "123456789012", "us-east-1", "arn:aws:iam::123456789012:role/reader",
        "arn:aws:iam::123456789012:role/connection",
        {"tenant_id": "tenant-one", "project_id": "project-one", "source_connection_id": "connection-one",
         "record_type": "credential", "record_id": "connection-one", "record_revision": "v1"},
        "ecs", "application", resource_arn="arn:aws:ecs:us-east-1:123456789012:service/application/api",
        telemetry_arn="arn:aws:logs:us-east-1:123456789012:log-group:/ecs/application:*", manage_role=True)
    return replace(value, role_arn=managed_role_spec(value, SPACE)["role_arn"])


def missing(operation):
    return ClientError({"Error": {"Code": "NoSuchEntity"}}, operation)


class IAM:
    def __init__(self):
        self.role, self.policy = None, None
        self.creates, self.puts = 0, 0
        self.lose_create = False
        self.lose_put = False

    def get_role(self, **args):
        if self.role is None:
            raise missing("GetRole")
        return {"Role": deepcopy(self.role)}

    def create_role(self, **args):
        self.creates += 1
        self.role = {"Arn": "arn:aws:iam::123456789012:role/" + args["RoleName"],
                     "AssumeRolePolicyDocument": json.loads(args["AssumeRolePolicyDocument"]), "Tags": args["Tags"]}
        if self.lose_create:
            raise ClientError({"Error": {"Code": "ServiceFailure"}}, "CreateRole")

    def list_attached_role_policies(self, **args):
        return {"AttachedPolicies": []}

    def list_role_policies(self, **args):
        return {"PolicyNames": ["selected-workload-reads"] if self.policy else []}

    def put_role_policy(self, **args):
        self.puts += 1
        self.policy = json.loads(args["PolicyDocument"])
        if self.lose_put:
            raise ClientError({"Error": {"Code": "ServiceFailure"}}, "PutRolePolicy")

    def get_role_policy(self, **args):
        if self.policy is None:
            raise missing("GetRolePolicy")
        return {"PolicyDocument": deepcopy(self.policy)}

    def simulate_principal_policy(self, **args):
        return {"EvaluationResults": [{"EvalDecision": "allowed"}]}


def test_legacy_fingerprint_is_unchanged(selection):
    value = replace(selection, manage_role=False, workload_kind="lambda", cluster_name=None,
                    resource_arn="arn:aws:lambda:us-east-1:123456789012:function:api")
    legacy = value.document()
    assert set(legacy) == {"account_id", "region", "role_arn", "setup_role_arn", "connection_ref", "workload_kind",
                           "cluster_name", "namespace", "resource_arn", "telemetry_arn"}
    assert value.fingerprint() == hashlib.sha256(json.dumps(legacy, sort_keys=True).encode()).hexdigest()


@pytest.mark.parametrize("field,value", [
    ("cluster_name", "different"), ("namespace", "tenant"), ("manage_role", "yes"),
    ("resource_arn", "arn:aws:ecs:us-east-1:123456789012:service/application/*"),
    ("telemetry_arn", "arn:aws:logs:us-west-2:123456789012:log-group:/ecs/application:*"),
])
def test_ecs_selection_rejects_widened_scope(selection, field, value):
    with pytest.raises(ValueError):
        replace(selection, **{field: value}).fingerprint()


@pytest.mark.parametrize("lost", [None, "lose_create", "lose_put"])
def test_managed_role_reconciles_without_duplicate_writes(selection, lost):
    iam = IAM()
    if lost:
        setattr(iam, lost, True)
    first = ensure_resource_role(iam, selection, SPACE)
    assert ensure_resource_role(iam, selection, SPACE) == first
    assert iam.creates == iam.puts == 1


def test_permission_changes_invalidate_the_reviewed_role(selection, monkeypatch):
    original = managed_role_spec(selection, SPACE)
    actions = selection.allowed_actions()
    actions["ecs:UpdateService"] = {selection.resource_arn}
    monkeypatch.setattr(ResourceSelection, "allowed_actions", lambda self: actions)
    assert managed_role_spec(selection, SPACE)["role_arn"] != original["role_arn"]
    with pytest.raises(AccessDenied, match="managed_resource_role_outside_binding"):
        ensure_resource_role(IAM(), selection, SPACE)


def test_failed_policy_install_retains_the_actual_denial(selection):
    iam = IAM()
    iam.put_role_policy = Mock(side_effect=ClientError({"Error": {"Code": "AccessDenied"}}, "PutRolePolicy"))
    with pytest.raises(AccessDenied, match="managed_resource_role_AccessDenied"):
        ensure_resource_role(iam, selection, SPACE)
    assert iam.creates == 1
    iam.put_role_policy.assert_called_once()


@pytest.mark.parametrize("tamper", ["trust", "policy", "tags", "boundary"])
def test_managed_role_never_overwrites_conflicts(selection, tamper):
    iam = IAM()
    ensure_resource_role(iam, selection, SPACE)
    if tamper == "trust":
        iam.role["AssumeRolePolicyDocument"]["Statement"][0]["Principal"] = {"AWS": "*"}
    elif tamper == "policy":
        iam.policy["Statement"][0]["Resource"] = "*"
    elif tamper == "tags":
        iam.role["Tags"] = []
    else:
        iam.role["PermissionsBoundary"] = {"PermissionsBoundaryArn": "other"}
    with pytest.raises(AccessDenied, match="managed_resource_role_conflict"):
        ensure_resource_role(iam, selection, SPACE)
    assert iam.creates == iam.puts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign", [False, True])
async def test_ecs_actual_readbacks_precede_association(selection, foreign):
    iam = IAM()
    ensure_resource_role(iam, selection, SPACE)
    ecs, logs, native, session = Mock(), Mock(), Mock(), Mock()
    ecs.describe_clusters.return_value = {"clusters": [{"clusterArn": selection.cluster_arn}], "failures": []}
    ecs.describe_services.return_value = {"services": [{"serviceArn": "foreign" if foreign else selection.resource_arn,
                                                       "clusterArn": selection.cluster_arn, "status": "ACTIVE"}], "failures": []}
    logs.filter_log_events.return_value = {"events": []}
    session.client.side_effect = lambda name: {"iam": iam, "ecs": ecs, "logs": logs}[name]
    native.list_associations.return_value = {"associations": []}
    association = {"associationId": "association-one", "agentSpaceId": "space-one", "serviceId": "aws", "status": "valid",
                   "configuration": {"aws": {"accountId": selection.account_id, "accountType": "monitor", "assumableRoleArn": selection.role_arn}}}
    native.associate_service.return_value = native.get_association.return_value = {"association": association}
    action = AWSAccessAdapter(None).verify_session(selection, session=session, expiry=datetime.now(UTC) + timedelta(minutes=5),
        host_account=selection.account_id, space_arn=SPACE, host_client=native, space_id="space-one", inline_only=True)
    if foreign:
        with pytest.raises(AccessDenied, match="resource_readback_outside_selection"):
            await action
        native.associate_service.assert_not_called()
    else:
        result = await action
        assert result["observations"] == {"services": 1, "clusters": 1, "log_events_sampled": 0}
        ecs.describe_services.assert_called_once_with(cluster=selection.cluster_arn, services=[selection.resource_arn])
        native.associate_service.assert_called_once()
