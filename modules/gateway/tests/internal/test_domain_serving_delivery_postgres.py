"""Real paid admission and report receiver, with external issue transports isolated."""

import hashlib
import importlib.util
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from src.internal import domain_serving_results
from src.knowledge import github_app_service
from src.shared.database import get_db
from tests.internal import test_domain_serving_results as source_fixtures
from tests.internal import test_paid_domain_operation_postgres as paid_fixtures

source_context = source_fixtures.source_context
paid = paid_fixtures.paid
pg_server = paid_fixtures.pg_server
pg_url = paid_fixtures.pg_url
store = paid_fixtures.store
kubernetes = paid_fixtures.kubernetes


@pytest.mark.parametrize("loss", ["provider_response", "gateway_response", "workspace_revoked", "cleanup_update", "pre_inference"])
@pytest.mark.parametrize("retention", ["cleanup", "retain"])
@pytest.mark.parametrize("spot", [True, False], ids=["spot", "on-demand"])
async def test_authenticated_report_retry_reuses_retained_output_and_receipt(paid, source_context, monkeypatch, loss, retention, spot):
    context = source_context
    identity = domain_serving_results.harness("identity")
    original = identity.decode_payload(context.operation["request_payload"])
    approved = replace(
        original,
        parameters={
            **original.parameters,
            "registered_retention": retention,
            "registered_spot": "true" if spot else "false",
            "provider": "aws",
            "registered_execution_mode": "issue-agent",
            "registered_bootstrap": "skypilot-hybrid",
            "controller_plan": json.dumps({"version": 4, "aws_native_placement": {"version": 1, "spot": spot}}),
        },
    )
    context.operation.update(request_payload=identity.encode_payload(approved), plan_digest=identity.payload_digest(approved))
    operation_id = "original-operation"
    digest = hashlib.sha256(b"Verified fixture answer.").hexdigest()
    async with paid.connect() as connection:
        await connection.execute(
            "UPDATE harness_operations SET request_payload=$1,plan_digest=$2,state=$3",
            context.operation["request_payload"],
            context.operation["plan_digest"],
            "running" if loss == "cleanup_update" else "succeeded",
        )
        await connection.execute("UPDATE harness_approval_consumption SET plan_digest=$1", context.operation["plan_digest"])
        await connection.execute(
            "CREATE TABLE controller_serving_results (operation_id text PRIMARY KEY,org_id uuid,workspace_id uuid,"
            "deployment_id uuid,allocation_id text,plan_digest text,product_run_id text,content text,sha256 text,"
            "model_name text,placement_json text,sizing_json text,delivery_target_json text,delivery_receipt_json text,delivery_pending_json text,"
            "delivery_attempts integer NOT NULL DEFAULT 0,delivery_error text,delivery_after timestamptz NOT NULL DEFAULT now())"
        )
        await connection.execute(
            "INSERT INTO controller_serving_results(operation_id,org_id,workspace_id,deployment_id,allocation_id,plan_digest,"
            "product_run_id,content,sha256,model_name,placement_json,sizing_json) "
            "VALUES($1,$2::text::uuid,$3::text::uuid,'30000000-0000-0000-0000-000000000003','allocation',$4,"
            "'original-run','Verified fixture answer.',$5,'fixture/model',$6,$7)",
            operation_id,
            context.binding.org_id,
            context.operation["workspace_id"],
            context.operation["plan_digest"],
            digest,
            json.dumps({"region": "us-west-2", "zone": "us-west-2a"}),
            json.dumps(
                {
                    "requested_gpu_count": 1,
                    "approved_node_count": 1,
                    "approved_instance_type": "g5.xlarge",
                    "approved_accelerator_choices": ["A10G:1"],
                    "max_cost_micros": 2000000,
                    "max_runtime_seconds": 600,
                }
            ),
        )
        await connection.execute(
            "CREATE TABLE controller_operation_reports (operation_id text PRIMARY KEY, org_id uuid, workspace_id uuid, "
            "plan_digest text,product_run_id text,delivery_target_json text,delivery_receipt_json text,delivery_pending_json text,"
            "delivery_attempts integer NOT NULL DEFAULT 0,delivery_error text,delivery_after timestamptz NOT NULL DEFAULT now())"
        )
        await connection.execute(
            "INSERT INTO controller_operation_reports(operation_id,org_id,workspace_id,plan_digest,product_run_id) "
            "SELECT operation_id,org_id,workspace_id,plan_digest,product_run_id FROM controller_serving_results"
        )
        if loss == "pre_inference":
            await connection.execute("DELETE FROM controller_serving_results")
            await connection.execute("DELETE FROM controller_operation_reports")
            await connection.execute("UPDATE harness_operations SET state='failed',cleanup_required=true")
        original_calls = await connection.fetchval("SELECT count(*) FROM harness_provider_call_intent")
    monkeypatch.setattr(domain_serving_results, "domain_connect", paid.connect)
    from src.internal import domain_operation_routes

    monkeypatch.setattr(domain_operation_routes, "bootstrap_store", lambda: context.store)

    async def database():
        yield context.db

    paid.client._transport.app.dependency_overrides[get_db] = database
    request = {
        "domain": "superplane",
        "org_id": context.binding.org_id,
        "workspace_id": context.operation["workspace_id"],
        "operation_id": operation_id,
        "sha256": context.operation["plan_digest"],
    }
    denied = await paid.post("/serving-result", request, role="worker")
    assert denied.status_code == 403
    for changes in ({"sha256": "0" * 64}, {"workspace_id": "foreign-workspace"}):
        denied = await paid.post("/serving-result", {**request, **changes}, role="producer")
        assert denied.status_code == 403
    async with paid.connect() as connection:
        await connection.execute("UPDATE workspace_grants SET revoked_at=now() WHERE principal='human'")
        await connection.execute(
            "INSERT INTO organization_grants VALUES($1::text::uuid,'human','human','organization:administer',NULL)", context.binding.org_id
        )
    denied = await paid.post("/serving-result", request, role="producer")
    assert denied.status_code == 403
    async with paid.connect() as connection:
        await connection.execute("DELETE FROM workspace_grants WHERE principal='human'")
    denied = await paid.post("/serving-result", request, role="producer")
    assert denied.status_code == 403
    async with paid.connect() as connection:
        assert await connection.fetchval("SELECT delivery_receipt_json FROM controller_serving_results") is None
        await connection.execute(
            "INSERT INTO workspace_grants VALUES($1::text::uuid,$2::text::uuid,'human','human','workspace:read',NULL)",
            context.operation["workspace_id"],
            context.binding.org_id,
        )
    monkeypatch.setattr(github_app_service, "resolve_tenant_app_credentials", AsyncMock(return_value=(11, "fixture-private-key")))
    mint = AsyncMock(return_value=("fixture-token", None))
    monkeypatch.setattr(github_app_service, "mint_installation_token_with_expiry", mint)
    comments, calls = [], []
    lose_provider = loss in {"provider_response", "cleanup_update"}
    lose_update = loss == "cleanup_update"
    revoke_workspace = loss == "workspace_revoked"

    async def issue_transport(request):
        nonlocal lose_provider, revoke_workspace, lose_update
        calls.append((request.method, request.url.path))
        assert request.url.host == "api.github.com"
        if request.url.path == "/repos/example/models":
            return httpx.Response(200, json={"id": 7, "full_name": "example/models"})
        if request.url.path == "/repos/example/models/issues/27":
            return httpx.Response(200, json={"number": 27})
        if request.url.path == "/repos/example/models/issues/comments/91":
            assert request.method == "PATCH"
            comments[0]["body"] = json.loads(request.content)["body"]
            if lose_update:
                lose_update = False
                raise httpx.ReadError("isolated update response lost", request=request)
            return httpx.Response(200, json=comments[0])
        assert request.url.path == "/repos/example/models/issues/27/comments"
        if request.method == "GET":
            if revoke_workspace:
                revoke_workspace = False
                async with paid.connect() as connection:
                    await connection.execute("UPDATE workspace_grants SET revoked_at=now() WHERE principal='human'")
            return httpx.Response(200, json=list(comments))
        assert request.method == "POST"
        comments.append({"id": 91, "body": json.loads(request.content)["body"], "user": {"type": "Bot"}, "performed_via_github_app": {"id": 11}})
        if lose_provider:
            lose_provider = False
            raise httpx.ReadError("isolated publication response lost", request=request)
        return httpx.Response(201, json=comments[-1])

    client_type = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(transport=httpx.MockTransport(issue_transport), **kwargs))
    adapter_path = Path(__file__).resolve().parents[3] / "domain-apps/superplane/src/superplane-api/app/adapters/serving_result_delivery.py"
    spec = importlib.util.spec_from_file_location("isolated_serving_delivery", adapter_path)
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    lose_gateway = loss in {"gateway_response", "pre_inference"}

    class Transport:
        async def post(self, path, payload):
            nonlocal lose_gateway
            response = await paid.post(path, payload, role="producer")
            response.raise_for_status()
            if lose_gateway:
                lose_gateway = False
                raise httpx.ReadError("isolated gateway acknowledgement lost")
            return response.json()

    assert await adapter.ServingResultDelivery(paid.connect, Transport(), operation_connect=paid.connect).drain_once() == ()
    async with paid.connect() as connection:
        row = await connection.fetchrow("SELECT * FROM controller_operation_reports")
        assert row["product_run_id"] == "original-run"
        assert json.loads(row["delivery_target_json"])["issue"] == 27
        assert bool(row["delivery_receipt_json"]) is (loss in {"gateway_response", "pre_inference"})
        if loss == "workspace_revoked":
            assert comments == [] and row["delivery_error"] == "publication_deferred"
            await connection.execute("UPDATE workspace_grants SET revoked_at=NULL WHERE principal='human'")
        await connection.execute("UPDATE controller_operation_reports SET delivery_after=now()-interval '1 second'")
    await adapter.ServingResultDelivery(paid.connect, Transport(), operation_connect=paid.connect).drain_once()
    assert await adapter.ServingResultDelivery(paid.connect, Transport(), operation_connect=paid.connect).drain_once() == ()
    assert len(comments) == 1
    assert sum(method == "POST" for method, _ in calls) == 1
    if loss == "pre_inference":
        assert "No verified inference result" in comments[0]["body"]
        assert "state: `failed`" in comments[0]["body"]
        assert "Required; owned-resource removal is not yet verified" in comments[0]["body"]
        async with paid.connect() as connection:
            await connection.execute("UPDATE harness_operations SET cleanup_required=false")
            await connection.execute("UPDATE controller_operation_reports SET delivery_after=now()-interval '1 second'")
        assert await adapter.ServingResultDelivery(paid.connect, Transport(), operation_connect=paid.connect).drain_once() == (operation_id,)
    else:
        assert "g5.xlarge" in comments[0]["body"] and "2000000" in comments[0]["body"]
        assert "us-west-2 / us-west-2a" in comments[0]["body"] and "600 seconds" in comments[0]["body"]
    if loss == "cleanup_update":
        assert "operation `running`" in comments[0]["body"]
        async with paid.connect() as connection:
            await connection.execute("UPDATE harness_operations SET state='failed',cleanup_required=true")
            await connection.execute("UPDATE controller_operation_reports SET delivery_after=now()-interval '1 second'")
        assert await adapter.ServingResultDelivery(paid.connect, Transport(), operation_connect=paid.connect).drain_once() == ()
        assert "Required; owned-resource removal is not yet verified" in comments[0]["body"]
        async with paid.connect() as connection:
            assert await connection.fetchval("SELECT delivery_error FROM controller_operation_reports") == "publication_deferred"
            await connection.execute("UPDATE harness_operations SET state='succeeded',cleanup_required=false")
            await connection.execute("UPDATE controller_operation_reports SET delivery_after=now()-interval '1 second'")
        assert await adapter.ServingResultDelivery(paid.connect, Transport(), operation_connect=paid.connect).drain_once() == (operation_id,)
        assert sum(method == "PATCH" for method, _ in calls) == 1
        async with paid.connect() as connection:
            await connection.execute("UPDATE harness_operations SET state='succeeded',cleanup_required=false")
            await connection.execute("UPDATE controller_operation_reports SET delivery_after=now()-interval '1 second'")
        assert await adapter.ServingResultDelivery(paid.connect, Transport(), operation_connect=paid.connect).drain_once() == (operation_id,)
        assert await adapter.ServingResultDelivery(paid.connect, Transport(), operation_connect=paid.connect).drain_once() == ()
        assert len(comments) == 1 and sum(method == "POST" for method, _ in calls) == 1
        assert sum(method == "PATCH" for method, _ in calls) == 2
        assert "operation `succeeded`" in comments[0]["body"]
    if loss != "pre_inference":
        assert (
            "completed owned-resource cleanup" if retention == "cleanup" else "Serving resources retained under the approved retention policy"
        ) in comments[0]["body"]
    assert mint.await_args.kwargs == {"repositories": ["models"], "permissions": {"issues": "write", "metadata": "read"}}
    async with paid.connect() as connection:
        row = await connection.fetchrow("SELECT * FROM controller_operation_reports")
        receipt = json.loads(row["delivery_receipt_json"])
        assert receipt["comment_id"] == 91 and receipt["operation_id"] == operation_id and receipt["sha256"] == context.operation["plan_digest"]
        assert receipt["final"] is True and receipt["report_sha256"] == hashlib.sha256(comments[0]["body"].encode()).hexdigest()
        row = await connection.fetchrow("SELECT * FROM controller_serving_results")
        if loss == "pre_inference":
            assert row is None
        else:
            assert row["content"] == "Verified fixture answer." and row["sha256"] == digest
        assert await connection.fetchval("SELECT count(*) FROM harness_operations") == 1
        assert await connection.fetchval("SELECT count(*) FROM harness_provider_call_intent") == original_calls
