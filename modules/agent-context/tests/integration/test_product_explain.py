"""SCN-01 through SCN-04: source-backed Product answers over HTTP."""

import asyncio
import json
import os
import sys
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "libs" / "python" / "adp-common" / "src"))
sys.path.insert(0, str(ROOT / "modules" / "L5-services" / "src"))
sys.path.insert(0, str(ROOT / "modules" / "gateway"))

# This test tree has no conftest.py in common with modules/gateway/tests/, whose
# conftest is what normally sets this for gateway's own suite. Importing gateway's
# src.auth.dependencies directly (below) still requires it at import time.
os.environ.setdefault("BG_TOKEN_SECRET_KEY", "test-secret-key-do-not-use-in-production")

get_current_user = import_module("src.auth.dependencies").get_current_user
product_explain = import_module("src.knowledge.product_explain")
get_db = import_module("src.shared.database").get_db
get_agent_context_db = import_module("src.shared.database_agent_context").get_agent_context_db


PRODUCT = "00000000-0000-0000-0000-000000000011"
REPOSITORIES = ["00000000-0000-0000-0000-000000000021", "00000000-0000-0000-0000-000000000022"]


@pytest.fixture(autouse=True)
def configured_product(monkeypatch):
    monkeypatch.setattr(product_explain, "_repository_claims", AsyncMock(return_value=[]))
    monkeypatch.setattr(product_explain.capability_configuration, "load", AsyncMock(return_value=(1, SimpleNamespace(
        capabilities=SimpleNamespace(search=True), limits=SimpleNamespace(model_tokens=8192),
    ))))


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_excerpt", ["", "\n\nCurrent cited source (README.md):\n```\nraw source details\n```"])
async def test_multi_source_answer_api(monkeypatch, legacy_excerpt):
    app = FastAPI()
    app.include_router(product_explain.router)
    actor = SimpleNamespace(account_type="human", org_id="tenant-one")
    gateway_db = SimpleNamespace()

    class Records:
        async def execute(self, query, params):
            assert params["tenant"] == "tenant-one" and params["product"] == PRODUCT
            assert set(params["assets"]) == set(REPOSITORIES)
            return SimpleNamespace(mappings=lambda: [
                {"asset_id": asset, "source_revision": "native-" + str(index),
                 "native_ref": {"native_revision": "native-" + str(index)},
                 "kind": "entity", "payload": {"type": "symbol", "kind": "function", "name": fact,
                 "file": "app.py" if index == 0 else "app.ts"},
                 "evidence_refs": [{"start": 2, "end": 18, "version_id": "v1"}],
                 "coverage": {"status": "complete"}, "product_source": None, "binding_generation": 1,
                 "record_id": "record-" + str(index)}
                for index, (asset, fact) in enumerate(zip(REPOSITORIES, ["serve", "render"]))
            ])

    app.dependency_overrides[get_current_user] = lambda: actor
    app.dependency_overrides[get_db] = lambda: gateway_db
    app.dependency_overrides[get_agent_context_db] = Records
    access = AsyncMock()
    monkeypatch.setattr(product_explain, "require_product_access", access)

    async def search(body, context_db, gateway, current_actor, request):
        assert body.scope == "product" and body.product_id == PRODUCT and body.query == "How is the app built?"
        assert gateway is gateway_db and current_actor is actor
        return SimpleNamespace(items=[SimpleNamespace(asset=SimpleNamespace(id=asset)) for asset in REPOSITORIES])

    monkeypatch.setattr(product_explain, "search_knowledge", search)
    monkeypatch.setattr(product_explain, "read_guides", AsyncMock(return_value=[{
        "source_id": "doc-one", "analyzed_revision": "guide-v2", "sections": [
            {"body": "Setup documents the architecture" + legacy_excerpt, "citations": [{"start": 0, "end": 32, "version_id": "v2"}],
             "coverage": {"status": "complete"}}
        ],
    }]))
    monkeypatch.setattr(product_explain, "_service_claims", AsyncMock(return_value=[{
        "text": "L5 confirmed the release", "source_id": "contribution-one", "kind": "service",
        "native_revision": "result-3", "analyzed_revision": "result-3",
        "evidence": [{"record_key": "l5-key", "start": 0, "end": 24}], "coverage": {"status": "complete"},
    }]))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/agent-context/products/{PRODUCT}/explain", json={"question": "How is the app built?"})

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    claims = response.json()["sections"][0]["claims"]
    assert {claim["text"] for claim in claims} == {
        "function serve is defined in app.py", "function render is defined in app.ts",
        "Setup documents the architecture", "L5 confirmed the release",
    }
    assert {claim["kind"] for claim in claims} == {"repository", "guide", "service"}
    assert {claim["native_revision"] for claim in claims} == {"native-0", "native-1", "guide-v2", "result-3"}
    assert all(claim["evidence"] for claim in claims)
    assert response.json()["coverage"] == {"status": "complete", "missing_sources": [], "unavailable_services": []}
    assert access.await_count == 2


@pytest.mark.asyncio
async def test_qualified_source_filter_keeps_bound_repository(monkeypatch):
    body = product_explain.ExplainRequest(question="What does this repository do?", source_filters=["binding-one"])
    entry = {"text": "function serve", "source_id": "binding-one", "kind": "repository",
             "native_revision": "1", "analyzed_revision": "1", "evidence": [{"start": 0, "end": 8}], "coverage": {}}
    records = AsyncMock(return_value=[entry])
    guides = AsyncMock(return_value=[])
    services = AsyncMock(return_value=[])
    monkeypatch.setattr(product_explain, "_source_records", records)
    monkeypatch.setattr(product_explain, "read_guides", guides)
    monkeypatch.setattr(product_explain, "_service_claims", services)
    search = SimpleNamespace(items=[SimpleNamespace(asset=SimpleNamespace(id=REPOSITORIES[0]))])
    claims, coverage = await product_explain._collect_claims(body, object(), object(), SimpleNamespace(org_id="tenant-one"), PRODUCT, search)
    assert claims == [entry]
    assert coverage == [{"source_id": "binding-one", "kind": "repository", "coverage": {}}]
    assert records.await_args.kwargs == {"lock": False}
    assert records.await_args.args[-1] == [REPOSITORIES[0]]


@pytest.mark.asyncio
async def test_revoked_source_binding_is_not_a_citable_record(monkeypatch):
    binding = {"binding_id": "binding-one"}
    row = {"asset_id": REPOSITORIES[0], "source_revision": "2", "record_id": "record-one",
           "kind": "entity", "native_ref": {"native_revision": "2"},
           "payload": {"type": "symbol", "kind": "function", "name": "serve", "file": "app.py"},
           "evidence_refs": [{"version_id": "revision-two", "start": 0, "end": 5}],
           "coverage": {}, "product_source": binding, "binding_generation": 2}

    class Records:
        async def execute(self, query, parameters):
            assert "p.tenant_id=:tenant AND p.product_id=:product" in str(query)
            assert "asset.status IN ('complete','partial')" in str(query)
            assert "FOR SHARE OF p, asset" in str(query)
            assert parameters == {"tenant": "tenant-one", "product": PRODUCT, "assets": [REPOSITORIES[0]]}
            return SimpleNamespace(mappings=lambda: [row])

    grant = AsyncMock(side_effect=HTTPException(409, "Binding revoked"))
    monkeypatch.setattr(product_explain, "current_grant", grant)
    claims = await product_explain._source_records(
        Records(), object(), SimpleNamespace(org_id="tenant-one"), PRODUCT, [REPOSITORIES[0]], lock=True,
    )
    assert claims == []
    assert grant.await_args.kwargs["lock"] is True


@pytest.mark.parametrize("revoked", ["entry", "guide", "service", "membership"])
@pytest.mark.asyncio
async def test_revocation_during_answer_and_cache_isolation(monkeypatch, revoked):
    app = FastAPI()
    app.include_router(product_explain.router)
    actor = SimpleNamespace(account_type="human", org_id="tenant-one")
    gateway_db = object()
    app.dependency_overrides[get_current_user] = lambda: actor
    app.dependency_overrides[get_db] = lambda: gateway_db
    app.dependency_overrides[get_agent_context_db] = lambda: object()
    state = {"access": 0, "reads": 0}

    async def access(db, caller, product_id, *, lock):
        state["access"] += 1
        if product_id != PRODUCT or caller.org_id != "tenant-one" or (revoked == "membership" and state["access"] == 2):
            raise HTTPException(404, "Product not found")
        assert db is gateway_db and lock

    async def search(body, context_db, db, caller, request):
        assert caller is actor and db is gateway_db and body.product_id == PRODUCT
        return SimpleNamespace(items=[SimpleNamespace(asset=SimpleNamespace(id=REPOSITORIES[0]))])

    evidence = [{"start": 0, "end": 10, "version_id": "fixture-revision"}]
    entry = {"text": "Named function", "source_id": REPOSITORIES[0], "kind": "repository",
             "native_revision": "one", "analyzed_revision": "one", "evidence": evidence, "coverage": {}}
    guide = {"source_id": "doc-one", "analyzed_revision": "one", "sections": [
        {"body": "Documented behavior", "citations": evidence, "coverage": {}}]}
    service = {"text": "Admitted result", "source_id": "contribution-one", "kind": "service",
               "native_revision": "one", "analyzed_revision": "one", "evidence": evidence, "coverage": {}}

    async def records(context_db, db, caller, product_id, asset_ids, *, lock):
        state["reads"] += 1
        assert asset_ids == [REPOSITORIES[0]]
        return [] if revoked == "entry" and lock else [entry]

    async def guides(context_db, db, caller, product_id, *, lock):
        return [] if revoked == "guide" and lock else [guide]

    async def services(db, caller, product_id, *, lock):
        return [] if revoked == "service" and lock else [service]

    monkeypatch.setattr(product_explain, "require_product_access", access)
    monkeypatch.setattr(product_explain, "search_knowledge", search)
    monkeypatch.setattr(product_explain, "_source_records", records)
    monkeypatch.setattr(product_explain, "read_guides", guides)
    monkeypatch.setattr(product_explain, "_service_claims", services)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/agent-context/products/{PRODUCT}/explain", json={"question": "What changed?"})
        assert response.status_code == 404
        assert "Named function" not in response.text and "Admitted result" not in response.text
        assert state["access"] == 2
        actor.org_id = "tenant-two"
        response = await client.post(f"/agent-context/products/{PRODUCT}/explain", json={"question": "What changed?"})
        assert response.status_code == 404 and "Named function" not in response.text
    assert state["reads"] <= 2


@pytest.mark.asyncio
async def test_cross_product_and_role_cannot_reuse_evidence(monkeypatch):
    app = FastAPI()
    app.include_router(product_explain.router)
    actor = SimpleNamespace(account_type="service", org_id="tenant-one")
    app.dependency_overrides[get_current_user] = lambda: actor
    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[get_agent_context_db] = lambda: object()
    access = AsyncMock(side_effect=HTTPException(404, "Product not found"))
    search = AsyncMock()
    monkeypatch.setattr(product_explain, "require_product_access", access)
    monkeypatch.setattr(product_explain, "search_knowledge", search)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/agent-context/products/{PRODUCT}/explain", json={"question": "Private fact?"})
        assert response.status_code == 404
        actor.account_type = "human"
        response = await client.post(
            "/agent-context/products/00000000-0000-0000-0000-000000000012/explain", json={"question": "Private fact?"}
        )
        assert response.status_code == 404
    assert access.await_count == 1
    search.assert_not_awaited()


def conflict_app(monkeypatch):
    app = FastAPI()
    app.include_router(product_explain.router)
    actor = SimpleNamespace(account_type="human", org_id="tenant-one")
    app.dependency_overrides[get_current_user] = lambda: actor
    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[get_agent_context_db] = lambda: object()
    monkeypatch.setattr(product_explain, "require_product_access", AsyncMock())

    async def search(body, context_db, gateway_db, caller, request):
        assert body.product_id == PRODUCT and caller is actor
        return SimpleNamespace(items=[SimpleNamespace(asset=SimpleNamespace(id=REPOSITORIES[0]))])

    evidence = [{"bucket": "fixture", "version_id": "v2", "start": 1, "end": 8}]
    stale = {"text": "Earlier fact", "source_id": REPOSITORIES[0], "kind": "repository",
             "native_revision": "1", "analyzed_revision": "2", "evidence": evidence, "coverage": {}}
    current = {**stale, "text": "Current fact", "native_revision": "2"}
    service = {"text": "Admitted result", "source_id": "contribution-one", "kind": "service",
               "native_revision": "3", "analyzed_revision": "3", "evidence": evidence, "coverage": {},
               "service_status": "unavailable", "conflicting_revisions": ["4"]}
    guide = {"source_id": "doc-one", "analyzed_revision": "2", "sections": [
        {"record_id": "item-one", "body": "Documented fact", "citations": evidence, "coverage": {}}]}
    monkeypatch.setattr(product_explain, "search_knowledge", search)
    monkeypatch.setattr(product_explain, "_source_records", AsyncMock(return_value=[stale, current]))
    monkeypatch.setattr(product_explain, "read_guides", AsyncMock(return_value=[guide]))
    monkeypatch.setattr(product_explain, "_service_claims", AsyncMock(return_value=[service]))
    monkeypatch.setattr(product_explain.understanding_corrections, "read", AsyncMock(return_value={
        "corrections": [{"record_revision": 2}], "revision": 2,
        "effective": {"body": "Corrected fact"}, "conflicting_inference": True,
    }))
    return app


@pytest.mark.asyncio
async def test_conflicts_missing_provider_and_citation_validation(monkeypatch):
    app = conflict_app(monkeypatch)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/agent-context/products/{PRODUCT}/explain", json={
            "question": "What changed?", "freshness_policy": "include_stale",
        })
        assert response.status_code == 200, response.text
        answer = response.json()
        assert {claim["text"] for claim in answer["sections"][0]["claims"]} == {
            "Earlier fact", "Current fact", "Documented fact", "Admitted result",
        }
        assert answer["mixed_revisions"] == [
            {"source_id": REPOSITORIES[0], "revisions": ["1", "2"]},
            {"source_id": "contribution-one", "revisions": ["3", "4"]},
        ]
        assert answer["coverage"]["status"] == "partial"
        assert answer["coverage"]["unavailable_services"] == ["contribution-one"]
        assert answer["corrections"] == [{"source_id": "doc-one", "entries": [
            {"revision": 2, "effective": {"body": "Corrected fact"}, "conflicting_inference": True},
        ]}]
        response = await client.post(f"/agent-context/products/{PRODUCT}/explain", json={"question": "What changed?"})
        assert response.status_code == 200
        assert "Earlier fact" not in [claim["text"] for claim in response.json()["sections"][0]["claims"]]
        assert response.json()["coverage"]["status"] == "partial"


@pytest.mark.parametrize("fabrication", [
    {"text": "Invented fact", "citation_ids": ["outside-admitted-set"]},
    {"text": "Invented fact", "citation_ids": ["admitted-id"]},
    {"text": "Invented fact", "citation_ids": []},
    {"text": ["invalid"], "citation_ids": ["outside-admitted-set"]},
])
@pytest.mark.asyncio
async def test_reject_generated_unsupported_claim(monkeypatch, fabrication):
    app = conflict_app(monkeypatch)
    def forge(admitted):
        if fabrication["citation_ids"] == ["admitted-id"]:
            return [{**fabrication, "citation_ids": [admitted[0]["citation_id"]]}]
        return [fabrication]

    monkeypatch.setattr(product_explain, "format_claims", forge)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/agent-context/products/{PRODUCT}/explain", json={"question": "What changed?"})
    assert response.status_code == 503
    assert "Invented fact" not in response.text


@pytest.mark.parametrize("body", [
    {"max_items": 0}, {"max_items": 51}, {"max_tokens": 0}, {"max_tokens": 16001},
    {"source_filters": ["a" * 129]}, {"source_filters": ["valid"] * 51},
])
@pytest.mark.asyncio
async def test_explain_invalid_bounds(monkeypatch, body):
    app = conflict_app(monkeypatch)
    access = product_explain.require_product_access
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/agent-context/products/{PRODUCT}/explain", json={"question": "Why?", **body})
    assert response.status_code == 422
    access.assert_not_awaited()


@pytest.mark.asyncio
async def test_bounds_billing_and_legacy_compatibility(monkeypatch):
    from src.knowledge import routes
    from src.knowledge.search import KnowledgeSearchRequest

    app = conflict_app(monkeypatch)
    assert any(route.path == "/agent-context/assets/search" for route in routes._router.routes)
    assert any(route.path == "/agent-context/products/{product_id}/explain" for route in routes._router.routes)
    assert KnowledgeSearchRequest(query="personal lookup").scope == "personal"
    assert KnowledgeSearchRequest(query="personal lookup").product_id is None
    original_search = product_explain.search_knowledge
    billed = AsyncMock(wraps=original_search)
    monkeypatch.setattr(product_explain, "search_knowledge", billed)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/agent-context/products/{PRODUCT}/explain", json={
            "question": "Why?", "max_items": 1, "max_tokens": 16000,
        })
        assert response.status_code == 200, response.text
        answer = response.json()
        assert len(answer["sections"][0]["claims"]) == 1
        assert answer["truncation"]["truncated"] is True
        assert answer["truncation"]["omitted_at_least"]["items"] == 1
        assert answer["truncation"]["effective_max_tokens"] == 8192
        assert answer["coverage"]["status"] == "partial"
        assert answer["truncation"]["accounting"] == "claim_json_utf8_bytes_upper_bound"
        assert sum(len(json.dumps(claim, sort_keys=True, ensure_ascii=False).encode("utf-8"))
                   for claim in answer["sections"][0]["claims"]) <= 8192
        response = await client.post(f"/agent-context/products/{PRODUCT}/explain", json={
            "question": "Why?", "max_items": 50, "max_tokens": 700,
        })
        assert response.status_code == 200
        answer = response.json()
        assert answer["sections"][0]["claims"]
        assert answer["truncation"]["omitted_at_least"]["tokens"] >= 1
        assert sum(len(json.dumps(claim, sort_keys=True, ensure_ascii=False).encode("utf-8"))
                   for claim in answer["sections"][0]["claims"]) <= 700
        response = await client.post(f"/agent-context/products/{PRODUCT}/explain", json={
            "question": "Why?", "max_tokens": 120,
        })
        assert response.status_code == 200
        answer = response.json()
        assert answer["sections"][0]["claims"] == []
        assert answer["truncation"]["omitted_at_least"]["tokens"] >= 1
        assert answer["truncation"]["truncated"] is True
        assert answer["coverage"]["status"] == "partial"
    assert billed.await_count == 3
    assert all(call.args[0].scope == "product" for call in billed.await_args_list)


@pytest.mark.asyncio
async def test_required_search_capability_unavailable(monkeypatch):
    app = conflict_app(monkeypatch)
    monkeypatch.setattr(product_explain.capability_configuration, "load", AsyncMock(return_value=(1, SimpleNamespace(
        capabilities=SimpleNamespace(search=False), limits=SimpleNamespace(model_tokens=8192),
    ))))
    search = AsyncMock()
    monkeypatch.setattr(product_explain, "search_knowledge", search)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/agent-context/products/{PRODUCT}/explain", json={"question": "Why?"})
    assert response.status_code == 503
    search.assert_not_awaited()


@pytest.mark.asyncio
async def test_service_read_uses_admitted_publication(monkeypatch):
    from src.knowledge import understanding_l5_reads

    class Publications:
        async def execute(self, query, parameters):
            assert "tenant_id=:tenant" in str(query) and "payload->'scope'->>'product_id'=:product" in str(query)
            assert parameters == {"tenant": "tenant-one", "product": PRODUCT}
            return [SimpleNamespace(publication_id="contribution-one")]

    async def comparison(db, actor, product_id, contribution_id, *, publication_reader):
        assert product_id == PRODUCT and actor.org_id == "tenant-one" and contribution_id == "contribution-one"
        assert callable(publication_reader)
        return {
            "contribution_id": contribution_id, "detail_status": "unavailable", "entries": [{
                "native_revision": "3", "publication": {
                    "summary": {"finding_count": 2}, "evidence_refs": [{"record_key": "receipt", "start": 0, "end": 12}],
                    "coverage": {"status": "complete"},
                },
            }, {"native_revision": "4", "service": {"summary": {"finding_count": 1}}}],
        }

    monkeypatch.setattr(understanding_l5_reads, "read_comparison", comparison)
    claims = await product_explain._service_claims(Publications(), SimpleNamespace(org_id="tenant-one"), PRODUCT)
    assert claims == [{
        "text": '{"finding_count": 2}', "source_id": "contribution-one", "kind": "service",
        "native_revision": "3", "analyzed_revision": "3",
        "evidence": [{"record_key": "receipt", "start": 0, "end": 12}], "coverage": {"status": "complete"},
        "service_status": "unavailable", "conflicting_revisions": ["4"],
    }]


def service_answer_app(monkeypatch, *, entries, comparison_hook=None):
    from src import l5_consumer_authority
    from src.knowledge import understanding_l5_reads

    app = FastAPI()
    app.include_router(product_explain.router)
    actor = SimpleNamespace(account_type="human", org_id="tenant-one")
    state = {"reads": [], "revoked": set()}

    class Publications:
        async def execute(self, query, parameters):
            return [SimpleNamespace(publication_id=identifier) for identifier in entries]

    async def comparison(db, caller, product_id, contribution_id, *, publication_reader):
        state["reads"].append(contribution_id)
        if comparison_hook:
            await comparison_hook(state, contribution_id)
        if contribution_id in state["revoked"]:
            raise HTTPException(404)
        return {"contribution_id": contribution_id, "detail_status": "available", "entries": entries[contribution_id]}

    async def authority(db, caller, **kwargs):
        if kwargs["contribution_id"] in state["revoked"]:
            raise HTTPException(404)
        return SimpleNamespace(product_id=PRODUCT), object()

    app.dependency_overrides[get_current_user] = lambda: actor
    app.dependency_overrides[get_db] = Publications
    app.dependency_overrides[get_agent_context_db] = object
    monkeypatch.setattr(product_explain, "require_product_access", AsyncMock())
    monkeypatch.setattr(product_explain, "search_knowledge", AsyncMock(return_value=SimpleNamespace(items=[])))
    monkeypatch.setattr(product_explain, "_source_records", AsyncMock(return_value=[]))
    monkeypatch.setattr(product_explain, "read_guides", AsyncMock(return_value=[]))
    monkeypatch.setattr(understanding_l5_reads, "read_comparison", comparison)
    monkeypatch.setattr(l5_consumer_authority, "current", authority)
    return app, state


def service_entry(summary="Protected contribution A", coverage=None):
    return {"native_revision": "3", "publication": {
        "summary": summary, "evidence_refs": [{"record_key": "receipt", "start": 0, "end": len(summary)}],
        "coverage": coverage if coverage is not None else {"status": "complete"},
    }}


@pytest.mark.asyncio
async def test_contribution_revoked_while_last_comparison_is_pending(monkeypatch):
    last_reader = asyncio.Event()
    revoked = asyncio.Event()

    async def block_last_reader(state, contribution_id):
        if state["reads"] == ["contribution-a", "contribution-b"] * 2:
            last_reader.set()
            await revoked.wait()

    app, state = service_answer_app(monkeypatch, entries={
        "contribution-a": [service_entry()], "contribution-b": [service_entry("Contribution B")],
    }, comparison_hook=block_last_reader)

    async def revoke_first():
        await last_reader.wait()
        state["revoked"].add("contribution-a")
        revoked.set()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        async with asyncio.timeout(10):
            response, _ = await asyncio.gather(
                client.post(f"/agent-context/products/{PRODUCT}/explain", json={"question": "What changed?"}), revoke_first(),
            )
    assert response.status_code == 404
    assert "Protected contribution A" not in response.text and "receipt" not in response.text


@pytest.mark.asyncio
async def test_service_freshness_requires_explicit_stale_policy(monkeypatch):
    app, _ = service_answer_app(monkeypatch, entries={"contribution-a": [
        service_entry(), {"native_revision": "4", "service": {"summary": {"finding_count": 1}}},
    ]})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for policy in ("current", "include_stale"):
            response = await client.post(f"/agent-context/products/{PRODUCT}/explain", json={
                "question": "What changed?", "freshness_policy": policy,
            })
            assert response.status_code == 200, response.text
            answer = response.json()
            assert answer["mixed_revisions"] == [{"source_id": "contribution-a", "revisions": ["3", "4"]}]
            claims = answer["sections"][0]["claims"]
            if policy == "current":
                assert claims == []
            else:
                assert len(claims) == 1 and claims[0]["text"] == "Protected contribution A"
                assert claims[0]["analyzed_revision"] == "3"


@pytest.mark.asyncio
@pytest.mark.parametrize("partial_kind", ["repository", "service", "guide"])
@pytest.mark.parametrize("native_coverage", [False, True])
async def test_all_source_kinds_do_not_hide_reader_omissions(monkeypatch, partial_kind, native_coverage):
    coverage = {"status": "partial", "omitted_items": 7, "truncated": True}
    if native_coverage:
        coverage = {"native": coverage}
    app, _ = service_answer_app(monkeypatch, entries={
        "contribution-a": [service_entry(coverage=coverage if partial_kind == "service" else None)],
    })
    evidence = [{"start": 0, "end": 10, "version_id": "fixture-revision"}]
    monkeypatch.setattr(product_explain, "_source_records", AsyncMock(return_value=[{
        "text": "Repository fact", "source_id": REPOSITORIES[0], "kind": "repository", "native_revision": "one",
        "analyzed_revision": "one", "evidence": evidence, "coverage": coverage if partial_kind == "repository" else {"status": "complete"},
    }]))
    monkeypatch.setattr(product_explain, "read_guides", AsyncMock(return_value=[{
        "source_id": "doc-one", "analyzed_revision": "one", "coverage": coverage if partial_kind == "guide" else {"status": "complete"},
        "sections": [{"body": "Documented fact", "citations": evidence, "coverage": {"status": "complete"}}],
    }]))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(f"/agent-context/products/{PRODUCT}/explain", json={"question": "What changed?"})
    assert response.status_code == 200, response.text
    answer = response.json()
    assert {claim["kind"] for claim in answer["sections"][0]["claims"]} == {"repository", "guide", "service"}
    assert answer["coverage"]["status"] == "partial"
    assert answer["coverage"]["partial_sources"] == [{
        "source_id": {"repository": REPOSITORIES[0], "service": "contribution-a", "guide": "doc-one"}[partial_kind],
        "kind": partial_kind, "coverage": coverage,
    }]


def test_question_relevance_precedes_unrelated_guide_under_output_bound():
    base = {"source_id": "one", "kind": "guide", "native_revision": "r", "analyzed_revision": "r", "evidence": [{"version_id": "v"}], "coverage": {}}
    unrelated = {**base, "text": "The package initializer exposes development metadata."}
    relevant = {**base, "text": "Mastery uses completed practice and readiness; learner progress is saved locally."}
    body = product_explain.ExplainRequest(question="How does progress determine mastery?", max_items=1)
    chosen, bounds = product_explain._bound_claims([unrelated, relevant], body, 8000)
    assert chosen == [relevant]
    assert bounds["truncated"]


def test_guide_heading_selects_calculation_and_persistence_before_raw_excerpts():
    base = {"source_id": "coach", "kind": "guide", "native_revision": "r", "analyzed_revision": "r", "evidence": [{"version_id": "v"}], "coverage": {}}
    calculation = {**base, "_retrieval_title": "Mastery and Readiness Calculation",
                   "text": "Concept mastered: correct answers on two distinct calendar days. Domain mastery is the average concept score."}
    persistence = {**base, "_retrieval_title": "Progress Model",
                   "text": "Progress is saved to localStorage and optionally to a connected JSON file."}
    raw = {**base, "kind": "indexed_passage", "text": "Learner progress and readiness. app/build.py builds dist/coach.html."}
    other = {**base, "source_id": "a-research", "text": "Twenty-five years of progress. Learner experience and instructional guidance."}
    body = product_explain.ExplainRequest(question="How does learner progress become mastery and readiness, and where is it saved?", max_items=3)
    chosen, _ = product_explain._bound_claims([raw, other, persistence, calculation], body, 8192)
    # Selection still excludes the raw match; passages from the same guide
    # retain their original source order in the fair source slots.
    assert [claim["text"] for claim in chosen] == [persistence["text"], other["text"], calculation["text"]]
    assert all("_retrieval_title" not in claim for claim in chosen)
    assert chosen[2]["evidence"] == calculation["evidence"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_available", [True, False])
async def test_search_guard_preserved_while_current_stored_evidence_remains_readable(monkeypatch, stored_available):
    actor = SimpleNamespace(org_id="tenant-one")
    access = AsyncMock()
    search = AsyncMock(side_effect=product_explain.SearchBudgetUnavailable())
    claim = {"source_id": "one", "kind": "guide", "native_revision": "r", "analyzed_revision": "r",
             "text": "The worker publishes repository knowledge for retrieval.", "evidence": [{"version_id": "v"}], "coverage": {}}
    collect = AsyncMock(return_value=([claim] if stored_available else [], []))
    monkeypatch.setattr(product_explain, "require_product_access", access)
    monkeypatch.setattr(product_explain, "search_knowledge", search)
    monkeypatch.setattr(product_explain, "_collect_claims", collect)
    body = product_explain.ExplainRequest(question="How is repository knowledge published?")
    if not stored_available:
        with pytest.raises(product_explain.SearchBudgetUnavailable):
            await product_explain.assemble_answer(body, object(), object(), actor, PRODUCT, object())
    else:
        response = await product_explain.assemble_answer(body, object(), object(), actor, PRODUCT, object())
        assert response["sections"][0]["claims"][0]["text"] == claim["text"]
        assert response["coverage"]["status"] == "partial"
        assert "indexed_search" in response["coverage"]["missing_sources"]
        assert response["retrieval"]["status"] == "saved_evidence_only"
        assert "may not answer" in response["retrieval"]["message"]
        assert response["freshness"]["basis"] == "indexed_revision_not_branch_head"
        assert response["freshness"]["sources"] == [{"source_id": "one", "analyzed_revision": "r"}]
        assert collect.await_args.kwargs == {"lock": True, "repository_snapshot": {"claims": [], "coverage": []}}
        assert access.await_count == 2
    assert search.await_count == 1


def test_specific_repository_workflow_beats_long_generic_pipeline():
    base = {"source_id": "one", "kind": "guide", "native_revision": "r", "analyzed_revision": "r", "evidence": [{"version_id": "v"}], "coverage": {}}
    overview = {**base, "_retrieval_title": "Source Ingestion Pipeline",
                "text": "A repository becomes Product knowledge. " + "The legacy pipeline uses global indexes and shared storage. " * 60}
    product = {**base, "_retrieval_title": "Product-Scoped Registered Repo Ingestion",
               "text": "The registered worker validates the source revision and publishes search embeddings, structure and guides."}
    background = [{**base, "text": f"Product knowledge {index} describes platform services and deployment."} for index in range(6)]
    body = product_explain.ExplainRequest(question="How does a connected repository become searchable Product Knowledge?", max_items=1)
    chosen, _ = product_explain._bound_claims([overview, *background, product], body, 8192)
    assert chosen[0]["text"] == product["text"]


def test_action_inflections_find_access_workflow_without_rewriting_evidence():
    base = {"source_id": "one", "kind": "guide", "native_revision": "r", "analyzed_revision": "r", "evidence": [{"version_id": "v"}], "coverage": {}}
    overview = {**base, "text": "Clients use the platform to manage Product data and inspect current service state."}
    access = {**base, "_retrieval_title": "ACL Enforcement and Retrieval",
              "text": "The reader verifies caller membership before it loads the retained publication."}
    body = product_explain.ExplainRequest(question="How do clients retrieve Product data and enforce access?", max_items=1)
    chosen, _ = product_explain._bound_claims([overview, access], body, 8192)
    assert chosen == [{key: value for key, value in access.items() if key != "_retrieval_title"}]


def test_workflow_subject_beats_unrelated_test_headings():
    base = {"source_id": "repository", "kind": "guide", "native_revision": "r", "analyzed_revision": "r",
            "evidence": [{"version_id": "v", "start": 0, "end": 90}], "coverage": {}}
    implementation = {**base, "text": "Guide generation uses publish_guide in guide_adapters.py with frozen source citations."}
    relevant_tests = {**base, "_retrieval_title": "Representative Tests",
                      "text": "Guide generation tests assert snapshot identity and citation freshness in test_product_guides.py."}
    unrelated_tests = {**base, "_retrieval_title": "Representative Tests",
                      "text": "Task submission tests cover retries. Change the accepted plan tests when task behavior changes."}
    body = product_explain.ExplainRequest(question="Where would I change guide generation and which tests cover it?", max_items=2)
    chosen, _ = product_explain._bound_claims([implementation, unrelated_tests, relevant_tests], body, 8192)
    assert [claim["text"] for claim in chosen] == [implementation["text"], relevant_tests["text"]]
    assert all(claim["evidence"] == base["evidence"] for claim in chosen)


def test_compound_question_keeps_retrieval_alongside_ingestion():
    base = {"source_id": "repository", "kind": "guide", "native_revision": "r", "analyzed_revision": "r",
            "evidence": [{"version_id": "v", "start": 0, "end": 90}], "coverage": {}}
    ingestion = {**base, "_retrieval_title": "Ingestion and guide generation",
                 "text": "Repository ingestion clones the pinned source and runs guide generation."}
    duplicate = {**base, "_retrieval_title": "Guide generation",
                 "text": "Guide generation consumes the repository ingestion snapshot."}
    retrieval = {**base, "_retrieval_title": "Retrieval",
                 "text": "Retrieval selects current citations through the Gateway and scoped vector search through the Door."}
    body = product_explain.ExplainRequest(question="How does repository ingestion become guide generation and retrieval?", max_items=2)
    chosen, _ = product_explain._bound_claims([ingestion, duplicate, retrieval], body, 8192)
    assert [claim["text"] for claim in chosen] == [ingestion["text"], retrieval["text"]]


def test_guide_selection_survives_arrival_of_structural_records():
    base = {"source_id": "repository", "kind": "guide", "native_revision": "r", "analyzed_revision": "r",
            "evidence": [{"version_id": "v", "start": 0, "end": 90}], "coverage": {}}
    guides = [{**base, "text": "Repository ingestion converts registered sources into searchable Product Knowledge."},
              {**base, "text": "Product search retrieves current indexed artifacts with scoped authority."},
              {**base, "text": "The legacy global repository path has different storage."}]
    raw = [{**base, "kind": "repository", "text": f"Source file modules/product/entry_{index}.py"} for index in range(1000)]
    body = product_explain.ExplainRequest(question="How does a repository become searchable Product Knowledge?", max_items=2)
    expected, _ = product_explain._bound_claims(guides, body, 8192)
    selected, _ = product_explain._bound_claims(raw + guides, body, 8192)
    assert selected == expected
    assert [claim["text"] for claim in selected] == [guide["text"] for guide in guides[:2]]
    body = product_explain.ExplainRequest(question="Where is entry_917?", max_items=1)
    selected, _ = product_explain._bound_claims(raw + guides, body, 8192)
    assert selected == [raw[917]]


@pytest.mark.parametrize("background_count", [0, 1001])
@pytest.mark.parametrize("question", ["Explain repository ingestion, guide generation and retrieval",
                                     "Explain repository ingestion, guide generation, and retrieval"])
def test_enumerated_workflow_reserves_space_for_each_subject_and_its_citations(background_count, question):
    base = {"source_id": "repository", "kind": "guide", "native_revision": "r", "analyzed_revision": "r",
            "evidence": [{"version_id": "immutable-v1", "start": 0, "end": 90}], "coverage": {}}
    ingest = {**base, "_retrieval_title": "Repository ingest", "text": "Repository ingestion clones the pinned source."}
    detailed = {**base, "_retrieval_title": "Guide generation",
                "text": "Guide generation plans guide generation and validates the frozen snapshot.",
                "evidence": [{**base["evidence"][0], "object_key": "immutable/" + "x" * 400}]}
    compact = {**base, "_retrieval_title": "Guide generation", "text": "Guide generation publishes cited sections."}
    retrieve = {**base, "_retrieval_title": "Retrieval", "text": "Retrieval reads current publications under caller authority."}
    guides = product_explain._cite([ingest, detailed, compact, retrieve])
    raw = [{**base, "kind": "repository", "text": f"Source file module_{index}.py"} for index in range(background_count)]
    expected = [{k: v for k, v in claim.items() if not k.startswith("_retrieval_")} for claim in [ingest, compact, retrieve]]
    budget = sum(len(json.dumps(claim, ensure_ascii=False, sort_keys=True).encode()) for claim in expected)
    body = product_explain.ExplainRequest(question=question, max_items=3, max_tokens=budget)
    selected, bounds = product_explain._bound_claims(raw + guides, body, budget)
    assert selected == expected
    assert selected[1]["evidence"] == compact["evidence"]
    assert bounds["accounting"] == "claim_json_utf8_bytes_upper_bound"
    assert bounds["effective_max_tokens"] == budget
    assert sum(len(json.dumps(claim, ensure_ascii=False, sort_keys=True).encode()) for claim in selected) <= budget


def test_compound_planning_requires_evidence_for_every_subject_and_retains_source_fairness():
    base = {"source_id": "one", "kind": "guide", "native_revision": "r", "analyzed_revision": "r",
            "evidence": [{"version_id": "v"}], "coverage": {}}
    claims = [{**base, "text": "Ingestion clones code."}, {**base, "text": "Generation publishes guides."},
              {**base, "text": "Retrieval reads guides."}]
    body = product_explain.ExplainRequest(question="Explain ingestion, generation and an unsupported_zebra")
    assert product_explain._compound_claims(claims, body, 8192) == []
    body = product_explain.ExplainRequest(question="Explain ingestion, generation and retrieval")
    assert product_explain._compound_claims(claims + [{**claims[0], "source_id": "two"}], body, 8192) == []
    assert product_explain._compound_claims(claims, body, 1) == []


def test_test_evidence_without_test_heading_does_not_replace_runtime_explanation():
    base = {"source_id": "one", "kind": "guide", "native_revision": "r", "analyzed_revision": "r",
            "evidence": [{"version_id": "v"}], "coverage": {}}
    runtime = {**base, "_retrieval_title": "Retrieval", "text": "Retrieval reads the scoped search index under current authority."}
    test = {**base, "_retrieval_title": "ACL isolation rules", "_retrieval_is_test": True,
            "text": "Retrieval checks retrieval coverage and retrieval boundaries against fixture assertions."}
    body = product_explain.ExplainRequest(question="Explain retrieval", max_items=1)
    selected, _ = product_explain._bound_claims([test, runtime], body, 8192)
    assert selected[0]["text"] == runtime["text"]
    assert not any(key.startswith("_retrieval_") for key in selected[0])


@pytest.mark.parametrize("maximum", [8192, 450])
def test_target_statement_cannot_outlive_its_document_qualification(maximum):
    base = {"source_id": "one", "kind": "guide", "native_revision": "r", "analyzed_revision": "r",
            "evidence": [{"version_id": "v"}], "coverage": {}}
    qualifier = {**base, "text": "This document describes a target. Declarative agents are not implemented."}
    target = {**base, "text": "Agents declare permissions in agent.yaml.", "_retrieval_context": qualifier["text"]}
    body = product_explain.ExplainRequest(question="Where are agent permissions declared?", max_tokens=maximum)
    selected, _ = product_explain._bound_claims([target, qualifier], body, maximum)
    texts = [claim["text"] for claim in selected]
    if target["text"] in texts:
        assert texts.index(qualifier["text"]) < texts.index(target["text"])
    assert sum(product_explain._claim_bytes(claim) for claim in selected) <= maximum
    assert all(not any(key.startswith("_retrieval_") for key in claim) for claim in selected)
    selected, _ = product_explain._bound_claims([target], body, maximum)
    assert selected == []


def test_product_question_prefers_current_path_over_legacy_global_path():
    base = {"source_id": "one", "kind": "guide", "native_revision": "r", "analyzed_revision": "r",
            "evidence": [{"version_id": "v"}], "coverage": {}}
    legacy = {**base, "_retrieval_title": "Legacy/global ingestion", "text": "Product knowledge repository ingestion uses global indexes."}
    current = {**base, "_retrieval_title": "Product ingestion", "text": "Product knowledge publishes the registered repository snapshot."}
    body = product_explain.ExplainRequest(question="Where does Product knowledge come from?", max_items=1)
    selected, _ = product_explain._bound_claims([legacy, current], body, 8192)
    assert selected[0]["text"] == current["text"]


@pytest.mark.asyncio
async def test_collector_keeps_qualifier_only_with_its_own_source(monkeypatch):
    base = {"citations": [{"version_id": "v"}], "coverage": {}}
    qualifier = {**base, "title": "Current versus target", "body": "This is a proposed layout.", "source_paths": ["design.md"]}
    target = {**base, "title": "Permissions", "body": "Agents declare permissions.", "source_paths": ["design.md"]}
    runtime = {**base, "title": "Current grants", "body": "Grants are checked in the API.", "source_paths": ["api.py"]}
    monkeypatch.setattr(product_explain.indexed_passages, "collect", AsyncMock(return_value=[]))
    monkeypatch.setattr(product_explain, "_source_records", AsyncMock(return_value=[]))
    monkeypatch.setattr(product_explain, "_service_claims", AsyncMock(return_value=[]))
    monkeypatch.setattr(product_explain, "read_guides", AsyncMock(return_value=[{
        "source_id": "one", "analyzed_revision": "r", "sections": [qualifier, target, runtime],
    }]))
    claims, _ = await product_explain._collect_claims(SimpleNamespace(source_filters=[]), object(), object(),
        SimpleNamespace(org_id="tenant"), PRODUCT, SimpleNamespace(items=[]))
    assert claims[1]["_retrieval_context"] == qualifier["body"]
    assert "_retrieval_context" not in claims[2]
    picked, _ = product_explain._bound_claims(product_explain._cite(claims),
        product_explain.ExplainRequest(question="Explain agent permissions"), 8192)
    assert picked[0]["text"] == qualifier["body"]


def test_local_setup_keeps_its_procedure_ahead_of_incidental_task_vocabulary():
    base = {"source_id": "one", "kind": "guide", "native_revision": "r", "analyzed_revision": "r",
            "evidence": [{"version_id": "v"}], "coverage": {}}
    unrelated = [{**base, "_retrieval_title": "Task lifecycle / Submit", "text": "Submit a task request and verify the local deadline."},
                 {**base, "_retrieval_title": "Task lifecycle / Abort", "text": "Abort the task before completion and verify the result."}]
    local = [{**base, "_retrieval_title": "Local contributor setup / Dependencies", "text": "Install the local development dependencies."},
             {**base, "_retrieval_title": "Local contributor setup / Verify", "text": "Run locally and verify the change.\n```sh\npytest tests/\n```"}]
    body = product_explain.ExplainRequest(question="How do I run locally and verify a change?", max_items=2)
    selected, _ = product_explain._bound_claims(product_explain._cite(unrelated + local), body, 8192)
    assert [claim["text"] for claim in selected] == [claim["text"] for claim in local]


def test_conversational_questions_do_not_force_a_passage_for_each_comma():
    body = product_explain.ExplainRequest(question="I have joined a team. What is the purpose, what are the main parts, and where should I read code?")
    claim = {"source_id": "one", "kind": "guide", "native_revision": "r", "analyzed_revision": "r",
             "evidence": [{"version_id": "v"}], "coverage": {}, "text": "The purpose, main parts and code reading path for a new team."}
    assert product_explain._compound_claims([claim], body, 8192) == []


def test_matching_parent_topic_does_not_promote_unrelated_child_passages():
    base = {"source_id": "one", "kind": "guide", "native_revision": "r", "analyzed_revision": "r",
            "evidence": [{"version_id": "v"}], "coverage": {}}
    budget = {**base, "_retrieval_title": "Configuration and model policy / Budget settings",
              "text": "Set spending limits for the monthly billing period."}
    policy = {**base, "_retrieval_title": "Configuration and model policy / Platform defaults",
              "text": "Choose the default model in Settings. Persona preferences can override that model."}
    body = product_explain.ExplainRequest(question="Where do I configure the default model?", max_items=1)
    selected, _ = product_explain._bound_claims(product_explain._cite([budget, policy]), body, 8192)
    assert [claim["text"] for claim in selected] == [policy["text"]]
    assert product_explain._rank_claims([budget], body.question, relevant_only=True) == []


def test_topic_order_does_not_override_relevance_to_uncovered_question_part():
    base = {"source_id": "one", "kind": "guide", "native_revision": "r", "analyzed_revision": "r",
            "evidence": [{"version_id": "v"}], "coverage": {}}
    launch = {**base, "_retrieval_title": "Local development / Start",
              "text": "Start the backend locally with python server.py."}
    dependency = {**base, "_retrieval_title": "Local development / Dependencies",
                  "text": "The local backend requires Python dependencies."}
    health = {**base, "_retrieval_title": "Operational checks / Health endpoint",
              "text": "Verify backend startup using curl localhost:8000/health; expect a healthy response."}
    body = product_explain.ExplainRequest(question="How do I start the backend locally and verify a healthy startup?", max_items=2)
    selected, _ = product_explain._bound_claims(product_explain._cite([launch, dependency, health]), body, 8192)
    assert {claim["text"] for claim in selected} == {launch["text"], health["text"]}


def test_two_independent_questions_keep_both_subjects_under_the_same_budget():
    base = {"source_id": "one", "kind": "guide", "native_revision": "r", "analyzed_revision": "r",
            "evidence": [{"version_id": "v"}], "coverage": {}}
    route = {**base, "text": "The route is registered in api.py."}
    save = {**base, "text": "Progress is saved in localStorage."}
    noise = {**base, "text": "The route has a route prefix and route middleware."}
    claims = product_explain._cite([route, save, noise])
    body = product_explain.ExplainRequest(question="Where is the route registered? Where is progress saved?", max_items=2)
    selected, bounds = product_explain._bound_claims(claims, body, 8192)
    assert {claim["text"] for claim in selected} == {route["text"], save["text"]}
    assert sum(product_explain._claim_bytes(claim) for claim in selected) <= bounds["effective_max_tokens"]


def test_command_passage_keeps_its_section_context_without_repeating_topic_words():
    base = {"source_id": "one", "kind": "guide", "native_revision": "r", "analyzed_revision": "r",
            "evidence": [{"version_id": "v"}], "coverage": {}}
    commands = {**base, "_retrieval_title": "Local setup / Commands", "text": "```sh\nuv run pytest tests/\n```"}
    unrelated = {**base, "_retrieval_title": "Local setup / Support", "text": "Contact the infrastructure team for production capacity."}
    ranked = product_explain._rank_claims([unrelated, commands], "How do I run locally?", relevant_only=True)
    assert ranked == [commands]


def test_definition_and_explanation_reserve_their_complete_envelopes_together():
    base = {"source_id": "one", "native_revision": "r", "analyzed_revision": "r", "coverage": {},
            "evidence": [{"version_id": "v", "object_key": "immutable/" + "x" * 500}]}
    definition = {**base, "kind": "repository_passage", "_retrieval_definition": True,
                  "_retrieval_definition_terms": ["risk", "score"],
                  "text": "def risk_score(events):\n    return sum(event.weight for event in events) / len(events)"}
    overview = {**base, "kind": "guide", "text": "The risk score is the mean event weight."}
    extra = {**base, "kind": "guide", "text": "The risk score is displayed in the application overview panel."}
    oversized = {**base, "kind": "guide", "text": "Risk score settings. " * 80}
    display = {**base, "kind": "repository_passage", "_retrieval_definition": True,
               "_retrieval_definition_terms": ["risk"],
               "text": "def risk_view():\n    return 'risk score risk score risk score calculated'"}
    claims = product_explain._cite([oversized, overview, extra, display, definition])
    expected = [product_explain._public_claim(item) for item in (overview, definition)]
    maximum = sum(product_explain._claim_bytes(item) for item in expected)
    body = product_explain.ExplainRequest(question="How is the risk score calculated?", max_items=5, max_tokens=maximum)
    selected, bounds = product_explain._bound_claims(claims, body, maximum)
    assert any(claim["text"] == definition["text"] for claim in selected)
    assert any(claim["kind"] == "guide" for claim in selected)
    assert sum(product_explain._claim_bytes(claim) for claim in selected) <= maximum
    assert all(not any(key.startswith("_retrieval_") for key in claim) for claim in selected)
    assert bounds["truncated"]
    # A definition cannot be paired with an explanation from another revision.
    assert product_explain._implementation_pair([definition, {**overview, "analyzed_revision": "old"}], body, maximum) == []


def test_compound_packing_keeps_persistence_instead_of_explaining_the_same_formula_twice():
    base = {"source_id": "one", "native_revision": "r", "analyzed_revision": "r", "coverage": {},
            "evidence": [{"version_id": "v", "object_key": "immutable/" + "x" * 800}]}
    definition = {**base, "kind": "repository_passage", "_retrieval_definition": True,
                  "_retrieval_definition_terms": ["quota", "pressure"],
                  "text": "def quota_pressure(usage, limit):\n    return usage / limit"}
    duplicate = {**base, "kind": "guide", "_retrieval_title": "Quota pressure calculation",
                 "text": "Resource usage becomes quota pressure by dividing usage by the quota limit. " * 3}
    persistence = {**base, "kind": "guide", "_retrieval_title": "Snapshot persistence",
                   "text": "The usage snapshot is saved in the tenant's object-store bucket after every update."}
    claims = product_explain._cite([duplicate, persistence, definition])
    maximum = product_explain._claim_bytes(duplicate) + product_explain._claim_bytes(definition)
    body = product_explain.ExplainRequest(question="How does resource usage become quota pressure, and where is it saved?",
                                         max_items=5, max_tokens=maximum)
    assert product_explain._rank_claims([duplicate, persistence], body.question)[0] is duplicate
    selected, bounds = product_explain._bound_claims(claims, body, maximum)
    assert {claim["text"] for claim in selected} == {definition["text"], persistence["text"]}
    assert sum(product_explain._claim_bytes(claim) for claim in selected) <= maximum
    assert bounds["truncated"]


def test_coordinated_actions_keep_authoring_instructions_beside_build_definition():
    base = {"source_id": "one", "native_revision": "r", "analyzed_revision": "r", "coverage": {},
            "evidence": [{"version_id": "v", "object_key": "immutable/" + "x" * 800}]}
    definition = {**base, "kind": "repository_passage", "_retrieval_definition": True,
                  "_retrieval_definition_terms": ["build", "classifier"],
                  "text": "def build_classifier(examples):\n    return compile_model(examples)"}
    mixed = {**base, "kind": "guide", "_retrieval_title": "Classifier build / Application state",
             "text": "The classifier build saves a checkpoint. Add a new classifier by changing the model identifier. " * 3}
    authoring = {**base, "kind": "guide", "_retrieval_title": "Training examples / Authoring",
                 "text": "Add a labeled example to the examples array, then validate that its expected label exists."}
    claims = product_explain._cite([mixed, authoring, definition])
    maximum = product_explain._claim_bytes(mixed) + product_explain._claim_bytes(definition)
    body = product_explain.ExplainRequest(question="How do I add training examples and build a classifier?", max_items=5, max_tokens=maximum)
    selected, _ = product_explain._bound_claims(claims, body, maximum)
    assert {claim["text"] for claim in selected} == {definition["text"], authoring["text"]}
    assert sum(product_explain._claim_bytes(claim) for claim in selected) <= maximum
    assert all(not any(key.startswith("_retrieval_") for key in claim) for claim in selected)


def test_complementary_packing_keeps_applicability_qualifier_and_exact_revision():
    base = {"source_id": "one", "native_revision": "r", "analyzed_revision": "r", "coverage": {}, "evidence": [{"version_id": "v"}]}
    definition = {**base, "kind": "repository_passage", "_retrieval_definition": True,
                  "_retrieval_definition_terms": ["risk"], "text": "def risk(events):\n    return len(events)"}
    qualifier = {**base, "kind": "guide", "text": "This persistence procedure applies only to the preview environment."}
    persistence = {**base, "kind": "guide", "text": "Risk events are saved to the preview bucket.", "_retrieval_context": qualifier["text"]}
    claims = product_explain._cite([definition, persistence, qualifier])
    maximum = sum(product_explain._claim_bytes(claim) for claim in claims)
    body = product_explain.ExplainRequest(question="How is risk calculated, and where is it saved?", max_items=3, max_tokens=maximum)
    picked = product_explain._implementation_pair(claims, body, maximum)
    assert {claim["text"] for claim in picked} == {claim["text"] for claim in claims}
    assert product_explain._implementation_pair([definition, persistence], body, maximum) == []
    assert product_explain._implementation_pair([definition, {**persistence, "analyzed_revision": "old"}, qualifier], body, maximum) == []
    assert product_explain._implementation_pair(claims, body.model_copy(update={"max_items": 2}), maximum) == []
