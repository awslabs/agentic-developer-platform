"""Planning lookup accepts only body-bound trusted producer identity."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.agentauth import repository_context_routes as endpoint
from src.agentauth.bootstrap import envelope_digest
from tests.agentauth.test_work_producer import ROLE, proof
from tests.agentauth.test_work_producer import sts as sts_fixture

sts = sts_fixture
PATH = "/internal/v1/agent/work/repository-context"
SOURCE = {"provider": "github", "instance": "https://github.com", "repository_id": 34, "repository": "org/repo", "issue": 42}
BODY = {"tenant_id": "tenant", "human_id": "human", "installation_id": 17, "source": SOURCE}


def resolved():
    return {
        "schema_version": 1,
        "status": "resolved",
        "source": dict(SOURCE),
        "choices": [],
        "product": {"id": "p", "name": "Product"},
        "project": {"id": "j", "name": "Project"},
        "superplane": {"status": "resolved", "selected_workspace_id": "w", "workspaces": [{"id": "w", "name": "Workspace"}]},
    }


@pytest.fixture
def harness(sts, monkeypatch):
    resolver = AsyncMock(return_value=resolved())
    monkeypatch.setattr(endpoint, "planning_context", resolver)
    app = FastAPI()
    app.include_router(endpoint.router)
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, resolver=resolver, sts=sts)


def post(harness, body=None, headers=None):
    return harness.client.post(
        PATH, json=BODY if body is None else body, headers={"X-Adp-Producer-Proof": proof(envelope_digest(BODY))} if headers is None else headers
    )


def test_body_bound_producer_reaches_lookup(harness):
    response = post(harness)
    assert response.status_code == 200
    assert response.json() == resolved()
    assert response.headers["cache-control"] == "no-store"
    harness.resolver.assert_awaited_once_with(**BODY)


@pytest.mark.parametrize("headers", [{}, {"X-Internal-Api-Key": "shared"}, {"X-Adp-Role-Arn": ROLE}, {"X-Adp-Run-Credential": "run"}])
def test_non_producer_credentials_refused(harness, headers):
    assert post(harness, headers=headers).status_code == 403
    harness.resolver.assert_not_awaited()


def test_valid_worker_aws_identity_refused(harness):
    harness.sts["role"] = "worker"
    assert post(harness).status_code == 403
    harness.resolver.assert_not_awaited()


@pytest.mark.parametrize(
    "field,value", [("tenant_id", "victim"), ("human_id", "other"), ("installation_id", 18), ("source", {**SOURCE, "repository_id": 99})]
)
def test_signed_identity_cannot_be_rebound(harness, field, value):
    assert post(harness, {**BODY, field: value}).status_code == 403
    harness.resolver.assert_not_awaited()


@pytest.mark.parametrize("field", ["workspace_id", "product_id", "project_id", "admitted_project", "run_id"])
def test_caller_cannot_force_selection(harness, field):
    assert post(harness, {**BODY, field: "other"}).status_code == 422
    harness.resolver.assert_not_awaited()


@pytest.mark.parametrize("error", [RuntimeError("private credentials"), TimeoutError("private endpoint")])
def test_optional_failure_is_sanitized(harness, error):
    harness.resolver.side_effect = error
    response = post(harness)
    assert response.status_code == 200
    assert response.json() == {"schema_version": 1, "status": "unavailable", "source": SOURCE, "choices": []}


def test_representative_database_latency_is_allowed(harness):
    async def delayed(**kwargs):
        await asyncio.sleep(0.8)
        return resolved()

    harness.resolver.side_effect = delayed
    assert post(harness).json() == resolved()


def test_projection_removes_private_extras_at_every_level():
    value = resolved()
    value["secret"] = "private"
    for key in ("source", "product", "project", "superplane"):
        value[key]["secret"] = "private"
    value["superplane"]["workspaces"][0]["credentials"] = "private"
    assert endpoint.bounded_context(value) == resolved()
    value.update(
        status="selection_required",
        choices=[
            {"product": {"id": "a", "name": "A", "secret": "private"}, "project": {"id": "b", "name": "B", "secret": "private"}, "secret": "private"}
        ],
    )
    assert "private" not in str(endpoint.bounded_context(value))


@pytest.mark.parametrize("kind", ["name", "id", "workspace_count", "bytes"])
def test_oversize_context_is_unavailable_without_arbitrary_workspace_selection(kind):
    value = resolved()
    if kind in {"name", "id"}:
        value["product"][kind] = "x" * 256
    else:
        value["superplane"] = {
            "status": "selection_required",
            "workspaces": [{"id": f"w{i}", "name": "界" * 200 if kind == "bytes" else "Workspace"} for i in range(64 if kind == "bytes" else 65)],
        }
    assert endpoint.bounded_context(value) == {"schema_version": 1, "status": "unavailable", "source": SOURCE, "choices": []}
