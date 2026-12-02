"""Retained serving output stays workspace scoped and tied to original placement."""

import hashlib
import importlib.util
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from app.services import serving_results
from fastapi import HTTPException, Response
from harness_jobs.identity import OperationRequest, encode_payload, payload_digest

from tests.test_auth import _mint, _seed_workspace

from tests.test_auth import enforcing as enforcing, rsa_keys as rsa_keys


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "empty",
        "revoked",
        "wrong_uid",
        "wrong_model",
        "wrong_digest",
        "foreign_allocation",
        "changed_source",
        "hybrid",
        "hybrid_wrong_node",
        "hybrid_foreign_instance",
        "hybrid_swapped_instance",
    ],
)
async def test_serving_result_read_requires_current_workspace_and_original_evidence(
    change, monkeypatch
):
    approved = OperationRequest(
        "provision",
        "operation-1",
        {
            "allocation_id": "allocation-1",
            "max_cost_micros": "2000",
            "max_runtime_seconds": "300",
        },
    )
    original = SimpleNamespace(
        request=approved,
        deployment_request={"model_name": "fixture/model"},
        deployment_target={
            "cluster_id": "12345678-1234-1234-1234-123456789abc",
            "controller_plan": {
                "cluster_arn": "arn:aws:eks:us-west-2:123456789012:cluster/registered",
                "provider_account_id": "123456789012",
                "region": "us-east-1",
                "node_count": 1,
                "workload": {"gpu_count": 1},
            },
        },
    )
    intent = SimpleNamespace(name="service", namespace="tenant")
    placement = {
        "cluster_arn": "arn:aws:eks:us-west-2:123456789012:cluster/registered",
        "account_id": "123456789012",
        "region": "us-east-1",
        "zone": "us-east-1a",
        "instance_id": "i-11111111111111111",
        "provider_id": "aws:///us-east-1a/i-11111111111111111",
        "pod_uid": "pod-uid",
        "node_name": "node",
        "node_uid": "node-uid",
    }
    if change.startswith("hybrid"):
        placement["node_name"] = "mi-" + "b" * 17
        placement["provider_id"] = (
            "eks-hybrid:///us-west-2/registered/" + placement["node_name"]
        )
        if change == "hybrid_swapped_instance":
            placement["instance_id"] = "i-" + "2" * 17
    sizing = {
        "requested_gpu_count": 1,
        "approved_node_count": 1,
        "approved_instance_type": None,
        "approved_accelerator_choices": [],
        "max_cost_micros": 2000,
        "max_runtime_seconds": 300,
    }
    row = {
        "allocation_id": "allocation-1",
        "plan_digest": payload_digest(approved),
        "model_name": "fixture/model",
        "pod_uid": "pod-uid",
        "deployment_uid": "deployment-uid",
        "placement_json": json.dumps(placement),
        "sizing_json": json.dumps(sizing),
        "content": "A bounded answer.",
        "sha256": hashlib.sha256(b"A bounded answer.").hexdigest(),
        "redacted": False,
        "captured_at": "at-fixed-time",
    }
    if change == "wrong_uid":
        row["pod_uid"] = "replacement"
    elif change == "wrong_model":
        row["model_name"] = "other/model"
    elif change == "wrong_digest":
        row["sha256"] = "0" * 64
    checks = 0

    class Authority:
        async def resolve(self, **kwargs):
            nonlocal checks
            checks += 1
            assert kwargs == {
                "org_id": "org-a",
                "workspace_id": "workspace-a",
                "permission": "workspace:read",
            }
            return None if change == "revoked" and checks > 1 else "member"

    monkeypatch.setattr(
        serving_results, "GrantBackedAuthority", lambda factory: Authority()
    )

    async def intent_for(*args, **kwargs):
        assert kwargs == {}
        return intent

    monkeypatch.setattr(serving_results, "intent_for", intent_for)
    monkeypatch.setattr(serving_results, "stored_preview", lambda deployment: original)

    class DomainConnection:
        @asynccontextmanager
        async def transaction(self, **kwargs):
            assert kwargs == {"isolation": "repeatable_read", "readonly": True}
            yield

        async def fetchrow(self, sql, *args):
            if "controller_deployment_operations" in sql:
                return {
                    "operation_id": "operation-1",
                    "allocation_id": "allocation-1",
                    "plan_digest": "changed"
                    if change == "changed_source"
                    else payload_digest(approved),
                    "request_payload": encode_payload(approved),
                }
            if "controller_node_commands" in sql:
                from superplane_executor.node_command_plan import canonical, digest

                assert args == (
                    "operation-1",
                    "org-a",
                    "workspace-a",
                    "allocation-1",
                    payload_digest(approved),
                    placement["instance_id"],
                    placement["region"],
                )
                contract = {
                    "operation_id": "operation-1",
                    "org_id": "org-a",
                    "workspace_id": "workspace-a",
                    "allocation_id": "allocation-1",
                    "purpose": "hybrid-bootstrap",
                    "instance_id": placement["instance_id"],
                    "region": placement["region"],
                    "account_id": placement["account_id"],
                    "cluster_arn": placement["cluster_arn"],
                    "availability_zone": placement["zone"],
                    "activation_id": "original-activation",
                }
                return {
                    **contract,
                    "contract": canonical(contract),
                    "contract_sha256": digest(contract),
                    "result": canonical(
                        {
                            "contract_sha256": digest(contract),
                            "activation_id": "original-activation",
                            "node_uid": "second-node-uid"
                            if change == "hybrid_swapped_instance"
                            else "node-uid",
                            "managed_instance_id": "mi-" + "c" * 17
                            if change == "hybrid_swapped_instance"
                            else placement["node_name"],
                        }
                    ),
                }
            assert "controller_serving_results" in sql
            assert args == ("operation-1", "org-a", "workspace-a", "deployment-1")
            return None if change == "empty" else row

    class OperationConnection:
        async def fetchval(self, sql, *args):
            if "harness_operations" in sql:
                return encode_payload(approved)
            if "kind='kubernetes_node'" in sql:
                from superplane_executor.node_inventory import decode

                assert args[:4] == (
                    "operation-1",
                    "org-a",
                    "workspace-a",
                    "allocation-1",
                )
                assert decode(args[4]) == {
                    "cluster_id": original.deployment_target["cluster_id"],
                    "name": placement["node_name"],
                    "uid": "node-uid",
                    "provider_id": placement["provider_id"],
                    "region": "us-east-1",
                    "zone": "us-east-1a",
                }
                assert (
                    args[5]
                    == "arn:aws:ec2:us-east-1:123456789012:instance/"
                    + placement["instance_id"]
                )
                return (
                    1
                    if change in {"hybrid_wrong_node", "hybrid_foreign_instance"}
                    else 2
                )
            assert args[-1] == "kubernetes:Deployment:tenant:service:deployment-uid"
            return 0 if change == "foreign_allocation" else 1

    @asynccontextmanager
    async def operation_connect():
        yield OperationConnection()

    @asynccontextmanager
    async def domain_connect():
        yield DomainConnection()

    monkeypatch.setattr(
        serving_results,
        "composition",
        lambda request: SimpleNamespace(
            operation_connect=operation_connect, domain_connect=domain_connect
        ),
    )

    async def read():
        return await serving_results.read(
            None, None, "org-a", "workspace-a", "deployment-1"
        )

    if change in {"none", "empty", "hybrid"}:
        result = await read()
        assert result["status"] == ("not_captured" if change == "empty" else "retained")
        if change != "empty":
            assert result["result"]["content"] == "A bounded answer."
            assert result["result"]["sizing"] == sizing
            assert result["result"]["placement"] == placement
    else:
        with pytest.raises(HTTPException) as denied:
            await read()
        assert denied.value.status_code == (403 if change == "revoked" else 503)


async def test_deployment_result_route_is_uncacheable_and_workspace_scoped(monkeypatch):
    from app.routers.proxy import get_serving_result, router

    assert any(
        route.path == "/workspaces/{workspace_id}/deployments/{dep_id}/result"
        and "GET" in route.methods
        for route in router.routes
    )

    async def read(request, db, org_id, workspace_id, deployment_id):
        assert (org_id, workspace_id, deployment_id) == (
            "org-a",
            "workspace-a",
            "deployment-1",
        )
        return {"status": "not_captured"}

    monkeypatch.setattr(serving_results, "read", read)
    response = Response()
    value = await get_serving_result(
        "workspace-a", "deployment-1", None, response, "org-a", None
    )
    assert value == {"status": "not_captured"}
    assert response.headers["Cache-Control"] == "no-store"


async def test_mounted_serving_result_requires_workspace_read(
    client, enforcing, monkeypatch
):
    org_id, workspace_id = await _seed_workspace("workspace:read")
    other_org, other_workspace = await _seed_workspace(
        "workspace:read", principal="other-user"
    )
    deployment_id = uuid4()
    reads = []

    async def read(request, db, org, workspace, deployment):
        reads.append((org, workspace, deployment))
        return {"status": "not_captured"}

    monkeypatch.setattr(serving_results, "read", read)
    token = _mint(enforcing, **{"custom:org_id": str(org_id)})
    headers = {"Authorization": f"Bearer {token}"}
    path = f"/workspaces/{workspace_id}/deployments/{deployment_id}/result"
    response = await client.get(path, headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "no-store"
    assert reads == [(org_id, workspace_id, deployment_id)]
    reads.clear()
    for denied_path, denied_headers, status in (
        (path, {}, 401),
        (
            f"/workspaces/{other_workspace}/deployments/{deployment_id}/result",
            headers,
            403,
        ),
        (
            path,
            {
                "Authorization": "Bearer "
                + _mint(enforcing, **{"custom:org_id": str(other_org)})
            },
            403,
        ),
    ):
        response = await client.get(denied_path, headers=denied_headers)
        assert response.status_code == status, response.text
    assert reads == []


def test_serving_result_migration_is_bounded_and_refuses_loss(monkeypatch):
    path = (
        Path(__file__).resolve().parents[1]
        / "alembic/versions/061_retained_serving_inference.py"
    )
    spec = importlib.util.spec_from_file_location("serving_result_revision", path)
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    assert revision.down_revision == "060_existing_cluster_registration"
    created = []
    removed = []

    def create_table(name, *columns):
        created.append((name, columns))

    def execute(sql):
        assert "IF EXISTS(SELECT 1 FROM controller_serving_results)" in sql
        removed.append("checked")

    monkeypatch.setattr(
        revision,
        "op",
        SimpleNamespace(
            create_table=create_table,
            execute=execute,
            drop_table=lambda name: removed.append(name),
        ),
    )
    revision.upgrade()
    assert created[0][0] == "controller_serving_results"
    constraints = [
        item for item in created[0][1] if isinstance(item, sa.CheckConstraint)
    ]
    assert len(constraints) == 3
    assert {
        column.name for column in created[0][1] if isinstance(column, sa.Column)
    } >= {
        "operation_id",
        "org_id",
        "workspace_id",
        "deployment_id",
        "allocation_id",
        "plan_digest",
        "deployment_uid",
        "pod_uid",
        "placement_json",
        "sizing_json",
        "model_name",
        "content",
        "sha256",
        "redacted",
        "captured_at",
    }
    revision.downgrade()
    assert removed == ["checked", "controller_serving_results"]
