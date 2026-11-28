"""Published bytes, not forged paths or a new inference, feed saved-source answers."""

import asyncio
import hashlib
import io
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from botocore.exceptions import ClientError
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from sqlalchemy import text

from src.agentauth.envelope import SIGNING_KEY_ENV
from src.knowledge import repository_passages as passages
from tests.knowledge.test_product_guides_postgres import add_guide, guide_database, pg_server, pg_url  # noqa: F401

ACTOR = SimpleNamespace(org_id="tenant-a")
PRODUCT = "00000000-0000-0000-0000-000000001111"


def cite(claims):
    for claim in claims:
        citation = {field: claim[field] for field in ("source_id", "kind", "native_revision", "analyzed_revision", "evidence")}
        claim["citation_id"] = hashlib.sha256(json.dumps(citation, sort_keys=True).encode()).hexdigest()
    return claims


@pytest.fixture
async def repository(guide_database, monkeypatch):  # noqa: F811
    db = guide_database
    binding = {"binding_id": "bound-source", "binding_generation": 1}
    publication, asset = await add_guide(db, 1, binding=binding, product=PRODUCT)
    await db.execute(text("ALTER TABLE knowledge_assets ADD COLUMN owner_sub text"))
    await db.execute(text("UPDATE knowledge_assets SET metadata=jsonb_set(metadata,'{context_plan,configuration_revision}','1')"))
    content = ("Introduction.\n" * 100 + "## Deployment\nRun deploy.sh with environment=dev.\nVerify the deployment using health checks.\n").encode()
    attempt = "00000000-0000-0000-0000-0000000000c9"
    key = f"tenants/tenant-a/products/{PRODUCT}/content/assets/{asset}/attempts/{attempt}/structure/" + "a" * 64 + ".bin"
    artifact = {"bucket": "bucket", "object_key": key, "version_id": "version-one", "sha256": hashlib.sha256(content).hexdigest()}
    ref = {**artifact, "start": 0, "end": len(content)}
    record = f"tenant-a:{PRODUCT}:{asset}:file:abc"
    await db.execute(
        text("UPDATE understanding_publications SET producer='structure', artifact_manifest=CAST(:manifest AS jsonb)"),
        {"manifest": json.dumps([artifact])},
    )
    await db.execute(
        text("""UPDATE understanding_records SET record_id=:record, kind='entity', native_ref=CAST(:native AS jsonb),
        payload=CAST(:payload AS jsonb), evidence_refs=CAST(:refs AS jsonb)"""),
        {
            "record": record,
            "native": json.dumps(
                {"tenant_id": ACTOR.org_id, "product_id": PRODUCT, "source_id": asset, "native_id": record, "native_revision": "revision-a"}
            ),
            "payload": json.dumps({"type": "file", "file": "docs/deployment.md"}),
            "refs": json.dumps([ref]),
        },
    )
    keypair = Ed25519PrivateKey.generate()
    monkeypatch.setenv(
        SIGNING_KEY_ENV, keypair.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    )
    grant = AsyncMock(return_value=SimpleNamespace(binding=SimpleNamespace(generation=1)))
    monkeypatch.setattr(passages, "current_grant", grant)
    monkeypatch.setattr(passages.product_storage, "load_storage", AsyncMock(return_value=SimpleNamespace(bucket="bucket")))
    s3 = Mock()
    s3.get_object.side_effect = lambda **kwargs: {"VersionId": artifact["version_id"], "Body": io.BytesIO(content)}
    session = Mock(return_value=(s3, {"VersionId": artifact["version_id"], "ContentLength": len(content)}))
    monkeypatch.setattr(passages.product_storage, "read_session", session)
    return SimpleNamespace(
        db=db, asset=asset, publication=publication, content=content, artifact=artifact, ref=ref, grant=grant, s3=s3, session=session
    )


async def collect(repository):
    return cite(await passages.collect(repository.db, repository.db, ACTOR, PRODUCT, [repository.asset], "How do I deploy?"))


async def verify(repository, claims, *, actor=ACTOR, product=PRODUCT):
    await passages.verify(repository.db, repository.db, actor, product, claims)


async def test_reads_verified_late_source_lines_and_rechecks_without_another_s3_read(repository):
    claims = await collect(repository)
    assert claims and "Run deploy.sh" in claims[0]["text"]
    evidence = claims[0]["evidence"][0]
    assert evidence["first_line"] > 1 and evidence["last_line"] >= 103
    assert repository.content[evidence["start"] : evidence["end"]].decode().strip() == claims[0]["text"]
    assert claims[0]["coverage"]["basis"] == "saved_repository_excerpt"
    assert claims[0]["coverage"]["status"] == "partial"
    repository.session.assert_called_once_with(SimpleNamespace(bucket="bucket"), repository.artifact["object_key"], version="version-one")
    await verify(repository, json.loads(json.dumps(claims)))
    assert repository.s3.get_object.call_count == 1


@pytest.mark.parametrize("change", ["removed", "private", "attempt", "source_revision", "configuration", "binding", "publication", "source_ref"])
async def test_retained_evidence_fails_after_current_source_changes(repository, change):
    claims = await collect(repository)
    changes = {
        "removed": "status='removed'",
        "private": "owner_sub='someone'",
        "attempt": "ingestion_attempt_id='00000000-0000-0000-0000-000000000999'",
        "source_revision": "metadata=jsonb_set(metadata,'{context_plan,source_revision}','\"new\"')",
        "configuration": "metadata=jsonb_set(metadata,'{context_plan,configuration_revision}','2')",
        "binding": "product_source=jsonb_set(product_source,'{binding_generation}','2')",
        "tenant": "tenant_id='other'",
        "product": "product_id='other'",
        "source_ref": "source_ref='https://changed.example'",
    }
    if change == "publication":
        await repository.db.execute(text("UPDATE understanding_publications SET state='superseded'"))
    else:
        await repository.db.execute(text("UPDATE knowledge_assets SET " + changes[change]))
    with pytest.raises(HTTPException) as error:
        await verify(repository, claims)
    assert error.value.status_code == 404


async def test_revoked_grant_cannot_collect_or_release(repository):
    claims = await collect(repository)
    repository.grant.side_effect = HTTPException(404)
    with pytest.raises(HTTPException):
        await verify(repository, claims)
    assert await collect(repository) == []


@pytest.mark.parametrize("field", ["text", "source_id", "coverage", "evidence", "citation_id"])
async def test_tampered_retained_excerpt_refused_before_registry_lookup(repository, field):
    claims = await collect(repository)
    claims[0][field] = "forged"
    repository.grant.reset_mock()
    with pytest.raises(HTTPException) as error:
        await verify(repository, claims)
    assert error.value.status_code == 404
    repository.grant.assert_not_awaited()


@pytest.mark.parametrize("actor,product", [(SimpleNamespace(org_id="another"), PRODUCT), (ACTOR, "another")])
async def test_retained_evidence_cannot_cross_tenant_or_product(repository, actor, product):
    claims = await collect(repository)
    with pytest.raises(HTTPException) as error:
        await verify(repository, claims, actor=actor, product=product)
    assert error.value.status_code == 404


@pytest.mark.parametrize("fault", ["digest", "version", "span", "foreign_key", "foreign_native", "unmanifested", "bad_path"])
async def test_unverified_source_bytes_never_become_claims(repository, fault):
    if fault in ("digest", "version"):
        repository.s3.get_object.side_effect = lambda **kwargs: {
            "VersionId": "wrong" if fault == "version" else "version-one",
            "Body": io.BytesIO(b"forged" if fault == "digest" else repository.content),
        }
    elif fault == "foreign_native":
        await repository.db.execute(text("UPDATE understanding_records SET native_ref=jsonb_set(native_ref,'{product_id}','\"foreign\"')"))
    elif fault == "bad_path":
        await repository.db.execute(text("UPDATE understanding_records SET payload=jsonb_set(payload,'{file}','\"../secret\"')"))
    else:
        ref = deepcopy(repository.ref)
        if fault == "span":
            ref["end"] += 1
        if fault == "foreign_key":
            ref["object_key"] = "tenants/foreign/secret"
        if fault == "unmanifested":
            ref["version_id"] = "not-admitted"
        await repository.db.execute(text("UPDATE understanding_records SET evidence_refs=CAST(:refs AS jsonb)"), {"refs": json.dumps([ref])})
    assert await collect(repository) == []


async def test_storage_unavailability_is_an_optional_operational_failure(repository):
    repository.session.side_effect = ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "GetObject")
    with pytest.raises(HTTPException) as error:
        await collect(repository)
    assert error.value.status_code == 503


async def test_replaced_artifact_manifest_invalidates_retained_excerpt(repository):
    claims = await collect(repository)
    replaced = {**repository.artifact, "version_id": "replacement"}
    await repository.db.execute(
        text("UPDATE understanding_publications SET artifact_manifest=CAST(:manifest AS jsonb)"), {"manifest": json.dumps([replaced])}
    )
    with pytest.raises(HTTPException) as error:
        await verify(repository, claims)
    assert error.value.status_code == 404


async def test_file_read_budget_and_shared_object_cache_are_bounded(repository, monkeypatch):
    original = (await passages._rows(repository.db, repository.db, ACTOR, PRODUCT, [repository.asset]))[0]
    rows = []
    for index in range(50):
        row = deepcopy(original)
        row["record_id"] = row["native_ref"]["native_id"] = original["record_id"] + str(index)
        row["payload"]["file"] = f"docs/deployment-{index}.md"
        rows.append(row)
    monkeypatch.setattr(passages, "_rows", AsyncMock(return_value=rows))
    claims = await collect(repository)
    assert len({claim["evidence"][0]["file"] for claim in claims}) == passages.MAX_FILES
    assert len(claims) <= 2 * passages.MAX_FILES
    assert repository.s3.get_object.call_count == 1


async def test_all_sources_share_the_total_file_budget(repository, monkeypatch):
    original = (await passages._rows(repository.db, repository.db, ACTOR, PRODUCT, [repository.asset]))[0]
    rows = []
    for index in range(20):
        row = deepcopy(original)
        row["record_id"] = row["native_ref"]["native_id"] = original["record_id"] + str(index)
        row["payload"]["file"] = f"docs/deployment-{index}.md"
        rows.append(row)
    other = deepcopy(original)
    other["asset_id"] = other["native_ref"]["source_id"] = "00000000-0000-0000-0000-000000000888"
    other["product_source"]["binding_id"] = "second-source"
    other["payload"]["file"] = "src/index.py"
    for ref in other["artifact_manifest"] + other["evidence_refs"]:
        ref["object_key"] = ref["object_key"].replace(original["asset_id"], other["asset_id"])
    rows.append(other)
    monkeypatch.setattr(passages, "_rows", AsyncMock(return_value=rows))
    claims = await collect(repository)
    assert {claim["source_id"] for claim in claims} == {"bound-source", "second-source"}
    assert len({(claim["source_id"], claim["evidence"][0]["file"]) for claim in claims}) == passages.MAX_FILES


async def test_explicit_source_filter_precedes_saved_source_reads(repository):
    from src.knowledge.product_explain import ExplainRequest, _repository_claims

    missing = ExplainRequest(question="How do I deploy?", source_filters=["unmatched"])
    assert await _repository_claims(missing, repository.db, repository.db, ACTOR, PRODUCT) == []
    repository.session.assert_not_called()
    matching = ExplainRequest(question="How do I deploy?", source_filters=["bound-source"])
    claims = await _repository_claims(matching, repository.db, repository.db, ACTOR, PRODUCT)
    assert claims and all(claim["source_id"] == "bound-source" for claim in claims)


def test_deterministic_windows_retain_complete_commands_and_skip_nontext():
    data = b"Overview\n" * 250 + b"Deploy the app\n./deploy.sh --target dev\nThen verify health.\n"
    result = passages._excerpts(data, passages._terms("How is deployment performed?"))
    assert result == passages._excerpts(data, passages._terms("How is deployment performed?"))
    assert any("./deploy.sh --target dev" in excerpt[0] for excerpt in result)
    assert all(data[start:end].decode().strip() == excerpt for excerpt, start, end, _, _ in result)
    assert passages._excerpts(b"deploy\x00secret", {"deploy"}) == []


def test_repository_name_in_many_paths_does_not_outrank_specific_task():
    from collections import Counter

    terms = passages._terms("How do I deploy Atlas?")
    frequencies = Counter({"atlas": 999, "deployment": 2, "deploy": 3})
    assert passages._path_score("platform/deploy.py", terms, frequencies, 1000) > passages._path_score(
        "atlas/common/engine.py", terms, frequencies, 1000
    )


def test_matching_calculation_declarations_beat_keyword_dense_ui_and_keep_nearby_rule():
    ui = 'show("capacity reserve balance display");\n' * 100
    calculation = (
        "function ratio(value) { return value / 2; }\n"
        + "\n" * 20
        + "function availableCapacity(value) { return ratio(value); }\n"
        + "function reserve(value) { return availableCapacity(value) / 100; }\n"
    )
    data = (ui + "\n" * 50 + calculation).encode()
    result = passages._excerpts(data, passages._terms("How are capacity and reserve calculated?"))
    assert "function availableCapacity" in result[0][0]
    assert "function reserve" in result[0][0]
    assert "return value / 2" in result[0][0]
    assert len(result) <= 2 and all(len(excerpt) <= 1600 for excerpt, *_ in result)
    assert all(data[start:end].decode().strip() == excerpt for excerpt, start, end, _, _ in result)


@pytest.mark.parametrize(
    "declaration",
    [
        "async def available_capacity(value):",
        "export function availableCapacity(value) {",
        "func (r *Report) AvailableCapacity(value int) int {",
        "pub fn available_capacity(value: i32) -> i32 {",
    ],
)
def test_declaration_matching_uses_names_across_supported_languages(declaration):
    assert "capacity" in passages._declarations(declaration)[0]


def test_comments_and_string_literals_are_not_calculation_declarations():
    source = "\n".join(
        [
            "// function fakeCapacity() {}",
            "# def fake_capacity():",
            "/*",
            "function fakeCapacity() {}",
            "*/",
            "const label = `",
            "function fakeCapacity() {}",
            "`;",
            '"""',
            "def fake_capacity():",
            '"""',
            "function actualCapacity() {}",
        ]
    )
    names = passages._declarations(source)
    assert all(not terms for terms in names[:-1])
    assert names[-1] == {"actual", "capacity"}


async def test_paid_search_unavailable_assembles_saved_source_then_reverifies_chat_roundtrip(repository, monkeypatch):
    from src.agentauth.chat_answer_evidence import ProductAnswerEvidence
    from src.knowledge import product_explain
    from src.knowledge.search_billing import SearchBudgetUnavailable

    monkeypatch.setattr(product_explain, "require_product_access", AsyncMock())
    monkeypatch.setattr(product_explain, "current_grant", repository.grant)
    monkeypatch.setattr(product_explain, "read_guides", AsyncMock(return_value=[]))
    monkeypatch.setattr(product_explain, "_service_claims", AsyncMock(return_value=[]))
    search = AsyncMock(side_effect=SearchBudgetUnavailable())
    monkeypatch.setattr(product_explain, "search_knowledge", search)
    monkeypatch.setattr(
        product_explain.capability_configuration,
        "load",
        AsyncMock(return_value=(1, SimpleNamespace(capabilities=SimpleNamespace(search=True), limits=SimpleNamespace(model_tokens=4000)))),
    )
    answer = await product_explain.assemble_answer(
        product_explain.ExplainRequest(question="How do I deploy?"),
        repository.db,
        repository.db,
        ACTOR,
        PRODUCT,
        SimpleNamespace(state=SimpleNamespace()),
    )
    claims = answer["sections"][0]["claims"]
    assert any(claim["kind"] == passages.KIND and "Run deploy.sh" in claim["text"] for claim in claims)
    assert answer["coverage"]["status"] == "partial"
    typed = ProductAnswerEvidence.model_validate_json(json.dumps(answer))
    await product_explain.verify_answer_current(typed, repository.db, repository.db, ACTOR, PRODUCT)
    assert search.await_count == 1
    assert repository.s3.get_object.call_count == 1
    await repository.db.execute(text("UPDATE knowledge_assets SET status='removed'"))
    with pytest.raises(HTTPException) as error:
        await product_explain.verify_answer_current(typed, repository.db, repository.db, ACTOR, PRODUCT)
    assert error.value.status_code == 404


async def test_assembler_keeps_verified_definition_with_guide_before_large_prose(repository, monkeypatch):
    from src.agentauth.chat_answer_evidence import ProductAnswerEvidence
    from src.knowledge import product_explain
    from src.knowledge.search_billing import SearchBudgetUnavailable

    data = b"def calculate_capacity(value):\n    return value / 2\n"
    artifact = {**repository.artifact, "sha256": hashlib.sha256(data).hexdigest()}
    ref = {**artifact, "start": 0, "end": len(data)}
    await repository.db.execute(
        text("UPDATE understanding_publications SET artifact_manifest=CAST(:manifest AS jsonb)"), {"manifest": json.dumps([artifact])}
    )
    await repository.db.execute(text("UPDATE understanding_records SET evidence_refs=CAST(:refs AS jsonb)"), {"refs": json.dumps([ref])})
    repository.s3.get_object.side_effect = lambda **kwargs: {"VersionId": artifact["version_id"], "Body": io.BytesIO(data)}
    repository.session.return_value = (repository.s3, {"VersionId": artifact["version_id"], "ContentLength": len(data)})
    guide = {
        "source_id": "bound-source",
        "analyzed_revision": "revision-a",
        "coverage": {"status": "partial"},
        "sections": [
            {
                "title": "Capacity calculation and saving",
                "body": "Capacity calculation and saving details. " * 175,
                "citations": [{"ref": "manual:1"}],
                "coverage": {"status": "partial"},
            },
            {
                "title": "Capacity persistence",
                "body": "Capacity values are saved in browser storage.",
                "citations": [{"ref": "manual:2"}],
                "coverage": {"status": "partial"},
            },
        ],
    }
    monkeypatch.setattr(product_explain, "require_product_access", AsyncMock())
    monkeypatch.setattr(product_explain, "current_grant", repository.grant)
    monkeypatch.setattr(product_explain, "read_guides", AsyncMock(return_value=[guide]))
    monkeypatch.setattr(product_explain, "_service_claims", AsyncMock(return_value=[]))
    search = AsyncMock(side_effect=SearchBudgetUnavailable())
    monkeypatch.setattr(product_explain, "search_knowledge", search)
    monkeypatch.setattr(
        product_explain.capability_configuration,
        "load",
        AsyncMock(return_value=(1, SimpleNamespace(capabilities=SimpleNamespace(search=True), limits=SimpleNamespace(model_tokens=8192)))),
    )
    answer = await product_explain.assemble_answer(
        product_explain.ExplainRequest(question="How is capacity calculated and where is it saved?", max_items=5, max_tokens=8192),
        repository.db,
        repository.db,
        ACTOR,
        PRODUCT,
        SimpleNamespace(state=SimpleNamespace()),
    )
    selected = answer["sections"][0]["claims"]
    assert any(claim["kind"] == passages.KIND and "return value / 2" in claim["text"] for claim in selected)
    assert any(claim["kind"] == "guide" and "browser storage" in claim["text"] for claim in selected)
    assert len(selected) <= 5 and sum(product_explain._claim_bytes(claim) for claim in selected) <= 8192
    assert all(not any(key.startswith("_retrieval_") for key in claim) for claim in selected)
    typed = ProductAnswerEvidence.model_validate_json(json.dumps(answer))
    await product_explain.verify_answer_current(typed, repository.db, repository.db, ACTOR, PRODUCT)
    assert search.await_count == 1
    assert repository.s3.get_object.call_count == 1


@pytest.mark.parametrize("search_available", [False, True])
async def test_external_reads_do_not_hold_project_grant_lock_and_final_fence_does(repository, monkeypatch, search_available):
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from src.knowledge import product_explain
    from src.knowledge.search_billing import SearchBudgetUnavailable

    db = repository.db
    await db.execute(text("CREATE TABLE projects (id integer PRIMARY KEY)"))
    await db.execute(text("INSERT INTO projects VALUES (1)"))
    await db.commit()
    sessions = async_sessionmaker(db.bind)
    grant_events = []

    async def grant(gateway, *args, lock=True, **kwargs):
        grant_events.append(lock)
        if lock:
            await gateway.execute(text("SELECT id FROM projects WHERE id=1 FOR SHARE"))
        return SimpleNamespace(binding=SimpleNamespace(generation=1))

    async def acquire_project_update():
        async with sessions() as writer:
            await writer.execute(text("SET LOCAL lock_timeout='100ms'"))
            await writer.execute(text("SELECT id FROM projects WHERE id=1 FOR UPDATE"))
            await writer.rollback()

    loop = asyncio.get_running_loop()
    original_read = passages._read

    def observed_read(storage, key):
        # This runs at the real external-I/O boundary, on its worker thread.
        assert grant_events and not any(grant_events)
        asyncio.run_coroutine_threadsafe(acquire_project_update(), loop).result(timeout=5)
        return original_read(storage, key)

    monkeypatch.setattr(passages, "_read", observed_read)
    monkeypatch.setattr(passages, "current_grant", grant)
    monkeypatch.setattr(product_explain, "current_grant", grant)
    monkeypatch.setattr(product_explain, "require_product_access", AsyncMock())
    monkeypatch.setattr(product_explain, "read_guides", AsyncMock(return_value=[]))
    monkeypatch.setattr(product_explain, "_service_claims", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        product_explain.capability_configuration,
        "load",
        AsyncMock(return_value=(1, SimpleNamespace(capabilities=SimpleNamespace(search=True), limits=SimpleNamespace(model_tokens=8192)))),
    )
    item = SimpleNamespace(asset=SimpleNamespace(id=repository.asset))
    search = AsyncMock(return_value=SimpleNamespace(items=[item] if search_available else []))
    if not search_available:
        search.side_effect = SearchBudgetUnavailable()
    monkeypatch.setattr(product_explain, "search_knowledge", search)

    async def indexed(context, gateway, actor, product, items):
        if items:
            # Successful search also locks source grants before releasing hits.
            await grant(gateway, lock=True)
        return []

    monkeypatch.setattr(product_explain.indexed_passages, "collect", indexed)
    answer = await product_explain.assemble_answer(
        product_explain.ExplainRequest(question="How do I deploy?"), db, db, ACTOR, PRODUCT, SimpleNamespace(state=SimpleNamespace())
    )
    assert any(claim["kind"] == passages.KIND for claim in answer["sections"][0]["claims"])
    assert repository.s3.get_object.call_count == 1
    assert grant_events[:2] == [False, False] and any(grant_events[2:])
    with pytest.raises(DBAPIError):
        await acquire_project_update()
    await db.rollback()
    await acquire_project_update()


@pytest.mark.parametrize("change", ["revoked", "publication", "manifest", "attempt", "configuration"])
async def test_changed_source_before_final_fence_rejects_cached_excerpts_without_rereading(repository, monkeypatch, change):
    from src.knowledge import product_explain
    from src.knowledge.search_billing import SearchBudgetUnavailable

    monkeypatch.setattr(product_explain, "require_product_access", AsyncMock())
    monkeypatch.setattr(product_explain, "current_grant", repository.grant)
    monkeypatch.setattr(product_explain, "read_guides", AsyncMock(return_value=[]))
    monkeypatch.setattr(product_explain, "_service_claims", AsyncMock(return_value=[]))
    monkeypatch.setattr(product_explain, "search_knowledge", AsyncMock(side_effect=SearchBudgetUnavailable()))
    monkeypatch.setattr(
        product_explain.capability_configuration,
        "load",
        AsyncMock(return_value=(1, SimpleNamespace(capabilities=SimpleNamespace(search=True), limits=SimpleNamespace(model_tokens=8192)))),
    )

    async def alter():
        if change == "revoked":
            repository.grant.side_effect = HTTPException(404)
        elif change == "publication":
            await repository.db.execute(text("UPDATE understanding_publications SET state='superseded'"))
        elif change == "manifest":
            await repository.db.execute(text("UPDATE understanding_publications SET artifact_manifest='[]'"))
        elif change == "attempt":
            await repository.db.execute(text("UPDATE knowledge_assets SET ingestion_attempt_id='00000000-0000-0000-0000-000000000999'"))
        else:
            await repository.db.execute(text("UPDATE knowledge_assets SET metadata=jsonb_set(metadata,'{context_plan,configuration_revision}','2')"))

    with pytest.raises(HTTPException) as error:
        await product_explain.assemble_answer(
            product_explain.ExplainRequest(question="How do I deploy?"),
            repository.db,
            repository.db,
            ACTOR,
            PRODUCT,
            SimpleNamespace(state=SimpleNamespace()),
            before_release=alter,
        )
    assert error.value.status_code == 404
    assert repository.s3.get_object.call_count == 1


async def test_revocation_during_external_read_is_rechecked_before_signing(repository, monkeypatch):
    signing = Mock(wraps=passages._signing_key())
    monkeypatch.setattr(passages, "_signing_key", lambda: signing)
    original_read = passages._read

    def revoke_after_read(storage, key):
        data = original_read(storage, key)
        repository.grant.side_effect = HTTPException(404)
        return data

    monkeypatch.setattr(passages, "_read", revoke_after_read)
    with pytest.raises(HTTPException) as error:
        await collect(repository)
    assert error.value.status_code == 404
    signing.sign.assert_not_called()
