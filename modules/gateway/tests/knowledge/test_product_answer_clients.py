"""Product explain clients use the existing scoped answer contract."""

import asyncio
import copy
import json
import os
import shutil
import socket
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import boto3
import httpx
import pytest
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from moto import mock_aws
from starlette.responses import JSONResponse, Response

from src.agentauth.chat_answer_evidence import ProductAnswerEvidence
from src.agentauth.product_knowledge import requested_product
from src.internal import tools_knowledge as mediator
from src.internal import tools_product_explain as explain_tools
from src.products.models import ProjectRun
from src.shared.models.tool_entitlement import ToolEntitlement
from tests.internal.test_tools_knowledge import HEADERS, PRINCIPAL, packet
from tests.internal.test_tools_knowledge import bridge as _bridge_fixture

pytest_plugins = ["tests.internal.test_tools_knowledge", "tests.internal.test_tools_dynamic_catalogue", "tests.agentauth.test_chat_platform_tools"]

# Keep the shared fixture local even when pytest collects its donor module first.
bridge = _bridge_fixture

PRODUCT = "11111111-1111-4111-8111-111111111111"
REPOSITORIES = ("00000000-0000-4000-8000-000000000101", "00000000-0000-4000-8000-000000000102")
GUIDE = "00000000-0000-4000-8000-000000000103"
SERVICE = "00000000-0000-4000-8000-000000000104"
FACTS = {
    REPOSITORIES[0]: ("Repository one deploys in stages.", "repo-a-rev-7", "one/deploy.py:7"),
    REPOSITORIES[1]: ("Repository two verifies rollback.", "repo-b-rev-9", "two/rollback.py:9"),
    GUIDE: ("The guide requires a review.", "guide-rev-4", "guide.md:4"),
    SERVICE: ("The prior result passed the gate.", "result-rev-2", "result:2"),
}
FOREIGN_PRODUCT = "22222222-2222-4222-8222-222222222222"
FOREIGN_SOURCE = "00000000-0000-4000-8000-000000000106"
EXPECTED = {
    "sections": [{"title": "Evidence", "claims": [{"text": "Pinned fact", "citation_id": "fixture-citation", "native_revision": "rev-1"}]}],
    "coverage": {"status": "complete"},
    "mixed_revisions": [],
}


@pytest.fixture
def api(api):
    from src.agentauth import chat_data_routes

    with mock_aws():
        table = boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="product-chat-provenance",
            KeySchema=[{"AttributeName": "PK", "KeyType": "HASH"}, {"AttributeName": "SK", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "PK", "AttributeType": "S"}, {"AttributeName": "SK", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        table.put_item(
            Item={
                "PK": "session#session-a",
                "SK": "header",
                "orgId": "tenant-a",
                "tenantId": "tenant-a",
                "teamId": "team-a",
                "ownerUserId": "owner-a",
            }
        )
        authority, _capabilities = api.client.app.dependency_overrides[chat_data_routes.runtime]()
        authority.context_table = table
        yield api


async def generated_chat(api, headers):
    agent = Path(__file__).resolve().parents[3] / "agent-factory" / "agent"
    register = agent / "node_modules" / "ts-node" / "register" / "transpile-only.js"
    node = shutil.which("node")
    assert node and register.is_file(), "Install Node >=22 and run npm ci --include=dev in modules/agent-factory/agent"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        server = uvicorn.Server(uvicorn.Config(api.client.app, lifespan="off", log_config=None, access_log=False))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                        raise AssertionError("Gateway test host did not start")
                    await asyncio.sleep(0.01)
            process = await asyncio.create_subprocess_exec(
                node,
                "--require",
                str(register),
                str(Path(__file__).with_name("product_chat_turn.cjs")),
                json.dumps({"agent": str(agent), "base": f"http://127.0.0.1:{listener.getsockname()[1]}", "headers": headers}),
                cwd=agent,
                env={**os.environ, "NODE_ENV": "development", "TS_NODE_PROJECT": str(agent / "tsconfig.json")},
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            assert process.returncode == 0, stderr.decode()
            return json.loads(stdout)
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=5)


@pytest.mark.chat_ports
async def test_real_client_parity(api, bridge, database, monkeypatch):
    from src.agentauth import chat_platform_tools, chat_product_release
    from src.agentauth.door_identity import sign_door_identity
    from src.auth.dependencies import get_current_user
    from src.knowledge import product_explain, search
    from src.products import work_scope
    from src.shared.database import get_db
    from src.shared.database_agent_context import get_agent_context_db
    from src.shared.identity import product_authority
    from tests.agentauth.test_chat_platform_tools import HEADERS as CHAT_HEADERS
    from tests.agentauth.test_knowledge_service import PUBLIC_KEYS, SIGNING_ENV, verify_identity
    from tests.cli.test_adp_knowledge import k

    monkeypatch.setenv("AGENT_CONTEXT_ENABLED", "true")
    monkeypatch.setenv("ADP_DOOR_SERVICE_URL", "http://door.test")
    frozen_time = 2_000_000_000
    monkeypatch.setattr("src.agentauth.door_identity.time", SimpleNamespace(time=lambda: frozen_time))
    for name, value in SIGNING_ENV.items():
        monkeypatch.setenv(name, value)

    tenant = "tenant-a"
    foreign_tenant = "tenant-b"
    owner_sub = "11111111-1111-4111-8111-111111111112"
    actor = SimpleNamespace(org_id=tenant, user_id="owner-a", account_type="human")
    attempt = "00000000-0000-4000-8000-000000000105"
    timestamp = datetime(2030, 1, 1, tzinfo=UTC)
    assets = {
        asset_id: {
            "id": UUID(asset_id),
            "asset_type": "repo",
            "source_ref": f"https://example.test/{asset_id}",
            "display_name": "Fixture repository",
            "tags": {},
            "metadata": {},
            "tenant_id": tenant,
            "owner_sub": None,
            "project_id": None,
            "product_id": PRODUCT,
            "status": "complete",
            "last_error": None,
            "retry_count": 0,
            "registered_by": "owner-a",
            "created_at": timestamp,
            "updated_at": timestamp,
            "ingestion_attempt_id": UUID(attempt),
        }
        for asset_id in REPOSITORIES
    }
    assets[FOREIGN_SOURCE] = {
        **assets[REPOSITORIES[0]],
        "id": UUID(FOREIGN_SOURCE),
        "product_id": FOREIGN_PRODUCT,
        "tenant_id": foreign_tenant,
    }
    hits = [
        {
            "asset_id": asset_id,
            "ingestion_attempt_id": attempt,
            "product_id": PRODUCT,
            "tenant_id": tenant,
            "owner_sub": "",
            "visibility": "product",
            "chunk_text": FACTS[asset_id][0],
            "section_heading": "Fixture",
        }
        for asset_id in REPOSITORIES
    ]
    hits.append(
        {**hits[0], "asset_id": FOREIGN_SOURCE, "product_id": FOREIGN_PRODUCT, "tenant_id": foreign_tenant, "chunk_text": "Foreign Product secret"}
    )
    records = [
        {
            "asset_id": asset_id,
            "source_revision": revision,
            "kind": "item",
            "native_ref": {"native_revision": revision},
            "payload": {"summary": statement},
            "evidence_refs": [{"ref": reference}],
            "coverage": "complete",
            "product_source": None,
            "binding_generation": None,
        }
        for asset_id, (statement, revision, reference) in list(FACTS.items())[:2]
    ]
    records.append({**records[0], "asset_id": FOREIGN_SOURCE, "payload": {"summary": "Foreign Product secret"}})

    class Rows:
        def __init__(self, values):
            self.values = values

        def all(self):
            return self.values

        def mappings(self):
            return self.values

        def scalars(self):
            return self

    class ContextDB:
        async def execute(self, statement, parameters):
            query = str(statement)
            if "SELECT id FROM knowledge_assets" in query:
                assert parameters == {"product_id": PRODUCT, "tenant_id": tenant}
                return Rows([asset_id for asset_id in assets if asset_id != FOREIGN_SOURCE])
            if "understanding_publications" in query:
                assert parameters["product"] == PRODUCT
                assert parameters["tenant"] == tenant
            else:
                assert parameters["product_id"] == PRODUCT
                assert parameters["tenant_id"] == tenant
            if "FROM understanding_publications" in query:
                return Rows([row for row in records if row["asset_id"] in parameters["assets"] and row["asset_id"] != FOREIGN_SOURCE])
            assert "FROM knowledge_assets" in query
            return Rows(
                [
                    SimpleNamespace(**assets[asset_id], _mapping=assets[asset_id])
                    for asset_id in parameters["ids"]
                    if asset_id in assets
                    and assets[asset_id]["tenant_id"] == parameters["tenant_id"]
                    and assets[asset_id]["product_id"] == parameters["product_id"]
                ]
            )

    context_db = ContextDB()
    door_calls = []
    held = asyncio.Event()
    release = asyncio.Event()
    pause_mediator = False
    door = FastAPI()

    @door.post("/call")
    async def door_search(request: Request):
        body = await request.body()
        claims = verify_identity(request.headers["x-adp-door-identity"], PUBLIC_KEYS, method="POST", path="/call", body=body, now=frozen_time)
        assert claims["tenant_id"] == tenant and claims["product_id"] == PRODUCT
        assert claims["asset_owner_id"] == "owner-a"
        arguments = json.loads(body)["arguments"]
        assert arguments["scope"] == "docs" and arguments["product_id"] == PRODUCT
        door_calls.append(arguments)
        if pause_mediator:
            held.set()
            await release.wait()
        return JSONResponse({"results": hits})

    async def forward(method, url, headers, body):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=door), base_url="http://door.test") as client:
            response = await client.request(method, url, headers=headers, content=body)
        return Response(response.content, status_code=response.status_code)

    monkeypatch.setattr(search, "forward_door", forward)
    monkeypatch.setattr(search, "sign_door_identity", sign_door_identity)
    monkeypatch.setattr(
        search,
        "_search_identity",
        AsyncMock(return_value=({"x-owner-sub": owner_sub, "x-asset-owner-id": "owner-a", "x-product-id": PRODUCT}, actor, "owner-a")),
    )
    monkeypatch.setattr(search, "admit_search", AsyncMock(return_value=SimpleNamespace(dispatched=False, result=None)))
    monkeypatch.setattr(search, "finalize_search", AsyncMock(return_value=True))
    monkeypatch.setattr(work_scope, "resolve_project", AsyncMock(return_value="project-a"))
    monkeypatch.setattr(product_explain, "require_product_access", AsyncMock())
    monkeypatch.setattr(
        product_explain.capability_configuration,
        "load",
        AsyncMock(return_value=(1, SimpleNamespace(capabilities=SimpleNamespace(search=True), limits=SimpleNamespace(model_tokens=16000)))),
    )
    monkeypatch.setattr(
        product_explain,
        "read_guides",
        AsyncMock(
            return_value=[
                {
                    "source_id": GUIDE,
                    "analyzed_revision": FACTS[GUIDE][1],
                    "coverage": "complete",
                    "sections": [{"body": FACTS[GUIDE][0], "citations": [{"ref": FACTS[GUIDE][2]}], "coverage": "complete"}],
                }
            ]
        ),
    )
    monkeypatch.setattr(
        product_explain,
        "_service_claims",
        AsyncMock(
            return_value=[
                product_explain._claim(
                    FACTS[SERVICE][0],
                    source_id=SERVICE,
                    kind="service",
                    native_revision=FACTS[SERVICE][1],
                    analyzed_revision=FACTS[SERVICE][1],
                    evidence=[{"ref": FACTS[SERVICE][2]}],
                    coverage="complete",
                )
            ]
        ),
    )
    stored_actor = AsyncMock(
        side_effect=lambda _database, **identity: SimpleNamespace(org_id=identity["tenant_id"], user_id=identity["user_id"], account_type="human")
    )
    monkeypatch.setattr(product_authority, "stored_product_actor", stored_actor)
    monkeypatch.setattr(explain_tools, "stored_product_actor", stored_actor)

    async def context_sessions():
        yield context_db

    monkeypatch.setattr("src.shared.database_agent_context.get_agent_context_db", context_sessions)
    monkeypatch.setattr(explain_tools, "get_agent_context_db", context_sessions)
    monkeypatch.setattr(chat_product_release, "get_agent_context_db", context_sessions)
    monkeypatch.setattr(chat_product_release, "stored_product_actor", stored_actor)
    monkeypatch.setattr("src.agentauth.product_knowledge.authorize_product", AsyncMock())
    bridge.policy["allowed_tools"].append("knowledge.explain")
    bridge.policy["consented_tools"].append("knowledge.explain")
    bridge.policy["tool_max_cost_usd"]["knowledge.explain"] = "0.01"

    api.capabilities.verify_run.return_value = SimpleNamespace(
        run_id="run-a", tenant_id=tenant, user_id="owner-a", team_id="team-a", session_id="session-a", attempt=1
    )
    api.policy["allowed_tools"].append("knowledge.explain")
    api.policy["consented_tools"].append("knowledge.explain")
    api.policy["tool_max_cost_usd"]["knowledge.explain"] = "0.01"
    async with database() as db:
        await db.run_sync(lambda sync_db: ProjectRun.__table__.create(sync_db.bind))
        db.add(ToolEntitlement(org_id=tenant, team_id="", tool_name="knowledge.explain", enabled=True))
        db.add(
            ProjectRun(
                tenant_id=tenant, run_id="session-a", product_id=PRODUCT, project_id="project-a", owner_user_id="owner-a", relationship_revision=1
            )
        )
        await db.commit()
    monkeypatch.setattr(chat_platform_tools, "authorize_project_selection", AsyncMock(return_value=SimpleNamespace(product_id=PRODUCT)))

    app = FastAPI()
    app.include_router(product_explain.router)
    app.dependency_overrides[get_agent_context_db] = lambda: context_db
    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[get_current_user] = lambda: actor
    client_answers = []

    def check(answer):
        client_answers.append(answer)
        claims = answer["sections"][0]["claims"]
        assert {claim["source_id"] for claim in claims} == set(FACTS)
        for claim in claims:
            statement, revision, reference = FACTS[claim["source_id"]]
            assert claim["text"] == statement
            assert claim["native_revision"] == claim["analyzed_revision"] == revision
            assert claim["evidence"] == [{"ref": reference}]
            assert len(claim["citation_id"]) == 64
        assert answer["coverage"]["status"] == "complete"
        assert answer["mixed_revisions"] == []

    with TestClient(app) as host:
        response = host.post(f"/agent-context/products/{PRODUCT}/explain", json={"question": "What changed?"})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        check(response.json())

        class CliTransport:
            def request(self, method, path, payload):
                response = host.request(method, path, json=payload)
                response.raise_for_status()
                return response.json()

        cli = k.execute(k.parser().parse_args(["knowledge", "explain", "What changed?", "--product", PRODUCT, "--json"]), CliTransport())
        check(cli["detail"])

    pause_mediator = True
    mediated_task = asyncio.create_task(
        bridge.client.post(
            mediator.PATH,
            json=packet(
                "explain",
                {"product_id": PRODUCT, "question": "What changed?"},
                principal={"user_id": "owner-a", "tenant_id": tenant, "team_id": "team-a"},
                root_human_id="owner-a",
            ),
            headers=HEADERS,
        )
    )
    try:
        async with asyncio.timeout(5):
            await held.wait()
        assert not mediated_task.done()
    finally:
        release.set()
    mediated = await mediated_task
    assert mediated.status_code == 200, mediated.text
    check(json.loads(mediated.json()["result"]["content"][0]["text"]))
    listing = api.client.post("/v1/chat/data/tools/list", headers=CHAT_HEADERS, json={"run_id": "run-a"})
    assert "knowledge___explain" in [tool["name"] for tool in listing.json()["tools"]]
    chat = api.client.post(
        "/v1/chat/data/tools/call",
        headers=CHAT_HEADERS,
        json={
            "run_id": "run-a",
            "tool": "knowledge___explain",
            "arguments": {"question": "What changed?"},
            "request_id": "parity",
        },
    )
    assert chat.status_code == 200, chat.text
    check(chat.json()["result"])
    generated = await generated_chat(api, CHAT_HEADERS)
    assert len(generated["modelRequests"]) == 2
    assert "knowledge___explain" in generated["modelRequests"][0]["tools"]
    assert "evidence" not in generated["modelRequests"][0]
    assert len(generated["toolCalls"]) == 1
    assert generated["toolCalls"][0]["tool"] == "knowledge___explain"
    assert generated["toolCalls"][0]["arguments"] == {"question": "What changed?"}
    check(generated["toolAnswer"])
    delivered = generated["modelRequests"][1]["evidence"]
    assert delivered["status"] == "ok"
    assert delivered["coverage"] == [{"source": "knowledge___explain:product_context", "status": "available"}]
    check(delivered["product_answer"])
    assert generated["reply"] == " ".join(fact[0] for fact in FACTS.values())
    assert "Foreign Product secret" not in generated["reply"]
    assert client_answers[:4] == [client_answers[0]] * 4
    # Chat normalizes the Gateway's empty correction default before the model
    # and result handoff; every other evidence field must remain identical.
    chat_answer = copy.deepcopy(client_answers[0])
    for section in chat_answer["sections"]:
        for claim in section["claims"]:
            claim.setdefault("corrections", [])
    assert client_answers[4:] == [chat_answer] * 2
    assert len(door_calls) == 5
    assert all(call["query"] == "What changed?" for call in door_calls)
    assert all(call["product_id"] == PRODUCT for call in door_calls)
    assert stored_actor.call_count == 3
    assert all(call.kwargs["tenant_id"] == tenant for call in stored_actor.call_args_list)
    assert len(bridge.forwards) == 0
    async with database() as db:
        answer = ProductAnswerEvidence.model_validate(delivered["product_answer"])
        authority = SimpleNamespace(store=SimpleNamespace(table="authority", client=object()))
        launch = api.capabilities.verify_run.return_value
        async with chat_product_release.product_answer_release(authority, launch, db, answer):
            pass
        removed = records.pop(0)
        try:
            with pytest.raises(chat_product_release.ChatAuthorizationRefusedError):
                async with chat_product_release.product_answer_release(authority, launch, db, answer):
                    pytest.fail("Revoked Product claim was released")
        finally:
            records.insert(0, removed)


async def test_bounds_accessibility_and_legacy(monkeypatch):
    from src.auth.dependencies import get_current_user
    from src.knowledge import product_explain, search
    from src.shared.database import get_db
    from src.shared.database_agent_context import get_agent_context_db

    actor = SimpleNamespace(org_id="tenant-a", user_id="owner-a", account_type="human")
    personal_id = "00000000-0000-4000-8000-000000000105"
    attempt = "00000000-0000-4000-8000-000000000107"
    timestamp = datetime(2030, 1, 1, tzinfo=UTC)
    assets = {
        source_id: {
            "id": UUID(source_id),
            "asset_type": "repo",
            "source_ref": f"https://example.test/{source_id}",
            "display_name": "Fixture source",
            "tags": {},
            "metadata": {},
            "tenant_id": actor.org_id,
            "owner_sub": "owner-a" if source_id == personal_id else None,
            "project_id": None,
            "product_id": None if source_id == personal_id else PRODUCT,
            "status": "complete",
            "last_error": None,
            "retry_count": 0,
            "registered_by": "owner-a",
            "created_at": timestamp,
            "updated_at": timestamp,
            "ingestion_attempt_id": UUID(attempt),
        }
        for source_id in (*REPOSITORIES, personal_id)
    }

    class Registry:
        async def execute(self, statement, parameters):
            rows = [
                SimpleNamespace(**assets[source_id], _mapping=assets[source_id])
                for source_id in parameters["ids"]
                if source_id in assets
                and assets[source_id]["product_id"] == parameters["product_id"]
                and assets[source_id]["owner_sub"] == parameters["owner_id"]
            ]
            return SimpleNamespace(all=lambda: rows)

    registry = Registry()
    door_calls = []

    async def forward(_method, _url, _headers, payload):
        arguments = json.loads(payload)["arguments"]
        door_calls.append(arguments)
        selected = [personal_id] if arguments["scope"] == "personal" else list(REPOSITORIES)
        hits = [
            {
                "asset_id": source_id,
                "ingestion_attempt_id": attempt,
                "product_id": assets[source_id]["product_id"] or "",
                "tenant_id": actor.org_id,
                "owner_sub": assets[source_id]["owner_sub"] or "",
                "visibility": "personal" if source_id == personal_id else "product",
                "chunk_text": "Personal note" if source_id == personal_id else "Product fact",
            }
            for source_id in selected
        ]
        return Response(json.dumps({"results": hits}), media_type="application/json")

    monkeypatch.setenv("ADP_DOOR_SERVICE_URL", "http://door.test")
    monkeypatch.setattr(
        search,
        "_search_identity",
        AsyncMock(
            side_effect=lambda _db, _actor, product_id: (
                {"x-owner-sub": "login-a", "x-asset-owner-id": "owner-a", **({"x-product-id": PRODUCT} if product_id else {})},
                actor,
                "owner-a",
            )
        ),
    )
    monkeypatch.setattr(search, "admit_search", AsyncMock(return_value=SimpleNamespace(dispatched=False, result=None)))
    monkeypatch.setattr(search, "finalize_search", AsyncMock(return_value=True))
    monkeypatch.setattr(search, "sign_door_identity", lambda **kwargs: "signed-fixture")
    monkeypatch.setattr(search, "forward_door", forward)
    monkeypatch.setattr("src.products.work_scope.resolve_project", AsyncMock(return_value="project-a"))
    monkeypatch.setattr(product_explain, "require_product_access", AsyncMock())
    monkeypatch.setattr(
        product_explain.capability_configuration,
        "load",
        AsyncMock(
            return_value=(
                1,
                SimpleNamespace(
                    capabilities=SimpleNamespace(search=True),
                    limits=SimpleNamespace(model_tokens=16000),
                ),
            )
        ),
    )
    pinned = [
        product_explain._claim(
            FACTS[source_id][0],
            source_id=source_id,
            kind=kind,
            native_revision=FACTS[source_id][1],
            analyzed_revision=FACTS[source_id][1],
            evidence=[{"ref": FACTS[source_id][2]}],
            coverage="partial" if kind == "guide" else "complete",
        )
        for source_id, kind in ((*[(source_id, "repository") for source_id in REPOSITORIES], (GUIDE, "guide"), (SERVICE, "service")))
    ]
    stale = {**pinned[0], "native_revision": "repo-a-rev-6"}
    source_coverage = [{"source_id": GUIDE, "kind": "guide", "coverage": "partial"}]

    async def collect(body, _context_db, _gateway_db, _actor, _product_id, result, *, lock=False, repository_snapshot=None):
        assert {str(item.asset.id) for item in result.items} == set(REPOSITORIES)
        assert repository_snapshot == ({"claims": [], "coverage": []} if lock else None)
        return (
            [
                claim
                for claim in [pinned[3], pinned[1], pinned[0], stale, pinned[2]]
                if not body.source_filters or claim["source_id"] in body.source_filters
            ],
            source_coverage,
        )

    monkeypatch.setattr(product_explain, "_collect_claims", collect)
    app = FastAPI()
    app.include_router(product_explain.router)
    app.dependency_overrides[get_agent_context_db] = lambda: registry
    app.dependency_overrides[get_db] = lambda: registry
    app.dependency_overrides[get_current_user] = lambda: actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway.test") as client:
        response = await client.post(
            f"/agent-context/products/{PRODUCT}/explain",
            json={
                "question": "What changed?",
                "max_items": 2,
            },
        )
        assert response.status_code == 200, response.text
        answer = response.json()
        assert response.headers["cache-control"] == "no-store"
        assert [claim["source_id"] for claim in answer["sections"][0]["claims"]] == list(REPOSITORIES)
        assert [claim["native_revision"] for claim in answer["sections"][0]["claims"]] == [FACTS[source_id][1] for source_id in REPOSITORIES]
        assert all(claim["citation_id"] and claim["evidence"] == [{"ref": FACTS[claim["source_id"]][2]}] for claim in answer["sections"][0]["claims"])
        assert answer["truncation"]["omitted_at_least"] == {"items": 2, "tokens": 0}
        assert answer["coverage"]["status"] == "partial"
        assert answer["coverage"]["missing_sources"] == ["guide", "service"]
        assert answer["coverage"]["partial_sources"] == source_coverage
        assert answer["mixed_revisions"] == [{"source_id": REPOSITORIES[0], "revisions": ["repo-a-rev-6", "repo-a-rev-7"]}]
        assert all(call["scope"] == "docs" and call["product_id"] == PRODUCT for call in door_calls)

        personal = await search.search_knowledge(
            search.KnowledgeSearchRequest(query="personal note", scope="personal"), registry, registry, actor, SimpleNamespace()
        )
        assert [str(item.asset.id) for item in personal.items] == [personal_id]
        assert personal.items[0].excerpt == "Personal note"
        assert door_calls[-1] == {"query": "personal note", "scope": "personal", "limit": 20}
        assert search.admit_search.await_count == search.finalize_search.await_count == 2


async def test_explain_limits_reject_before_budget_and_valid_answers_use_existing_admission(monkeypatch):
    from src.auth.dependencies import get_current_user
    from src.knowledge import product_explain, search
    from src.shared.database import get_db
    from src.shared.database_agent_context import get_agent_context_db

    actor = SimpleNamespace(org_id="tenant-a", user_id="owner-a", account_type="human")
    repository = product_explain._claim(
        "Résumé from the first repository",
        source_id=REPOSITORIES[0],
        kind="repository",
        native_revision="repo-a-rev-7",
        analyzed_revision="repo-a-rev-7",
        evidence=[{"ref": "one/deploy.py:7"}],
        coverage="complete",
    )
    guide = product_explain._claim(
        "The guide requires a review",
        source_id=GUIDE,
        kind="guide",
        native_revision="guide-rev-4",
        analyzed_revision="guide-rev-4",
        evidence=[{"ref": "guide.md:4"}],
        coverage="complete",
    )
    first_claim = product_explain._cite([repository.copy()])[0]
    max_bytes = len(json.dumps(first_claim, sort_keys=True, ensure_ascii=False).encode("utf-8")) + 1
    assert max_bytes < 16000
    configuration = AsyncMock(
        return_value=(
            1,
            SimpleNamespace(
                capabilities=SimpleNamespace(search=True),
                limits=SimpleNamespace(model_tokens=max_bytes),
            ),
        )
    )
    access = AsyncMock()
    collect = AsyncMock(return_value=([repository, guide], []))
    monkeypatch.setattr(product_explain, "require_product_access", access)
    monkeypatch.setattr(product_explain.capability_configuration, "load", configuration)
    monkeypatch.setattr(product_explain, "_collect_claims", collect)
    monkeypatch.setenv("ADP_DOOR_SERVICE_URL", "http://door.test")
    budget_context = SimpleNamespace(org_id="tenant-a", user_id="login-a")
    monkeypatch.setattr(
        search,
        "_search_identity",
        AsyncMock(
            return_value=(
                {"x-owner-sub": "login-a", "x-asset-owner-id": "owner-a", "x-product-id": PRODUCT},
                budget_context,
                "owner-a",
            )
        ),
    )
    monkeypatch.setattr(search, "admit_search", AsyncMock(return_value=SimpleNamespace(dispatched=False, result=None)))
    monkeypatch.setattr(search, "finalize_search", AsyncMock(return_value=True))
    monkeypatch.setattr(search, "sign_door_identity", lambda **kwargs: "signed-fixture")
    forward = AsyncMock(return_value=Response(json.dumps({"results": []}), media_type="application/json"))
    monkeypatch.setattr(search, "forward_door", forward)
    monkeypatch.setattr("src.products.work_scope.resolve_project", AsyncMock(return_value="project-a"))
    app = FastAPI()
    app.include_router(product_explain.router)
    app.dependency_overrides[get_agent_context_db] = lambda: object()
    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[get_current_user] = lambda: actor

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gateway.test") as client:
        for invalid in (
            {"question": " "},
            {"question": "x" * 4097},
            {"question": "ok", "max_items": 0},
            {"question": "ok", "max_items": 51},
            {"question": "ok", "max_tokens": 0},
            {"question": "ok", "max_tokens": 16001},
            {"question": "ok", "source_filters": ["x"] * 51},
            {"question": "ok", "source_filters": ["x" * 129]},
            {"question": "ok", "project": "other"},
        ):
            refusal = await client.post(f"/agent-context/products/{PRODUCT}/explain", json=invalid)
            assert refusal.status_code == 422, (invalid, refusal.text)
        configuration.assert_not_awaited()
        access.assert_not_awaited()
        search.admit_search.assert_not_awaited()
        search.finalize_search.assert_not_awaited()
        forward.assert_not_awaited()

        response = await client.post(
            f"/agent-context/products/{PRODUCT}/explain",
            json={
                "question": "What changed?",
                "max_tokens": 16000,
            },
        )
        assert response.status_code == 200, response.text
        answer = response.json()
        selected = answer["sections"][0]["claims"]
        assert [claim["text"] for claim in selected] == [repository["text"]]
        assert len(json.dumps(selected[0], sort_keys=True, ensure_ascii=False).encode("utf-8")) <= max_bytes
        assert answer["truncation"] == {
            "truncated": True,
            "omitted_at_least": {"items": 0, "tokens": 1},
            "effective_max_tokens": max_bytes,
            "accounting": "claim_json_utf8_bytes_upper_bound",
        }
        assert answer["coverage"]["status"] == "partial"
        assert answer["coverage"]["missing_sources"] == ["guide", "service"]
        assert search.admit_search.await_count == search.finalize_search.await_count == forward.await_count == 1
        assert search.admit_search.await_args.args[1] is budget_context
        assert budget_context._project_attribution == "project-a"
        assert json.loads(forward.await_args.args[3])["arguments"] == {
            "query": "What changed?",
            "scope": "docs",
            "product_id": PRODUCT,
            "limit": 20,
        }
        assert collect.await_count == 2


async def test_explain_mediation_uses_signed_product_scope(bridge, monkeypatch):
    monkeypatch.setenv("AGENT_CONTEXT_ENABLED", "true")
    listing = await bridge.client.post(mediator.PATH, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, headers=HEADERS)
    assert listing.status_code == 200
    tools = {tool["name"]: tool for tool in listing.json()["result"]["tools"]}
    assert "adp_assertion" in tools["explain"]["inputSchema"]["properties"]
    bridge.policy["allowed_tools"].append("knowledge.explain")
    bridge.policy["consented_tools"].append("knowledge.explain")
    bridge.policy["tool_max_cost_usd"]["knowledge.explain"] = "0.01"
    from src.agentauth import product_knowledge

    authority = AsyncMock()
    monkeypatch.setattr(product_knowledge, "authorize_product", authority)
    answer = AsyncMock(return_value={"content": [{"type": "text", "text": json.dumps(EXPECTED)}]})
    monkeypatch.setattr(explain_tools, "execute", answer)
    calls_before = len(bridge.forwards)
    response = await bridge.client.post(mediator.PATH, json=packet("explain", {"product_id": PRODUCT, "question": "What changed?"}), headers=HEADERS)
    assert response.status_code == 200, response.text
    assert json.loads(response.json()["result"]["content"][0]["text"]) == EXPECTED
    assert len(bridge.forwards) == calls_before
    authority.assert_awaited_once()
    assert authority.await_args.kwargs["product_id"] == PRODUCT
    assert authority.await_args.kwargs["user_id"] == PRINCIPAL["user_id"]
    answer.assert_awaited_once()
    assert answer.await_args.args[:2] == ({"product_id": PRODUCT, "question": "What changed?"}, PRINCIPAL)


async def test_explain_adapter_reuses_bounded_http_assembler(monkeypatch):
    context_db = object()
    gateway_db = object()
    actor = object()
    request = object()

    async def context_sessions():
        yield context_db

    monkeypatch.setattr(explain_tools, "get_agent_context_db", context_sessions)
    monkeypatch.setattr(explain_tools, "stored_product_actor", AsyncMock(return_value=actor))
    assembler = AsyncMock(return_value=EXPECTED)
    monkeypatch.setattr(explain_tools, "assemble_answer", assembler)
    result = await explain_tools.execute({"product_id": PRODUCT, "question": "What changed?", "max_items": 2}, PRINCIPAL, gateway_db, request)
    assert json.loads(result["content"][0]["text"]) == EXPECTED
    assembler.assert_awaited_once()
    body, received_context, received_gateway, received_actor, received_product, received_request = assembler.await_args.args
    assert (body.question, body.max_items, body.max_tokens) == ("What changed?", 2, 4000)
    assert (received_context, received_gateway, received_actor, received_product, received_request) == (
        context_db,
        gateway_db,
        actor,
        PRODUCT,
        request,
    )


async def test_chat_tool_retrieves_cited_answer_from_bound_session(api, database, monkeypatch):
    from src.agentauth import chat_platform_tools
    from src.knowledge import product_explain
    from tests.agentauth.test_chat_platform_tools import HEADERS as CHAT_HEADERS

    monkeypatch.setenv("AGENT_CONTEXT_ENABLED", "true")
    api.capabilities.verify_run.return_value = SimpleNamespace(
        run_id="run-a", tenant_id="tenant-a", user_id="owner-a", team_id="team-a", session_id="session-a", attempt=1
    )
    api.policy["allowed_tools"].append("knowledge.explain")
    api.policy["consented_tools"].append("knowledge.explain")
    api.policy["tool_max_cost_usd"]["knowledge.explain"] = "0.01"
    async with database() as db:
        await db.run_sync(lambda sync_db: ProjectRun.__table__.create(sync_db.bind))
        db.add(ToolEntitlement(org_id="tenant-a", team_id="", tool_name="knowledge.explain", enabled=True))
        db.add(
            ProjectRun(
                tenant_id="tenant-a", run_id="session-a", product_id=PRODUCT, project_id="project-a", owner_user_id="owner-a", relationship_revision=1
            )
        )
        await db.commit()

    selection = AsyncMock(return_value=SimpleNamespace(product_id=PRODUCT))
    monkeypatch.setattr(chat_platform_tools, "authorize_project_selection", selection)
    actor = SimpleNamespace(org_id="tenant-a", user_id="owner-a")
    monkeypatch.setattr("src.shared.identity.product_authority.stored_product_actor", AsyncMock(return_value=actor))

    async def context_sessions():
        yield object()

    monkeypatch.setattr("src.shared.database_agent_context.get_agent_context_db", context_sessions)
    monkeypatch.setattr(product_explain, "require_product_access", AsyncMock())
    monkeypatch.setattr(
        product_explain.capability_configuration,
        "load",
        AsyncMock(return_value=(1, SimpleNamespace(capabilities=SimpleNamespace(search=True), limits=SimpleNamespace(model_tokens=16000)))),
    )
    search = AsyncMock(return_value=SimpleNamespace(items=[]))
    monkeypatch.setattr(product_explain, "search_knowledge", search)
    pinned_claims = [
        {
            "text": "Pinned fact",
            "source_id": "repo-one",
            "kind": "repository",
            "native_revision": "rev-1",
            "analyzed_revision": "rev-1",
            "evidence": [{"ref": "a.py:1"}],
            "coverage": "complete",
        },
        {
            "text": "Document fact",
            "source_id": "guide-one",
            "kind": "guide",
            "native_revision": "rev-2",
            "analyzed_revision": "rev-2",
            "evidence": [{"ref": "guide:2"}],
            "coverage": "complete",
        },
    ]
    collect = AsyncMock(return_value=(pinned_claims, []))
    monkeypatch.setattr(product_explain, "_collect_claims", collect)
    listing = api.client.post("/v1/chat/data/tools/list", headers=CHAT_HEADERS, json={"run_id": "run-a"})
    assert listing.status_code == 200, listing.text
    assert "knowledge___explain" in [tool["name"] for tool in listing.json()["tools"]]
    assert "product_id" not in next(tool for tool in listing.json()["tools"] if tool["name"] == "knowledge___explain")["inputSchema"]["properties"]
    call = api.client.post(
        "/v1/chat/data/tools/call",
        headers=CHAT_HEADERS,
        json={
            "run_id": "run-a",
            "tool": "knowledge___explain",
            "arguments": {"question": "What changed?"},
            "request_id": "chat-1",
        },
    )
    assert call.status_code == 200, call.text
    claims = call.json()["result"]["sections"][0]["claims"]
    assert [(claim["text"], claim["native_revision"]) for claim in claims] == [("Document fact", "rev-2"), ("Pinned fact", "rev-1")]
    assert all(claim["citation_id"] for claim in claims)
    assert search.await_args.args[0].product_id == PRODUCT
    assert collect.await_count == 2
    assert selection.await_args.kwargs["product_id"] == PRODUCT
    assert api.activity.record_tool_call.call_args.kwargs["tool"] == "knowledge___explain"
    denied = api.client.post(
        "/v1/chat/data/tools/call",
        headers=CHAT_HEADERS,
        json={
            "run_id": "run-a",
            "tool": "knowledge___explain",
            "arguments": {"question": "What changed?", "product_id": "22222222-2222-4222-8222-222222222222"},
            "request_id": "chat-2",
        },
    )
    assert denied.status_code == 422
    assert search.await_count == 1
    api.capabilities.verify_run.return_value.session_id = "other-session"
    unrelated = api.client.post("/v1/chat/data/tools/list", headers=CHAT_HEADERS, json={"run_id": "run-a"})
    assert "knowledge___explain" not in [tool["name"] for tool in unrelated.json()["tools"]]


async def _paused_chat_generation_revokes_cited_source(api, database, monkeypatch):
    from src.agentauth import chat_platform_tools
    from src.knowledge import product_explain
    from tests.agentauth.test_chat_platform_tools import HEADERS as CHAT_HEADERS

    monkeypatch.setenv("AGENT_CONTEXT_ENABLED", "true")
    api.capabilities.verify_run.return_value = SimpleNamespace(
        run_id="run-a", tenant_id="tenant-a", user_id="owner-a", team_id="team-a", session_id="session-a", attempt=1
    )
    api.policy["allowed_tools"].append("knowledge.explain")
    api.policy["consented_tools"].append("knowledge.explain")
    api.policy["tool_max_cost_usd"]["knowledge.explain"] = "0.01"
    async with database() as db:
        await db.run_sync(lambda sync_db: ProjectRun.__table__.create(sync_db.bind))
        db.add(ToolEntitlement(org_id="tenant-a", team_id="", tool_name="knowledge.explain", enabled=True))
        db.add(
            ProjectRun(
                tenant_id="tenant-a", run_id="session-a", product_id=PRODUCT, project_id="project-a", owner_user_id="owner-a", relationship_revision=1
            )
        )
        await db.commit()

    monkeypatch.setattr(chat_platform_tools, "authorize_project_selection", AsyncMock(return_value=SimpleNamespace(product_id=PRODUCT)))
    actor = SimpleNamespace(org_id="tenant-a", user_id="owner-a")
    monkeypatch.setattr("src.shared.identity.product_authority.stored_product_actor", AsyncMock(return_value=actor))

    async def context_sessions():
        yield object()

    monkeypatch.setattr("src.shared.database_agent_context.get_agent_context_db", context_sessions)
    monkeypatch.setattr(product_explain, "require_product_access", AsyncMock())
    monkeypatch.setattr(
        product_explain.capability_configuration,
        "load",
        AsyncMock(return_value=(1, SimpleNamespace(capabilities=SimpleNamespace(search=True), limits=SimpleNamespace(model_tokens=16000)))),
    )
    search = AsyncMock(return_value=SimpleNamespace(items=[SimpleNamespace(asset=SimpleNamespace(id=REPOSITORIES[0]))]))
    monkeypatch.setattr(product_explain, "search_knowledge", search)
    monkeypatch.setattr(product_explain, "read_guides", AsyncMock(return_value=[]))
    monkeypatch.setattr(product_explain, "_service_claims", AsyncMock(return_value=[]))
    source = {
        "text": "Revoked source claim",
        "source_id": REPOSITORIES[0],
        "kind": "repository",
        "native_revision": "rev-1",
        "analyzed_revision": "rev-1",
        "evidence": [{"ref": "private.test/source#L7", "snippet": "Revoked source snippet"}],
        "coverage": "complete",
    }
    revoked = False

    async def source_records(*args, **kwargs):
        return [] if revoked else [source]

    records = AsyncMock(side_effect=source_records)
    monkeypatch.setattr(product_explain, "_source_records", records)
    recording = threading.Event()
    continue_recording = threading.Event()

    def paused_receipt(**kwargs):
        recording.set()
        assert continue_recording.wait(5)

    api.activity.record_tool_call.side_effect = paused_receipt
    call = asyncio.create_task(
        asyncio.to_thread(
            api.client.post,
            "/v1/chat/data/tools/call",
            headers=CHAT_HEADERS,
            json={
                "run_id": "run-a",
                "tool": "knowledge___explain",
                "arguments": {"question": "What changed?"},
                "request_id": "revoked-source",
            },
        )
    )
    try:
        assert await asyncio.to_thread(recording.wait, 5)
        assert not call.done()
        revoked = True
    finally:
        continue_recording.set()
    response = await call
    assert response.status_code == 404, response.text
    assert all(secret not in response.text for secret in ("Revoked source claim", "Revoked source snippet", "private.test/source#L7"))
    assert records.await_count == 2
    assert records.await_args_list[-1].kwargs["lock"] is True
    search.assert_awaited_once()


async def test_chat_paused_generation_revokes_cited_source(api, database, monkeypatch):
    await _paused_chat_generation_revokes_cited_source(api, database, monkeypatch)


async def test_chat_release_and_product_switch(api, bridge, database, monkeypatch):
    from src.agentauth import chat_platform_tools, product_knowledge
    from src.auth.dependencies import get_current_user
    from src.knowledge import product_explain
    from src.products.work_scope import ProjectScopeError
    from src.shared.database import get_db
    from src.shared.database_agent_context import get_agent_context_db
    from tests.agentauth.test_chat_platform_tools import HEADERS as CHAT_HEADERS

    await _paused_chat_generation_revokes_cited_source(api, database, monkeypatch)
    assert api.activity.record_tool_call.call_count == 1
    denied_content = ("Revoked source claim", "Revoked source snippet", "private.test/source#L7", "Foreign Product secret")

    async with database() as db:
        db.add(
            ProjectRun(
                tenant_id="tenant-a",
                run_id="session-b",
                product_id=FOREIGN_PRODUCT,
                project_id="project-b",
                owner_user_id="owner-a",
                relationship_revision=1,
            )
        )
        await db.commit()

    async def select_product(_db, **scope):
        if scope["product_id"] != PRODUCT:
            raise ProjectScopeError("Product not found")
        return SimpleNamespace(product_id=PRODUCT)

    selection = AsyncMock(side_effect=select_product)
    monkeypatch.setattr(chat_platform_tools, "authorize_project_selection", selection)
    launch = api.capabilities.verify_run.return_value
    launch.session_id = "session-b"
    listing = api.client.post("/v1/chat/data/tools/list", headers=CHAT_HEADERS, json={"run_id": "run-a"})
    assert listing.status_code == 200, listing.text
    assert "knowledge___explain" not in [tool["name"] for tool in listing.json()["tools"]]
    denied_chat = api.client.post(
        "/v1/chat/data/tools/call",
        headers=CHAT_HEADERS,
        json={
            "run_id": "run-a",
            "tool": "knowledge___explain",
            "arguments": {"question": "What changed?"},
            "request_id": "switched-product",
        },
    )
    assert denied_chat.status_code == 403
    assert selection.await_args.kwargs["product_id"] == FOREIGN_PRODUCT
    assert all(secret not in denied_chat.text for secret in denied_content)
    assert api.activity.record_tool_call.call_count == 1

    bridge.policy["allowed_tools"].append("knowledge.explain")
    bridge.policy["consented_tools"].append("knowledge.explain")
    bridge.policy["tool_max_cost_usd"]["knowledge.explain"] = "0.01"

    async def authorize(_db, **scope):
        if (scope["tenant_id"], scope["product_id"]) != ("tenant-a", PRODUCT):
            raise HTTPException(404, "Product not found")

    authority = AsyncMock(side_effect=authorize)
    monkeypatch.setattr(product_knowledge, "authorize_product", authority)
    assembler = AsyncMock()
    monkeypatch.setattr(explain_tools, "execute", assembler)
    for principal, product_id in (
        ({"user_id": "owner-a", "tenant_id": "tenant-a", "team_id": "team-a"}, FOREIGN_PRODUCT),
        ({"user_id": "owner-a", "tenant_id": "tenant-b", "team_id": "team-a"}, PRODUCT),
    ):
        response = await bridge.client.post(
            mediator.PATH,
            headers=HEADERS,
            json=packet(
                "explain",
                {"product_id": product_id, "question": "What changed?"},
                principal=principal,
                root_human_id="owner-a",
            ),
        )
        assert response.status_code == 404, response.text
        assert all(secret not in response.text for secret in denied_content)
    assert authority.await_count == 2
    assert not bridge.forwards
    assembler.assert_not_awaited()

    app = FastAPI()
    app.include_router(product_explain.router)
    app.dependency_overrides[get_agent_context_db] = lambda: object()
    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(org_id="tenant-a", user_id="owner-a", account_type="human")
    api_authority = AsyncMock(side_effect=HTTPException(404, "Product not found"))
    monkeypatch.setattr(product_explain, "require_product_access", api_authority)
    with TestClient(app) as host:
        denied_api = host.post(f"/agent-context/products/{FOREIGN_PRODUCT}/explain", json={"question": "What changed?"})
    assert denied_api.status_code == 404
    assert all(secret not in denied_api.text for secret in denied_content)
    assert api_authority.await_args.args[-1] == FOREIGN_PRODUCT
    product_explain.search_knowledge.assert_awaited_once()


async def test_search_billing_accepts_only_the_verified_chat_launch_identity(monkeypatch):
    from src.agentauth.chat_capability import ChatLaunch
    from src.knowledge import search_billing

    ordinary = AsyncMock()
    monkeypatch.setattr(search_billing, "require_ordinary_tool_identity", ordinary)
    launch = ChatLaunch(
        run_id="run-a",
        tenant_id="tenant-a",
        user_id="owner-a",
        team_id="team-a",
        session_id="session-a",
        sandbox_uid="pod-a",
        image_digest="sha256:" + "a" * 64,
        attempt=1,
        credential_epoch=1,
        lease_generation=1,
        grant_id="grant-a",
        grant_epoch=1,
        operations=frozenset({"tools.invoke"}),
        expires_at=2000000000,
    )
    request = SimpleNamespace(state=SimpleNamespace(chat_launch=launch))
    await search_billing.require_search_identity(request, SimpleNamespace(org_id="tenant-a"), "owner-a", "login-a", ())
    ordinary.assert_not_awaited()
    with pytest.raises(HTTPException) as refused:
        await search_billing.require_search_identity(request, SimpleNamespace(org_id="tenant-b"), "owner-a", "login-a", ())
    assert refused.value.status_code == 403


async def test_explain_is_unavailable_when_product_context_disabled(bridge, monkeypatch):
    monkeypatch.delenv("AGENT_CONTEXT_ENABLED", raising=False)
    bridge.policy["allowed_tools"].append("knowledge.explain")
    bridge.policy["consented_tools"].append("knowledge.explain")
    bridge.policy["tool_max_cost_usd"]["knowledge.explain"] = "0.01"
    response = await bridge.client.post(mediator.PATH, json=packet("explain", {"product_id": PRODUCT, "question": "What changed?"}), headers=HEADERS)
    assert response.status_code == 404
    assert not bridge.forwards


@pytest.mark.parametrize(
    "arguments",
    [
        {"question": "What changed?"},
        {"product_id": PRODUCT, "question": ""},
        {"product_id": PRODUCT, "question": "ok", "max_items": 51},
        {"product_id": PRODUCT, "question": "ok", "project": "legacy"},
    ],
)
async def test_explain_rejects_missing_product_and_invalid_bounds(arguments):
    if "product_id" not in arguments:
        with pytest.raises(HTTPException):
            requested_product("explain", arguments)
    else:
        with pytest.raises(HTTPException) as refusal:
            await explain_tools.execute(arguments, PRINCIPAL, None, None)
        assert refusal.value.status_code == 422


@pytest.fixture(autouse=True)
def no_saved_repository_publications(monkeypatch):
    # These clients use synthetic search/guide stores; immutable source reads
    # are exercised through real publications in test_repository_passages.py.
    from src.knowledge import product_explain

    monkeypatch.setattr(product_explain, "_repository_claims", AsyncMock(return_value=[]))
