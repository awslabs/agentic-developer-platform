"""Real registry/search-to-answer regression, including the final Chat fence."""

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from sqlalchemy import text
from starlette.responses import Response

from src.agentauth.chat_answer_evidence import ProductAnswerEvidence
from src.agentauth.envelope import SIGNING_KEY_ENV
from src.knowledge import indexed_passages, product_explain, search
from tests.knowledge.test_content_search import A, actor, content, pg_server, pg_url, registry  # noqa: F401
from tests.knowledge.test_product_postgres import migrate


@pytest.fixture
def signing(monkeypatch):
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv(
        SIGNING_KEY_ENV, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    )


@pytest.fixture
async def indexed(content, signing, monkeypatch):  # noqa: F811
    async with content[0].engine.begin() as conn:
        await conn.run_sync(lambda c: migrate(c, "017_product_source_refresh.py"))
    # No understanding publication, guide, or service output exists for this asset.
    monkeypatch.setattr(product_explain, "_source_records", AsyncMock(return_value=[]))
    monkeypatch.setattr(product_explain, "read_guides", AsyncMock(return_value=[]))
    monkeypatch.setattr(product_explain, "_service_claims", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        product_explain.capability_configuration,
        "load",
        AsyncMock(
            return_value=(
                1,
                SimpleNamespace(
                    capabilities=SimpleNamespace(search=True),
                    limits=SimpleNamespace(model_tokens=8192),
                ),
            )
        ),
    )
    for hit in content[2]:
        hit["key"] = f"{hit['asset_id']}:{hit['ingestion_attempt_id']}:code:org/repo:README.md:1"
    content[3].return_value = Response(json.dumps({"results": content[2]}), media_type="application/json")
    return content


async def answer(indexed, **kwargs):
    async with indexed[0].sessions() as context, indexed[0].sessions() as gateway:
        return await product_explain.assemble_answer(
            product_explain.ExplainRequest(question="How is it deployed?", **kwargs),
            context,
            gateway,
            actor(),
            A,
            SimpleNamespace(state=SimpleNamespace()),
        )


async def verify(indexed, result, *, who=None, product=A):
    async with indexed[0].sessions() as context, indexed[0].sessions() as gateway:
        await product_explain.verify_answer_current(ProductAnswerEvidence.model_validate(result), context, gateway, who or actor(), product)


async def test_indexed_source_answers_without_publication_and_survives_chat_roundtrip(indexed):
    result = await answer(indexed, source_filters=[indexed[1][0].id])
    claims = result["sections"][0]["claims"]
    assert len(claims) == 1
    claim = claims[0]
    assert claim["text"] == indexed[2][0]["chunk_text"]
    assert claim["kind"] == "indexed_passage"
    assert claim["evidence"][0]["ref"] == indexed[2][0]["key"]
    assert claim["native_revision"] == claim["analyzed_revision"] == indexed[2][0]["ingestion_attempt_id"]
    assert result["coverage"]["status"] == "partial"
    await verify(indexed, json.loads(ProductAnswerEvidence.model_validate(result).model_dump_json()))
    assert search.admit_search.await_count == search.finalize_search.await_count == indexed[3].await_count == 1


@pytest.mark.parametrize("field", ["text", "native_revision", "source_id", "citation_id", "passage_signature", "evidence", "coverage"])
async def test_modified_claim_cannot_be_released(indexed, field):
    result = await answer(indexed)
    claim = result["sections"][0]["claims"][0]
    if field == "evidence":
        claim[field][0]["url"] = "https://forged.example"
    elif field == "coverage":
        claim[field]["status"] = "complete"
    else:
        claim[field] = "0" * 64 if field == "citation_id" else "forged"
    with pytest.raises(HTTPException) as error:
        await verify(indexed, result)
    assert error.value.status_code == 404


@pytest.mark.parametrize("change", ["removed", "indexing", "new_attempt", "foreign_product", "private", "source_ref"])
async def test_retained_passage_is_refused_after_registry_change(indexed, change):
    result = await answer(indexed)
    setters = {
        "removed": "status='removed'",
        "indexing": "status='indexing'",
        "new_attempt": "ingestion_attempt_id=:attempt",
        "foreign_product": "product_id='elsewhere'",
        "private": "owner_sub='another-owner', product_id=NULL",
        "source_ref": "source_ref='https://changed.example'",
    }
    async with indexed[0].sessions() as db:
        await db.execute(text("UPDATE knowledge_assets SET " + setters[change] + " WHERE id=:id"), {"id": indexed[1][0].id, "attempt": str(uuid4())})
        await db.commit()
    with pytest.raises(HTTPException) as error:
        await verify(indexed, result)
    assert error.value.status_code == 404
    assert indexed[3].await_count == 1


async def test_signed_passage_cannot_cross_product_or_tenant(indexed):
    result = await answer(indexed)
    claim = result["sections"][0]["claims"][0]
    async with indexed[0].sessions() as db:
        for tenant, product in [("org-b", A), ("org-a", str(uuid4()))]:
            with pytest.raises(HTTPException) as error:
                await indexed_passages.verify(db, db, SimpleNamespace(org_id=tenant), product, [claim])
            assert error.value.status_code == 404


async def test_removed_membership_cannot_release_previous_answer(indexed):
    result = await answer(indexed)
    with pytest.raises(HTTPException) as error:
        await verify(indexed, result, who=actor("outsider"))
    assert error.value.status_code == 404


async def test_source_filter_and_limits_apply_to_passages(indexed):
    assert (await answer(indexed, source_filters=[str(uuid4())]))["sections"][0]["claims"] == []
    result = await answer(indexed, max_tokens=1)
    assert result["sections"][0]["claims"] == []
    assert result["truncation"]["truncated"]


@pytest.mark.parametrize("bad_key", [None, "other-asset:other-attempt:chunk", "x" * 2049])
async def test_unattributed_passage_is_not_citable(indexed, bad_key):
    indexed[2][0]["key"] = bad_key
    indexed[3].return_value = Response(json.dumps({"results": indexed[2]}), media_type="application/json")
    assert (await answer(indexed))["sections"][0]["claims"] == []


async def test_binding_revocation_and_replacement_fence_retained_passage(signing, monkeypatch):
    row = {
        "id": str(uuid4()),
        "attempt": str(uuid4()),
        "source_ref": "https://gitlab.example/repo",
        "status": "complete",
        "product_source": {"provider": "gitlab", "binding_id": str(uuid4()), "binding_generation": 1},
    }
    db = SimpleNamespace(execute=AsyncMock(side_effect=lambda *a, **k: SimpleNamespace(mappings=lambda: [deepcopy(row)])))
    grant = AsyncMock()
    monkeypatch.setattr(indexed_passages, "current_grant", grant)
    item = SimpleNamespace(
        asset=SimpleNamespace(id=row["id"]),
        ingestion_attempt_id=row["attempt"],
        passage_key=f"{row['id']}:{row['attempt']}:code:file:1",
        excerpt="A sourced fact.",
    )
    claims = product_explain._cite(await indexed_passages.collect(db, db, actor(), A, [item]))
    assert claims[0]["source_id"] == row["product_source"]["binding_id"]
    await indexed_passages.verify(db, db, actor(), A, claims)
    assert grant.await_args.kwargs == {"lock": True}
    row["product_source"]["binding_generation"] = 2
    with pytest.raises(HTTPException):
        await indexed_passages.verify(db, db, actor(), A, claims)
    row["product_source"]["binding_generation"] = 1
    grant.side_effect = HTTPException(409, "revoked")
    with pytest.raises(HTTPException):
        await indexed_passages.verify(db, db, actor(), A, claims)


async def test_source_change_between_assembly_and_release_refuses_answer(signing, monkeypatch):
    row = {"id": str(uuid4()), "attempt": str(uuid4()), "source_ref": "https://example.org/source", "status": "complete", "product_source": None}
    db = SimpleNamespace(execute=AsyncMock(side_effect=lambda *a, **k: SimpleNamespace(mappings=lambda: [deepcopy(row)])))
    item = SimpleNamespace(
        asset=SimpleNamespace(id=row["id"]),
        ingestion_attempt_id=row["attempt"],
        passage_key=f"{row['id']}:{row['attempt']}:code:file:1",
        excerpt="A sourced fact.",
    )
    monkeypatch.setattr(product_explain, "search_knowledge", AsyncMock(return_value=SimpleNamespace(items=[item])))
    monkeypatch.setattr(product_explain, "require_product_access", AsyncMock())
    monkeypatch.setattr(product_explain, "_source_records", AsyncMock(return_value=[]))
    monkeypatch.setattr(product_explain, "read_guides", AsyncMock(return_value=[]))
    monkeypatch.setattr(product_explain, "_service_claims", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        product_explain.capability_configuration,
        "load",
        AsyncMock(return_value=(1, SimpleNamespace(capabilities=SimpleNamespace(search=True), limits=SimpleNamespace(model_tokens=4000)))),
    )

    async def change():
        row["attempt"] = str(uuid4())

    with pytest.raises(HTTPException) as error:
        await product_explain.assemble_answer(product_explain.ExplainRequest(question="What?"), db, db, actor(), A, None, before_release=change)
    assert error.value.status_code == 404


async def test_release_holds_registry_lock_until_transaction_ends(indexed):
    from sqlalchemy.exc import DBAPIError

    result = await answer(indexed)
    async with indexed[0].sessions() as context, indexed[0].sessions() as gateway:
        await product_explain.verify_answer_current(ProductAnswerEvidence.model_validate(result), context, gateway, actor(), A)
        async with indexed[0].sessions() as writer:
            await writer.execute(text("SET LOCAL lock_timeout = '100ms'"))
            with pytest.raises(DBAPIError) as error:
                await writer.execute(text("UPDATE knowledge_assets SET status='removed' WHERE id=:id"), {"id": indexed[1][0].id})
            assert error.value.orig.sqlstate == "55P03"


async def test_missing_or_rotated_signing_key_fails_closed(indexed, monkeypatch):
    result = await answer(indexed)
    monkeypatch.delenv(SIGNING_KEY_ENV)
    with pytest.raises(HTTPException) as error:
        await verify(indexed, result)
    assert error.value.status_code == 503
    with pytest.raises(HTTPException) as error:
        await answer(indexed)
    assert error.value.status_code == 503
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv(
        SIGNING_KEY_ENV,
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode(),
    )
    with pytest.raises(HTTPException) as error:
        await verify(indexed, result)
    assert error.value.status_code == 404


async def test_indexed_attempt_is_not_confused_with_published_git_revision(indexed, monkeypatch):
    monkeypatch.setattr(
        product_explain,
        "_source_records",
        AsyncMock(
            return_value=[
                {
                    "text": "Published repository fact",
                    "source_id": indexed[1][0].id,
                    "kind": "repository",
                    "native_revision": "git-commit",
                    "analyzed_revision": "git-commit",
                    "evidence": [{"ref": "README.md:1"}],
                    "coverage": {"status": "complete"},
                }
            ]
        ),
    )
    result = await answer(indexed)
    assert {claim["kind"] for claim in result["sections"][0]["claims"]} == {"repository", "indexed_passage"}
    assert result["mixed_revisions"] == []
    await verify(indexed, result)


async def test_answer_keeps_second_passage_from_same_source(indexed):
    first = indexed[2][0]
    second = {**first, "key": first["key"] + "-second", "chunk_text": "The requested method is explained in this second passage."}
    indexed[3].return_value = Response(json.dumps({"results": [first, second, second]}), media_type="application/json")
    result = await answer(indexed, source_filters=[indexed[1][0].id], max_items=3)
    claims = result["sections"][0]["claims"]
    assert [claim["text"] for claim in claims] == [first["chunk_text"], second["chunk_text"]]
    assert len({claim["citation_id"] for claim in claims}) == 2
    await verify(indexed, result)
    assert search.admit_search.await_count == search.finalize_search.await_count == indexed[3].await_count == 1


@pytest.mark.parametrize("change", ["tenant", "product", "owner", "visibility", "attempt"])
async def test_additional_passages_recheck_every_hits_scope(indexed, change):
    first = indexed[2][0]
    bad = {**first, "key": first["key"] + "-other", "chunk_text": "Must not be exposed"}
    field, value = {
        "tenant": ("tenant_id", "foreign"),
        "product": ("product_id", str(uuid4())),
        "owner": ("owner_sub", "another"),
        "visibility": ("visibility", "personal"),
        "attempt": ("ingestion_attempt_id", str(uuid4())),
    }[change]
    bad[field] = value
    indexed[3].return_value = Response(json.dumps({"results": [first, bad]}), media_type="application/json")
    result = await answer(indexed)
    assert [claim["text"] for claim in result["sections"][0]["claims"]] == [first["chunk_text"]]


async def test_source_list_keeps_one_row_and_omits_internal_passages(indexed):
    from tests.knowledge.test_content_search import call

    first = indexed[2][0]
    second = {**first, "key": first["key"] + "-second", "chunk_text": "Second passage"}
    indexed[3].return_value = Response(json.dumps({"results": [first, second]}), media_type="application/json")
    result = await call(indexed)
    assert len(result.items) == 1
    assert len(result.items[0].passages) == 2
    public = result.model_dump()
    assert public["items"][0]["excerpt"] == first["chunk_text"]
    assert "passages" not in public["items"][0]


async def test_additional_passages_respect_answer_limits(indexed):
    first = indexed[2][0]
    second = {**first, "key": first["key"] + "-second", "chunk_text": "Second passage"}
    indexed[3].return_value = Response(json.dumps({"results": [first, second]}), media_type="application/json")
    result = await answer(indexed, max_items=1)
    assert len(result["sections"][0]["claims"]) == 1
    assert result["truncation"]["truncated"]
    await verify(indexed, result)


@pytest.fixture(autouse=True)
def no_saved_repository_publications(monkeypatch):
    # These clients use synthetic search/guide stores; immutable source reads
    # are exercised through real publications in test_repository_passages.py.
    from src.knowledge import product_explain

    monkeypatch.setattr(product_explain, "_repository_claims", AsyncMock(return_value=[]))
