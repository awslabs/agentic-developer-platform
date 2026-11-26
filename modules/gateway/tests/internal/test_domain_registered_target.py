"""A registered receipt is read from domain state, never selected from HTTP input."""

import copy
import hashlib
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest
from fastapi import HTTPException

from src.internal import domain_registered_target as selector


def receipt():
    return dict(
        schema_version=1,
        name="fixture",
        cluster_name="cluster-a",
        aws_account_id="123456789012",
        region="us-east-1",
        cluster_arn="arn:aws:eks:us-east-1:123456789012:cluster/cluster-a",
        endpoint="https://fixture.example.invalid",
        namespace="inference",
        namespace_uid="namespace-uid",
        cluster_created_at="creation-time",
        product_id="product-a",
        project_id="project-a",
        credential_reference_id="credential-a",
        role_arn="arn:aws:iam::123456789012:role/provider",
    )


def domain_row():
    value = receipt()
    revision = hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return dict(
        workspace_name=value["name"],
        workspace_status="registered",
        namespace_name=value["namespace"],
        operation_request_json=json.dumps(value),
        cluster_name=value["cluster_name"],
        cluster_status="registered",
        cloud_provider="aws",
        eks_cluster_arn=value["cluster_arn"],
        endpoint=value["endpoint"],
        actual_state_json={
            "external_registration": dict(
                namespace_uid=value["namespace_uid"], cluster_created_at=value["cluster_created_at"], binding_digest=revision
            )
        },
        provider="aws",
        account_status="registered",
        account_identifier=value["aws_account_id"],
        cross_account_role_arn=value["role_arn"],
        adp_credential_ids_json='["credential-a"]',
        adp_org_id="tenant-a",
    )


@pytest.mark.parametrize(
    "change",
    [
        None,
        "workspace_status",
        "cluster_status",
        "account_status",
        "namespace_uid",
        "binding_digest",
        "credential",
        "role",
        "tenant",
        "endpoint",
        "account",
        "missing",
    ],
)
@pytest.mark.parametrize("region", ["us-east-1", None])
async def test_registered_target_requires_database_receipt(monkeypatch, change, region):
    row = domain_row()
    if change == "workspace_status":
        row["workspace_status"] = "Ready"
    elif change == "cluster_status":
        row["cluster_status"] = "Ready"
    elif change == "account_status":
        row["account_status"] = "Disabled"
    elif change == "namespace_uid":
        row["actual_state_json"]["external_registration"]["namespace_uid"] = "replaced"
    elif change == "binding_digest":
        row["actual_state_json"]["external_registration"]["binding_digest"] = "0" * 64
    elif change == "credential":
        row["adp_credential_ids_json"] = "[]"
    elif change == "role":
        row["cross_account_role_arn"] = "arn:aws:iam::123456789012:role/other"
    elif change == "tenant":
        row["adp_org_id"] = "other"
    elif change == "endpoint":
        row["endpoint"] = "https://other.example.invalid"
    elif change == "account":
        row["account_identifier"] = "000000000000"
    elif change == "missing":
        row = None

    class Connection:
        async def fetchrow(self, sql, workspace, org):
            assert "w.id::text=$1 AND w.org_id::text=$2" in sql
            assert (workspace, org) == ("workspace-a", "domain-a")
            return copy.deepcopy(row)

    @asynccontextmanager
    async def domain_connect(binding):
        yield Connection()

    monkeypatch.setattr(selector, "domain_connect", domain_connect)
    args = (SimpleNamespace(org_id="domain-a", adp_org_id="tenant-a"), {"workspace_id": "workspace-a"})
    if change is not None:
        with pytest.raises(HTTPException) as failure:
            await selector.registered_target(*args, account="123456789012", credential_id="credential-a", region=region)
        assert failure.value.status_code == 403
    else:
        assert await selector.registered_target(*args, account="123456789012", credential_id="credential-a", region=region) == receipt()
        for overrides in (dict(account="000000000000"), dict(credential_id="credential-b"), dict(region="us-west-2")):
            with pytest.raises(HTTPException):
                await selector.registered_target(
                    *args, **(dict(account="123456789012", credential_id="credential-a", region="us-east-1") | overrides)
                )


@pytest.mark.parametrize("change", [None, "unapproved-region", "digest", "bindings", "spot"])
@pytest.mark.parametrize("purchase_mode", [True, False], ids=["spot", "on-demand"])
async def test_compute_region_requires_immutable_approved_region_bindings(monkeypatch, change, purchase_mode):
    identity = selector.harness("identity")
    bindings = [{"region": "us-west-2"}]

    def canonical(value):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))

    parameters = {
        "registered_spot": "true" if purchase_mode else "false",
        "provider": "aws",
        "registered_execution_mode": "issue-agent",
        "registered_bootstrap": "skypilot-hybrid",
        "registered_regions": canonical(["us-west-2"]),
        "controller_regions": canonical(bindings),
        "controller_plan": canonical(
            {
                "version": 4,
                "aws_native_placement": {"version": 1, "spot": purchase_mode},
                "cluster_arn": receipt()["cluster_arn"],
                "provider_account_id": receipt()["aws_account_id"],
                "regions_sha256": hashlib.sha256(canonical(bindings).encode()).hexdigest(),
            }
        ),
    }
    if change == "bindings":
        parameters["controller_regions"] = canonical([{"region": "eu-west-1"}])
    elif change == "spot":
        parameters["registered_spot"] = "false" if purchase_mode else "true"
    request = identity.OperationRequest("provision", "approved-request", parameters)
    operation = {
        "workspace_id": "workspace-a",
        "request_payload": identity.encode_payload(request),
        "plan_digest": identity.payload_digest(request) if change != "digest" else "0" * 64,
    }

    class Connection:
        async def fetchrow(self, *args):
            return domain_row()

    @asynccontextmanager
    async def domain_connect(binding):
        yield Connection()

    monkeypatch.setattr(selector, "domain_connect", domain_connect)
    arguments = dict(account="123456789012", credential_id="credential-a", region="eu-west-1" if change == "unapproved-region" else "us-west-2")
    binding = SimpleNamespace(org_id="domain-a", adp_org_id="tenant-a")
    if change:
        with pytest.raises(HTTPException) as failure:
            await selector.registered_target(binding, operation, **arguments)
        assert failure.value.status_code == 403
    else:
        assert await selector.registered_target(binding, operation, **arguments) == receipt()


@pytest.mark.parametrize("region", [None, "us-east-1"])
@pytest.mark.parametrize(
    "endpoint, accepted",
    [
        ("https://ABCDEF0123456789.gr7.us-east-1.eks.amazonaws.com", True),
        ("https://AbCdEf0123456789.GR7.US-EAST-1.EKS.AMAZONAWS.COM/", True),
        ("https://user@ABCDEF0123456789.gr7.us-east-1.eks.amazonaws.com", False),
        ("https://user:password@ABCDEF0123456789.gr7.us-east-1.eks.amazonaws.com", False),
        ("https://ABCDEF0123456789.gr7.us-east-1.eks.amazonaws.com:443", False),
        ("https://ABCDEF0123456789.gr7.us-east-1.eks.amazonaws.com:8443", False),
        ("https://ABCDEF0123456789.gr7.us-east-1.eks.amazonaws.com/path", False),
        ("https://ABCDEF0123456789.gr7.us-east-1.eks.amazonaws.com?query=value", False),
        ("https://ABCDEF0123456789.gr7.us-east-1.eks.amazonaws.com#fragment", False),
        ("http://ABCDEF0123456789.gr7.us-east-1.eks.amazonaws.com", False),
    ],
)
async def test_dns_case_preserves_original_receipt_and_authority_restrictions(monkeypatch, region, endpoint, accepted):
    value = receipt()
    value["endpoint"] = endpoint
    row = domain_row()
    row["endpoint"] = endpoint
    row["operation_request_json"] = json.dumps(value)
    row["actual_state_json"]["external_registration"]["binding_digest"] = hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()

    class Connection:
        async def fetchrow(self, *_args):
            return copy.deepcopy(row)

    @asynccontextmanager
    async def domain_connect(_binding):
        yield Connection()

    monkeypatch.setattr(selector, "domain_connect", domain_connect)
    arguments = (SimpleNamespace(org_id="domain-a", adp_org_id="tenant-a"), {"workspace_id": "workspace-a"})
    kwargs = dict(account="123456789012", credential_id="credential-a", region=region)
    if accepted:
        actual = await selector.registered_target(*arguments, **kwargs)
        assert actual == value
        assert actual["endpoint"] == endpoint
    else:
        with pytest.raises(HTTPException) as failure:
            await selector.registered_target(*arguments, **kwargs)
        assert failure.value.status_code == 403


def shared_row(name):
    name = str(name)
    try:
        workspace_id = str(UUID(name))
    except ValueError:
        workspace_id = str(uuid5(NAMESPACE_URL, name))
    namespace = "sp-ws-" + UUID(workspace_id).hex
    row = domain_row()
    value = receipt() | {"name": name, "namespace": namespace, "namespace_uid": name + "-uid"}
    row.update(
        workspace_id=workspace_id,
        org_id="domain-a",
        operation_id=name + "-create",
        cluster_id="shared-cluster",
        shared_cluster_id="shared-cluster",
        isolation_mode="namespace",
        sharing_enabled=True,
        workspace_name=name,
        namespace_name=namespace,
        operation_request_json=json.dumps(value),
    )
    # The physical cluster has no single member's namespace/receipt identity.
    row["actual_state_json"]["external_registration"] = {"cluster_created_at": value["cluster_created_at"]}
    generation = hashlib.sha256(
        ("superplane-membership:v1:" + json.dumps(["domain-a", workspace_id, "shared-cluster", name + "-create"], separators=(",", ":"))).encode()
    ).hexdigest()
    row["membership"] = dict(
        org_id="domain-a",
        workspace_id=workspace_id,
        cluster_id="shared-cluster",
        namespace=namespace,
        namespace_uid=name + "-uid",
        generation=generation,
        operation_id=name + "-create",
        credential_reference_id="membership:" + generation,
        state="active",
    )
    row["registration"] = dict(
        org_id="domain-a",
        workspace_id=workspace_id,
        operation_id=name + "-create",
        binding_digest=hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        project_id="project-a",
    )
    return row


@pytest.mark.parametrize("change", [None, "other-membership", "other-receipt", "removed", "namespace-replaced", "generation", "sharing-disabled"])
async def test_shared_registered_target_uses_its_own_current_membership(monkeypatch, change):
    rows = {name: shared_row(name) for name in ("workspace-a", "workspace-b")}
    row = rows["workspace-a"]
    first_id, other_id = (rows[name]["workspace_id"] for name in ("workspace-a", "workspace-b"))
    by_id = {value["workspace_id"]: value for value in rows.values()}
    if change == "other-membership":
        row["membership"] = rows["workspace-b"]["membership"]
    elif change == "other-receipt":
        row["registration"] = rows["workspace-b"]["registration"]
    elif change == "removed":
        row["membership"]["state"] = "removed"
    elif change == "namespace-replaced":
        row["membership"]["namespace_uid"] = "new-incarnation"
    elif change == "generation":
        row["membership"]["generation"] = "0" * 64
    elif change == "sharing-disabled":
        row["sharing_enabled"] = False

    class Connection:
        async def fetchrow(self, sql, workspace, org):
            assert "w.id::text=$1 AND w.org_id::text=$2" in sql
            assert "m.workspace_id=w.id AND m.org_id=w.org_id" in sql
            assert "r.operation_id=w.operation_id" in sql
            assert org == "domain-a"
            return copy.deepcopy(by_id[workspace])

    @asynccontextmanager
    async def domain_connect(_binding):
        yield Connection()

    monkeypatch.setattr(selector, "domain_connect", domain_connect)
    binding = SimpleNamespace(org_id="domain-a", adp_org_id="tenant-a")
    kwargs = dict(account="123456789012", credential_id="credential-a", region=None)
    if change:
        with pytest.raises(HTTPException) as failure:
            await selector.registered_target(binding, {"workspace_id": first_id}, **kwargs)
        assert failure.value.status_code == 403
    else:
        target = await selector.registered_target(binding, {"workspace_id": first_id}, **kwargs)
        assert (target["namespace"], target["namespace_uid"]) == (row["namespace_name"], "workspace-a-uid")
    # A revoked/broken member does not invalidate another workspace on the cluster.
    other = await selector.registered_target(binding, {"workspace_id": other_id}, **kwargs)
    assert (other["namespace"], other["namespace_uid"]) == (rows["workspace-b"]["namespace_name"], "workspace-b-uid")


@pytest.mark.parametrize("change", [None, "dedicated", "not-platform", "not-management", "foreign-member"])
async def test_inherited_product_access_requires_installed_management_membership(monkeypatch, change):
    row = shared_row("workspace-a")
    row["platform_eligible"] = True
    row["actual_state_json"]["external_registration"]["management_namespace"] = True
    if change == "dedicated":
        row = domain_row()
    elif change == "not-platform":
        row["platform_eligible"] = False
    elif change == "not-management":
        row["actual_state_json"]["external_registration"].pop("management_namespace")
    elif change == "foreign-member":
        row["membership"]["workspace_id"] = "other"

    @asynccontextmanager
    async def connect(_binding):
        class Connection:
            async def fetchrow(self, *args):
                return copy.deepcopy(row)

        yield Connection()

    monkeypatch.setattr(selector, "domain_connect", connect)
    args = (SimpleNamespace(org_id="domain-a", adp_org_id="tenant-a"), {"workspace_id": row.get("workspace_id", "workspace-a")})
    kwargs = dict(account="123456789012", credential_id="credential-a", region=None, require_management=True)
    if change:
        with pytest.raises(HTTPException) as error:
            await selector.registered_target(*args, **kwargs)
        assert error.value.status_code == 403
    else:
        assert (await selector.registered_target(*args, **kwargs))["namespace"] == row["namespace_name"]


@pytest.mark.parametrize("change", [None, "receipt-role", "receipt-credential", "credential-revoked"])
async def test_shared_target_uses_member_receipt_instead_of_retained_account_role(monkeypatch, change):
    row = shared_row("workspace-a")
    original = json.loads(row["operation_request_json"])
    row["cross_account_role_arn"] = "arn:aws:iam::123456789012:role/retained-account-role"
    if change in {"receipt-role", "receipt-credential"}:
        forged = dict(original)
        if change == "receipt-role":
            forged["role_arn"] = row["cross_account_role_arn"]
        else:
            forged["credential_reference_id"] = "credential-b"
        row["operation_request_json"] = json.dumps(forged)
    elif change == "credential-revoked":
        row["adp_credential_ids_json"] = "[]"

    @asynccontextmanager
    async def connect(_binding):
        class Connection:
            async def fetchrow(self, *_args):
                return copy.deepcopy(row)

        yield Connection()

    monkeypatch.setattr(selector, "domain_connect", connect)
    args = (SimpleNamespace(org_id="domain-a", adp_org_id="tenant-a"), {"workspace_id": row["workspace_id"]})
    kwargs = dict(account="123456789012", credential_id="credential-a", region=None)
    if change:
        with pytest.raises(HTTPException) as error:
            await selector.registered_target(*args, **kwargs)
        assert error.value.status_code == 403
    else:
        target = await selector.registered_target(*args, **kwargs)
        assert target == original
        assert target["role_arn"] != row["cross_account_role_arn"]
