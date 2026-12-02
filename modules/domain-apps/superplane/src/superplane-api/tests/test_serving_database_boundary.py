"""Serving queries work with disjoint operation and domain PostgreSQL schemas."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import httpx
import pytest
from harness_jobs.identity import (
    OperationRefused,
    OperationRequest,
    encode_payload,
    payload_digest,
)
from superplane_executor.deployment_plan import document_digest
from superplane_executor.serving_inference import probe
from superplane_executor.node_command_plan import canonical, digest

from app.services import serving_results
from tests.test_installation_postgres import (
    installation_postgres_url as installation_postgres_url,
)


@pytest.mark.parametrize("swapped", [False, True])
@pytest.mark.parametrize(
    "target", ["us-east-1/registered", "us-west-2/registered", "us-east-1/other"]
)
async def test_retained_hybrid_pair_uses_original_journal_without_live_nodes(
    installation_postgres_url, swapped, target
):
    url = installation_postgres_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    connection = await asyncpg.connect(url)
    source = {
        "operation_id": "original",
        "allocation_id": "allocation",
        "plan_digest": "approved",
    }
    try:
        await connection.execute(
            "CREATE TEMP TABLE controller_node_commands (operation_id text,org_id text,workspace_id text,"
            "allocation_id text,plan_digest text,instance_id text,region text,purpose text,state text,"
            "account_id text,contract text,contract_sha256 text,result text)"
        )
        for suffix in ("1", "2"):
            contract = {
                "operation_id": "original",
                "org_id": "org",
                "workspace_id": "workspace",
                "allocation_id": "allocation",
                "instance_id": "i-" + suffix * 17,
                "region": "us-west-2",
                "purpose": "hybrid-bootstrap",
                "account_id": "123456789012",
                "cluster_arn": "arn:aws:eks:us-east-1:123456789012:cluster/registered",
                "availability_zone": "us-west-2a",
                "activation_id": "activation-" + suffix,
            }
            receipt = {
                "contract_sha256": digest(contract),
                "activation_id": contract["activation_id"],
                "node_uid": "node-" + suffix,
                "managed_instance_id": "mi-" + suffix * 17,
            }
            await connection.execute(
                "INSERT INTO controller_node_commands VALUES('original','org','workspace','allocation','approved',"
                "$1,'us-west-2','hybrid-bootstrap','succeeded','123456789012',$2,$3,$4)",
                contract["instance_id"],
                canonical(contract),
                digest(contract),
                canonical(receipt),
            )
        placement = {
            "instance_id": "i-" + ("2" if swapped else "1") * 17,
            "region": "us-west-2",
            "zone": "us-west-2a",
            "account_id": "123456789012",
            "cluster_arn": contract["cluster_arn"],
            "node_uid": "node-1",
            "node_name": "mi-" + "1" * 17,
            "provider_id": "eks-hybrid:///" + target + "/mi-" + "1" * 17,
        }
        assert await serving_results.hybrid_placement(
            connection, source, "org", "workspace", placement
        ) is (not swapped and target == "us-east-1/registered")
        assert (
            await connection.fetchval("SELECT count(*) FROM controller_node_commands")
            == 2
        )
    finally:
        await connection.close()


async def test_serving_intent_and_results_use_domain_not_operation_schema(
    installation_postgres_url, monkeypatch
):
    url = installation_postgres_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    domain_schema = "serving_domain_" + uuid4().hex
    operation_schema = "serving_operations_" + uuid4().hex
    admin = await asyncpg.connect(url)
    await admin.execute(
        f'CREATE SCHEMA "{domain_schema}"; CREATE SCHEMA "{operation_schema}"'
    )
    domain = await asyncpg.create_pool(
        url, min_size=1, max_size=2, server_settings={"search_path": domain_schema}
    )
    operations = await asyncpg.create_pool(
        url, min_size=1, max_size=2, server_settings={"search_path": operation_schema}
    )
    org_id, workspace_id, deployment_id = (str(uuid4()) for _ in range(3))
    document = {"model_name": "fixture/model"}
    approved = OperationRequest(
        "provision",
        "operation-1",
        {
            "controller_deployment_id": deployment_id,
            "controller_request_sha256": document_digest(document),
            "allocation_id": "allocation-1",
        },
    )
    try:
        async with domain.acquire() as connection:
            await connection.execute(
                "CREATE TABLE deployments (id uuid,org_id uuid,workspace_id uuid,operation_id text,"
                "workload_kind text,operation_request_json text);"
                "CREATE TABLE controller_deployment_operations (deployment_id text,org_id text,"
                "workspace_id text,operation_id text,allocation_id text,plan_digest text,action text);"
                "CREATE TABLE controller_serving_results (deployment_id uuid,org_id uuid,workspace_id uuid,operation_id text)"
            )
            await connection.execute(
                "INSERT INTO deployments VALUES ($1::text::uuid,$2::text::uuid,$3::text::uuid,$4,'serving',$5)",
                deployment_id,
                org_id,
                workspace_id,
                approved.idempotency_key,
                json.dumps(document),
            )
            await connection.execute(
                "INSERT INTO controller_deployment_operations VALUES ($1,$2,$3,$4,'allocation-1',$5,'provision')",
                deployment_id,
                org_id,
                workspace_id,
                approved.idempotency_key,
                payload_digest(approved),
            )
        async with operations.acquire() as connection:
            await connection.execute(
                "CREATE TABLE harness_operations (operation_id text,org_id text,workspace_id text,plan_digest text,request_payload text)"
            )
            await connection.execute(
                "INSERT INTO harness_operations VALUES ($1,$2,$3,$4,$5)",
                approved.idempotency_key,
                org_id,
                workspace_id,
                payload_digest(approved),
                encode_payload(approved),
            )

        async def authorize():
            return None

        async def secret(*args):
            return httpx.Response(404)

        provider = SimpleNamespace(
            domain_pool=domain,
            execution_pool=operations,
            workspace=SimpleNamespace(request=secret, path=lambda *args: "/secret"),
        )
        operation = SimpleNamespace(
            request=approved,
            grant=SimpleNamespace(
                lease=SimpleNamespace(org_id=org_id, workspace_id=workspace_id)
            ),
        )
        plan = SimpleNamespace(data={"workload": {"auth_secret": "serving-auth"}})
        with pytest.raises(
            OperationRefused, match="serving authentication unavailable"
        ):
            await probe(provider, operation, {}, plan, set(), authorize)

        async def intent_for(*args):
            return SimpleNamespace(name="service", namespace="tenant")

        async def resolve(**kwargs):
            return "authorized-member"

        @asynccontextmanager
        async def domain_connect():
            async with domain.acquire() as connection:
                yield connection

        @asynccontextmanager
        async def operation_connect():
            async with operations.acquire() as connection:
                yield connection

        monkeypatch.setattr(serving_results, "intent_for", intent_for)
        monkeypatch.setattr(
            serving_results,
            "stored_preview",
            lambda intent: SimpleNamespace(request=approved),
        )
        monkeypatch.setattr(
            serving_results,
            "GrantBackedAuthority",
            lambda factory: SimpleNamespace(resolve=resolve),
        )
        monkeypatch.setattr(
            serving_results,
            "composition",
            lambda request: SimpleNamespace(
                domain_connect=domain_connect,
                operation_connect=operation_connect,
            ),
        )
        result = await serving_results.read(
            None, None, org_id, workspace_id, deployment_id
        )
        assert result["status"] == "not_captured"
        assert result["operation_id"] == approved.idempotency_key
        async with operations.acquire() as connection:
            await connection.execute(
                "UPDATE harness_operations SET plan_digest='changed'"
            )
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as refused:
            await serving_results.read(None, None, org_id, workspace_id, deployment_id)
        assert refused.value.status_code == 503
    finally:
        await domain.close()
        await operations.close()
        await admin.execute(
            f'DROP SCHEMA "{domain_schema}" CASCADE; DROP SCHEMA "{operation_schema}" CASCADE'
        )
        await admin.close()
