"""SCN-04: real HTTP, mediated MCP and CLI transports share a bounded trace."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from adp_platform_common.understanding import MAX_UNDERSTANDING_RECORDS
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.agentauth import product_knowledge
from src.auth.dependencies import get_current_user
from src.internal import tools_knowledge as mediator
from src.internal import tools_product_trace as trace_tools
from src.knowledge import product_trace
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db
from tests.cli.test_adp_knowledge import k
from tests.internal.test_tools_knowledge import HEADERS, PRINCIPAL, packet
from tests.internal.test_tools_knowledge import bridge as _bridge_fixture

pytest_plugins = ["tests.internal.test_tools_knowledge", "tests.internal.test_tools_dynamic_catalogue"]
bridge = _bridge_fixture

PRODUCT = "11111111-1111-4111-8111-111111111111"
ASSET = "00000000-0000-4000-8000-000000000101"
PREFIX = f"{PRINCIPAL['tenant_id']}:{PRODUCT}:{ASSET}:"
ROOT = PREFIX + "symbol:endpoint"
WORKER = PREFIX + "symbol:worker"


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["linear", "converging", "unavailable"])
async def test_trace_http_mcp_cli_parity(bridge, monkeypatch, scenario):
    monkeypatch.setenv("AGENT_CONTEXT_ENABLED", "true")
    bridge.policy["allowed_tools"].append("knowledge.trace")
    bridge.policy["consented_tools"].append("knowledge.trace")
    bridge.policy["tool_max_cost_usd"]["knowledge.trace"] = "0.01"
    actor = SimpleNamespace(org_id=PRINCIPAL["tenant_id"], user_id=PRINCIPAL["user_id"], account_type="human")
    reference = {"bucket": "fixture-bucket", "object_key": "fixture-object", "version_id": "version-one", "sha256": "a" * 64, "start": 0, "end": 6}
    rows = []
    handler = PREFIX + "symbol:handler"
    data = PREFIX + "symbol:data"
    records = [
        (ROOT, "entity", None, None),
        (WORKER, "entity", None, None),
        (PREFIX + "call:one", "edge", ROOT, WORKER),
    ]
    if scenario == "converging":
        records.extend(
            [
                (handler, "entity", None, None),
                (data, "entity", None, None),
                (PREFIX + "call:two", "edge", ROOT, handler),
                (PREFIX + "call:three", "edge", handler, data),
                (PREFIX + "call:four", "edge", WORKER, data),
            ]
        )
    elif scenario == "unavailable":
        records.append((PREFIX + "call:private", "edge", WORKER, data))
    for record_id, kind, from_id, to_id in records:
        rows.append(
            {
                "publication_id": "publication-one",
                "asset_id": ASSET,
                "source_revision": "revision-one",
                "record_id": record_id,
                "kind": kind,
                "native_ref": {"tenant_id": actor.org_id, "product_id": PRODUCT, "source_id": ASSET, "native_revision": "revision-one"},
                "payload": {"name": "worker" if record_id == WORKER else "endpoint"},
                "evidence_refs": [reference],
                "origin": "extracted",
                "coverage": {"dynamic_calls": "unknown"},
                "from_id": from_id,
                "to_id": to_id,
                "relation_type": "calls" if kind == "edge" else None,
            }
        )

    class Query:
        def mappings(self):
            return rows

    class ContextDatabase:
        async def execute(self, statement, parameters):
            assert "p.state='current'" in str(statement)
            assert parameters == {"tenant": actor.org_id, "product": PRODUCT, "assets": [ASSET], "record_limit": MAX_UNDERSTANDING_RECORDS + 1}
            return Query()

    context_db = ContextDatabase()
    access = AsyncMock()
    source_access = AsyncMock()
    monkeypatch.setattr(product_trace, "require_product_access", access)
    monkeypatch.setattr(product_trace, "authorize_product_structure", source_access)
    monkeypatch.setattr(product_knowledge, "authorize_product", AsyncMock())
    monkeypatch.setattr(trace_tools, "stored_product_actor", AsyncMock(return_value=actor))

    async def context_sessions():
        yield context_db

    monkeypatch.setattr(trace_tools, "get_agent_context_db", context_sessions)
    app = FastAPI()
    app.include_router(product_trace.router)
    app.dependency_overrides[get_agent_context_db] = lambda: context_db
    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[get_current_user] = lambda: actor
    max_nodes = 4 if scenario == "converging" else 2
    arguments = {"target": ROOT, "source_filters": [ASSET], "max_depth": 3, "max_nodes": max_nodes}
    destination_args = []
    if scenario == "linear":
        arguments["destination"] = WORKER
        destination_args = ["--destination", WORKER]

    with TestClient(app) as host:
        http = host.post(f"/agent-context/products/{PRODUCT}/trace", json=arguments)
        assert http.status_code == 200, http.text
        assert http.headers["cache-control"] == "no-store"
        expected = http.json()
        assert expected["status"] == ("partial" if scenario == "unavailable" else "ok")
        assert expected["coverage"]["entities_visited"] == max_nodes
        assert expected["coverage"]["cycles_skipped"] == 0
        assert expected["truncated"] is False
        assert expected["paths"][0]["relationships"][0]["evidence_refs"] == [reference]
        if scenario == "converging":
            assert [[entity["record_id"] for entity in path["entities"]] for path in expected["paths"]] == [
                [ROOT, handler, data],
                [ROOT, WORKER, data],
            ]
            assert [[edge["record_id"] for edge in path["relationships"]] for path in expected["paths"]] == [
                [PREFIX + "call:two", PREFIX + "call:three"],
                [PREFIX + "call:one", PREFIX + "call:four"],
            ]
        elif scenario == "unavailable":
            assert expected["gaps"] == [{"after_id": WORKER, "reason": "missing_transition"}]
            assert data not in str(expected)
            assert PREFIX + "call:private" not in str(expected)

        class CliTransport:
            def request(self, method, path, payload):
                response = host.request(method, path, json=payload)
                response.raise_for_status()
                return response.json()

        cli = k.execute(
            k.parser().parse_args(
                [
                    "knowledge",
                    "trace",
                    ROOT,
                    "--product",
                    PRODUCT,
                    *destination_args,
                    "--source-filter",
                    ASSET,
                    "--max-depth",
                    "3",
                    "--max-nodes",
                    str(max_nodes),
                    "--json",
                ]
            ),
            CliTransport(),
        )
        assert cli["detail"] == expected
        assert host.post(f"/agent-context/products/{PRODUCT}/trace", json={**arguments, "max_depth": 9}).status_code == 422
        assert host.post(f"/agent-context/products/{PRODUCT}/trace", json={**arguments, "max_nodes": True}).status_code == 422

    listing = await bridge.client.post(mediator.PATH, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, headers=HEADERS)
    assert listing.status_code == 200, listing.text
    assert "trace" in [tool["name"] for tool in listing.json()["result"]["tools"]]
    rpc = await bridge.client.post(mediator.PATH, json=packet("trace", {"product_id": PRODUCT, **arguments}), headers=HEADERS)
    assert rpc.status_code == 200, rpc.text
    assert json.loads(rpc.json()["result"]["content"][0]["text"]) == expected
    assert len(bridge.forwards) == 1
    denied = await bridge.client.post(mediator.PATH, json=packet("trace", {"product_id": PRODUCT, **arguments, "max_nodes": 0}), headers=HEADERS)
    assert denied.status_code == 422
    assert access.await_count >= 6 and source_access.await_count >= 6


@pytest.mark.asyncio
async def test_trace_requires_product_admission(bridge, monkeypatch):
    monkeypatch.setenv("AGENT_CONTEXT_ENABLED", "true")
    denied = await bridge.client.post(mediator.PATH, json=packet("trace", {"product_id": PRODUCT, "target": ROOT}), headers=HEADERS)
    assert denied.status_code == 403
    missing = await bridge.client.post(mediator.PATH, json=packet("trace", {"target": ROOT}), headers=HEADERS)
    assert missing.status_code == 422
