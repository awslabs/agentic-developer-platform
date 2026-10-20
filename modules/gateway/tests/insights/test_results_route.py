"""Gateway deployment path authenticates before reading an Insights snapshot."""

import io
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.insights_results import routes
from src.products.models import Project
from tests.products import test_i07_api

member = test_i07_api.member


TIME = "2026-10-19T12:00:00Z"
PROJECT = "example-project"


def reference(tenant, kind, identifier):
    return {
        "tenant_id": tenant,
        "project_id": PROJECT,
        "source_connection_id": "example-source",
        "record_type": kind,
        "record_id": identifier,
        "record_revision": "example-revision-1",
    }


def snapshot(tenant):
    work = reference(tenant, "work", "example-work")
    cost = reference(tenant, "cost", "example-cost")
    product = reference(tenant, "product", "example-product")
    portfolio = reference(tenant, "portfolio", "example-portfolio")
    links = []
    for fact in (work, cost):
        links.append(
            {
                "relationship_type": "work_product",
                "relationship_id": fact["record_id"] + "-link",
                "relationship_revision": "example-revision-1",
                "source_connection_id": "example-source",
                "from_ref": fact,
                "to_ref": product,
                "valid_from": "2026-10-18T00:00:00Z",
                "recorded_at": TIME,
                "mapping_version": "example-map-1",
            }
        )
    links.append(
        {
            "relationship_type": "portfolio_product",
            "relationship_id": "example-membership",
            "relationship_revision": "example-revision-1",
            "source_connection_id": "example-source",
            "from_ref": portfolio,
            "to_ref": product,
            "valid_from": "2026-10-18T00:00:00Z",
            "recorded_at": TIME,
            "mapping_version": "example-map-1",
        }
    )
    return {
        "status": "complete",
        "dataset_version": "example-dataset-1",
        "mapping_versions": ["example-map-1"],
        "facts": [
            {"subject_ref": work, "kind": "work", "effective_at": TIME, "recorded_at": TIME},
            {"subject_ref": cost, "kind": "cost", "amount": "10.00", "currency": "USD", "effective_at": TIME, "recorded_at": TIME},
        ],
        "relationships": links,
        "allocations": [],
    }


@pytest.mark.asyncio
async def test_deployable_route_uses_current_project_scope_and_read_only_provider(test_client, db_session, member, monkeypatch):
    db_session.add(Project(id=PROJECT, tenant_id=member.org_id, name="Example", owner_user_id=member.user_id))
    await db_session.commit()
    monkeypatch.setenv("BG_INSIGHTS_RESULTS_BUCKET", "example-insights-bucket")
    client = Mock()
    client.get_object.return_value = {"Body": io.BytesIO(json.dumps(snapshot(member.org_id)).encode())}
    monkeypatch.setattr(routes.boto3, "client", lambda service: client)
    base = f"/engineering-insights/v1/projects/{PROJECT}/results"
    params = {"view": "business_context", "product_id": "example-product", "as_of": TIME}
    response = await test_client.get(base, params=params)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["work_count"] == 1
    assert body["cost_by_currency"] == {"USD": "10.00"}
    assert body["dataset_version"] == "example-dataset-1"
    assert {row["subject_ref"]["record_id"] for row in body["associations"]} == {"example-work", "example-cost"}
    assert {row["portfolio_ids"][0] for row in body["contexts"]} == {"example-portfolio"}
    client.get_object.assert_called_once_with(Bucket="example-insights-bucket", Key=f"results/v1/{member.org_id}/{PROJECT}/published.json")
    denied = await test_client.get(base.replace(PROJECT, "foreign-project"), params=params)
    assert denied.status_code == 404
    assert denied.json() == {"error": {"code": "not_found", "message": "Result unavailable"}}
    assert client.get_object.call_count == 1
    project = await db_session.get(Project, (member.org_id, PROJECT))
    project.owner_user_id = "revoked-owner"
    await db_session.commit()
    revoked = await test_client.get(base, params=params)
    assert revoked.status_code == 404
    assert revoked.json() == denied.json()
    assert client.get_object.call_count == 1


def test_gateway_image_stages_canonical_insights_read_code():
    gateway = Path(__file__).resolve().parents[2]
    owned = gateway.parent / "insights"
    for source in ("results.py", "projection.py"):
        assert (gateway / "contracts" / "insights" / source).read_bytes() == (owned / source).read_bytes()
    assert "from contracts.insights import results" in (gateway / "Dockerfile").read_text()
    policy = (gateway / "infra" / "gateway-role-policies.tf").read_text()
    assert "InsightsResultsRead" in policy and "InsightsResultsDecrypt" in policy
