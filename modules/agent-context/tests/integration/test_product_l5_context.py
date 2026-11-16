"""Bounded local L5 consumer and Product admission contract checks."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, Response
from starlette.requests import Request

from adp_platform_common.l5_contributions.contract import KINDS, digest, storage_key
from adp_platform_common.l5_contributions.engine import Consumer, Unavailable
from adp_platform_common.l5_contributions.projection import summary_record
from adp_platform_common.understanding import L5UnderstandingAdmission


class Store:
    def __init__(self):
        self.records = {}

    async def read(self, key):
        record, revision = self.records.get(key, (None, 0))
        return deepcopy(record), revision

    async def compare_and_set(self, key, revision, record):
        if self.records.get(key, (None, 0))[1] != revision:
            return False
        self.records[key] = deepcopy(record), revision + 1
        return True


class Rows:
    def __init__(self, records=()):
        self.records = list(records)

    def mappings(self):
        return self

    def first(self):
        return self.records[0] if self.records else None

    def all(self):
        return self.records


class AdmissionDatabase:
    def __init__(self, native):
        self.native = native
        self.publications = {}
        self.records = {}

    async def execute(self, statement, parameters):
        import json

        sql = str(statement)
        if "SELECT document FROM l5_contribution_records" in sql:
            return Rows([{"document": self.native[parameters["key"]]}])
        if "SELECT id, artifact_manifest FROM understanding_publications" in sql:
            match = self.publications.get(parameters["key"])
            return Rows([{"id": match["id"], "artifact_manifest": match["manifest"]}] if match else [])
        if "SELECT record_id, kind, record_revision" in sql:
            return Rows(self.records.get(parameters["publication"], []))
        if "SELECT id FROM understanding_publications" in sql:
            return Rows()
        if "INSERT INTO understanding_publications" in sql:
            self.publications[parameters["key"]] = {
                "id": parameters["id"], "manifest": json.loads(parameters["manifest"]),
            }
            return Rows()
        if "INSERT INTO understanding_records" in sql:
            self.records.setdefault(parameters["publication"], []).append({
                "record_id": parameters["record"], "kind": parameters["kind"],
                "record_revision": parameters["revision"], "native_ref": json.loads(parameters["native"]),
                "payload": json.loads(parameters["payload"]), "evidence_refs": json.loads(parameters["evidence"]),
                "origin": parameters["origin"], "coverage": json.loads(parameters["coverage"]),
                "from_id": parameters["from_id"], "to_id": parameters["to_id"],
                "relation_type": parameters["relation_type"],
            })
            return Rows()
        raise AssertionError(sql)


class DoorPool:
    def __init__(self, row, *, tenant_id, product_id):
        self.row = row
        self.tenant_id = tenant_id
        self.product_id = product_id

    def getconn(self):
        return self

    def putconn(self, connection):
        assert connection is self

    def rollback(self):
        pass

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, error_type, error, traceback):
        return False

    def execute(self, statement, parameters):
        assert "FOR SHARE OF p,native" in statement
        self.selected = parameters[:2] == (self.tenant_id, self.product_id)
        self.description = [SimpleNamespace(name=name) for name in self.row]

    def fetchall(self):
        return [tuple(self.row.values())] if self.selected else []


def example_result(kind, *, tenant_id="tenant-one", product_id="product-one"):
    scope = {"tenant_id": tenant_id, "product_id": product_id, "project_id": "project-one",
             "relationship_revision": "1", "owner_id": "owner-one", "visibility": "product_team"}
    reference = {"tenant_id": tenant_id, "project_id": "project-one", "source_connection_id": "connection-one",
                 "record_type": kind, "record_id": "result-one", "record_revision": "1"}
    payload = {"schema_version": "1.0", "kind": kind, "scope": scope, "result_ref": reference,
               "contribution_id": "contribution-one", "run_id": "run-one", "result": {"observed_at": "2026-01-01T00:00:00Z"}}
    key = storage_key(scope, reference, "product-context", "1.0")
    authority = {"scope": scope, "result_ref": reference, "destination": "product-context",
                 "contribution_id": "contribution-one", "contribution_hash": digest(payload),
                 "run_id": "run-one", "kind": kind, "storage_key": key}
    run = SimpleNamespace(product_id=product_id, tenant_id=tenant_id, run_id="run-one",
                          binding_generation=1, configuration_revision=1)
    publication = SimpleNamespace(payload=payload, destination="product-context", schema_version="1.0",
                                  publication_id="contribution-one", contribution_hash=digest(payload))
    return payload, authority, run, publication


@pytest.mark.asyncio
async def test_five_kind_replay_and_lineage():
    from src.knowledge.understanding_l5 import admit

    store = Store()
    consumer = Consumer(store, lambda authority: authorized(authority))
    database = AdmissionDatabase({})
    for kind in sorted(KINDS):
        for revision in ("1", "2"):
            scope = {"tenant_id": "tenant-one", "product_id": "product-one", "project_id": "project-one",
                     "relationship_revision": "1", "owner_id": "member-one", "visibility": "product_team"}
            reference = {"tenant_id": "tenant-one", "project_id": "project-one",
                         "source_connection_id": "connection-one", "record_type": kind,
                         "record_id": kind + "-result", "record_revision": revision}
            key = storage_key(scope, reference, "product-context", "1.0")
            payload = {"schema_version": "1.0", "kind": kind, "scope": scope, "result_ref": reference,
                       "contribution_id": kind + "-" + revision, "run_id": kind + "-run-" + revision,
                       "source_refs": [{"record_id": "pinned-source"}],
                       "evidence_refs": [{"kind": "native", "artifact": {"version": revision}}],
                       "result": {"findings": [{"claim": "observed", "confidence": "medium"}],
                                  "recommendations": [{"title": "keep revision " + revision}],
                                  "limitations": ["source_only"], "coverage": ["source-only"],
                                  "observed_at": "2026-01-01T00:00:00Z"},
                       "claims": [{"claim": "observed", "validation": "verified"}],
                       "cost": {"amount": revision}, "goal": "migrate", "observed_at": "2026-01-01T00:00:00Z"}
            authority = {"scope": scope, "result_ref": reference, "destination": "product-context",
                         "contribution_id": payload["contribution_id"], "contribution_hash": digest(payload),
                         "run_id": payload["run_id"], "kind": kind, "storage_key": key}
            first = await consumer.admit(payload, authority)
            assert await consumer.admit(payload, authority) == first
            native, native_revision = await store.read(key)
            assert native_revision == 1
            database.native[key] = native
            body = L5UnderstandingAdmission(contribution_id=payload["contribution_id"])
            run = SimpleNamespace(product_id="product-one", tenant_id="tenant-one", run_id=payload["run_id"],
                                  binding_generation=1, configuration_revision=1)
            publication = SimpleNamespace(payload=payload, destination="product-context", schema_version="1.0",
                                          publication_id=payload["contribution_id"], contribution_hash=digest(payload))
            admitted = await admit(database, run, publication, body, "tenant-one", "product-one")
            assert await admit(database, run, publication, body, "tenant-one", "product-one") == admitted
            record = database.records[database.publications[key]["id"]][0]
            expected = summary_record(payload, first, key)
            assert record["payload"] == expected.payload
            assert record["evidence_refs"] == [ref.model_dump() for ref in expected.evidence_refs]
            assert record["native_ref"]["native_revision"] == revision
            assert record["payload"]["source_refs"] == payload["source_refs"]
            assert record["payload"]["observed_at"] == "2026-01-01T00:00:00Z"
            assert record["coverage"] == {"native": ["source-only"]}
            summary = record["payload"]["summary"]
            if kind == "security_result":
                assert summary["findings"] == [{"claim": "observed", "validation": "verified"}]
            elif kind == "devops_result":
                assert summary["findings"] == [{"claim": "observed", "confidence": "medium"}]
            elif kind == "finops_cost_result":
                assert summary["cost"] == {"amount": revision}
            elif kind == "transform_result":
                assert summary["goal"] == "migrate"
            else:
                assert summary["recommendations"] == [{"title": "keep revision " + revision}]
                assert summary["limitations"] == ["source_only"]
    assert len(database.publications) == len(KINDS) * 2
    assert len(database.records) == len(KINDS) * 2


async def authorized(authority):
    return True


def test_devops_unverified_export_fails_closed():
    from adp_platform_common.l5_contributions.projection import CAPABILITIES

    scope = {"tenant_id": "tenant-one", "product_id": "product-one", "project_id": "project-one"}
    payload = {"kind": "devops_result", "scope": scope,
               "result_ref": {"record_id": "result-one", "record_revision": "1"},
               "result": {"findings": [{"claim": "observed", "confidence": 0.6}],
                          "topology": {"status": "available", "content_ref": {"secret": "opaque"}},
                          "native_assets": [{"asset_id": "memory-one", "version": "v1", "kind": "memory",
                                             "status": "available", "content_ref": {"secret": "opaque"}}]}}
    receipt = {"receipt_id": "receipt-one", "contribution_hash": digest(payload)}
    result = summary_record(payload, receipt, "a" * 64)
    assert result.payload["summary"]["findings"] == [{"claim": "observed", "confidence": 0.6}]
    assert result.payload["summary"]["topology"] == {
        "status": "unavailable", "reason": "native_export_unqualified",
    }
    assert result.payload["summary"]["native_assets"] == [{
        "asset_id": "memory-one", "version": "v1", "kind": "memory", "status": "unavailable",
        "reason": "native_export_unqualified",
    }]
    assert result.payload["capabilities"]["export"] == "unavailable"
    assert set(CAPABILITIES) == KINDS


@pytest.mark.asyncio
async def test_read_deduplication_and_unavailable_exports(monkeypatch):
    monkeypatch.setenv("TESTING", "1")
    monkeypatch.setenv("BG_TOKEN_SECRET_KEY", "synthetic-test-key-only")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    from src.knowledge import understanding_l5_reads as reads
    from src.knowledge import understanding_routes as routes

    scope = {"tenant_id": "tenant-one", "product_id": "product-one", "project_id": "project-one"}
    reference = {"tenant_id": "tenant-one", "project_id": "project-one",
                 "source_connection_id": "connection-one", "record_type": "devops_result",
                 "record_id": "result-one", "record_revision": "1"}
    payload = {"kind": "devops_result", "scope": scope, "result_ref": reference,
               "contribution_id": "contribution-one", "run_id": "run-one",
               "result": {"findings": [{"claim": "pinned finding", "confidence": "medium"}],
                          "topology": {"status": "unavailable", "reason": "native_export_unqualified"}}}
    authority = {"scope": scope, "result_ref": reference, "destination": "product-context",
                 "contribution_id": payload["contribution_id"], "contribution_hash": digest(payload),
                 "run_id": "run-one", "kind": "devops_result"}
    receipt = Consumer._receipt({**authority, "payload": payload})
    publication = SimpleNamespace(payload=payload, receipt=receipt, contribution_hash=digest(payload),
                                  destination="product-context", schema_version="1.0", result_id="result-one")
    run = SimpleNamespace(product_id="product-one", project_id="project-one", tenant_id="tenant-one",
                          service_id="devops", run_id="run-one")
    actor = SimpleNamespace(org_id="tenant-one", account_type="human")
    current = AsyncMock(return_value=(run, publication))
    monkeypatch.setattr(reads, "current", current)
    monkeypatch.setattr(reads, "snapshot", lambda checked_run, checked_publication:
                        (checked_run.run_id, checked_publication.contribution_hash))
    detail = {"result_id": "result-one", "revision": 1, "run_id": "run-one", "scope": scope,
              "finding_count": 1, "coverage": {"status": "partial"}, "observed_at": "2026-01-01T00:00:00Z"}
    store = SimpleNamespace(get=AsyncMock(return_value=detail))
    monkeypatch.setattr(reads, "GatewayConfigurationBackend", lambda db, user: SimpleNamespace(
        result_store=AsyncMock(return_value=store)))
    published = AsyncMock(return_value={**payload, "contribution_hash": digest(payload)})
    database = object()

    same = await reads.read_comparison(database, actor, "product-one", "contribution-one",
                                       publication_reader=published)
    assert same["entries"][0]["publication"]["native_citation"] == "devops_result:result-one@1"
    assert same["detail_status"] == "available"
    assert len(same["entries"]) == 1
    assert same["entries"][0]["native_revision"] == "1"
    assert same["entries"][0]["publication"]["summary"]["findings"][0]["claim"] == "pinned finding"
    assert same["entries"][0]["service"]["summary"]["finding_count"] == 1
    assert same["entries"][0]["publication"]["summary"]["topology"]["status"] == "unavailable"
    assert same["capabilities"]["export"] == "unavailable"
    assert current.await_count == 2
    store.get.assert_awaited_with("result-one")

    store.get.return_value = {**detail, "revision": 2, "finding_count": 3}
    distinct = await reads.read_comparison(database, actor, "product-one", "contribution-one",
                                           publication_reader=published)
    assert [item["native_revision"] for item in distinct["entries"]] == ["1", "2"]
    assert distinct["entries"][0]["publication"]["summary"]["findings"][0]["claim"] == "pinned finding"
    assert distinct["entries"][1]["service"]["summary"]["finding_count"] == 3

    store.get.side_effect = HTTPException(404)
    unavailable = await reads.read_comparison(database, actor, "product-one", "contribution-one",
                                              publication_reader=published)
    assert unavailable["detail_status"] == "unavailable"
    assert unavailable["entries"] == [unavailable["entries"][0]]
    assert "service" not in unavailable["entries"][0]
    store.get.side_effect = None

    published.reset_mock()
    published.side_effect = [{**payload, "contribution_hash": digest(payload)}, HTTPException(404, "tombstoned")]
    with pytest.raises(HTTPException) as native_revoked:
        await reads.read_comparison(database, actor, "product-one", "contribution-one",
                                    publication_reader=published)
    assert native_revoked.value.status_code == 404
    assert published.await_count == 2

    require_product = AsyncMock()
    monkeypatch.setattr(routes, "require_product_access", require_product)
    monkeypatch.setattr(reads, "read_comparison", AsyncMock(return_value=same))
    response = Response()
    assert await routes.get_l5_service_read("product-one", "contribution-one", response, database, actor) == same
    require_product.assert_awaited_once_with(database, actor, "product-one", lock=True)
    assert response.headers["Cache-Control"] == "no-store"
    with pytest.raises(HTTPException) as refused:
        await routes.get_l5_service_read("product-one", "contribution-one", Response(), database,
                                         SimpleNamespace(org_id="tenant-one", account_type="service"))
    assert refused.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(KINDS))
async def test_invalidation_and_task_scope(kind):
    from src.knowledge.understanding_l5 import admit
    from door.acl import CallerPrincipal
    from door.understanding import read_l5_record

    payload, authority, run, publication = example_result(kind)
    key = authority["storage_key"]
    body = L5UnderstandingAdmission(contribution_id="contribution-one")
    store = Store()
    consumer = Consumer(store, authorized)
    tombstone = {**authority, "watermark": 1}

    await consumer.invalidate({"invalidation_watermark": 1}, tombstone)
    with pytest.raises(Unavailable):
        await consumer.admit(payload, authority)
    database = AdmissionDatabase({key: (await store.read(key))[0]})
    with pytest.raises(HTTPException) as before_index:
        await admit(database, run, publication, body, "tenant-one", "product-one")
    assert before_index.value.status_code == 404
    assert not database.publications

    store = Store()
    consumer = Consumer(store, authorized)
    receipt = await consumer.admit(payload, authority)
    database.native[key] = (await store.read(key))[0]
    admitted = await admit(database, run, publication, body, "tenant-one", "product-one")
    record = database.records[database.publications[key]["id"]][0]
    row = {"source_revision": "1", "source_hash": digest(payload), "producer": kind,
           "producer_version": receipt["consumer_revision"], "configuration_revision": 1,
           "artifact_manifest": database.publications[key]["manifest"],
           **record, "native_document": database.native[key]}
    pool = DoorPool(row, tenant_id="tenant-one", product_id="product-one")
    principal = CallerPrincipal(github_login="owner-one", tenant_id="tenant-one", product_id="product-one",
                                owner_sub="owner-one", run_bound=True)
    source = {"record_key": key, "binding_generation": 1, "configuration_revision": 1,
              "contribution_hash": digest(payload)}
    assert read_l5_record(pool, principal, "product-one", key, "l5:" + key, source)["payload"]["service_kind"] == kind

    await consumer.invalidate({"invalidation_watermark": 1}, tombstone)
    database.native[key] = (await store.read(key))[0]
    pool.row["native_document"] = database.native[key]
    with pytest.raises(Unavailable):
        await consumer.read(authority, projection=True)
    with pytest.raises(Unavailable):
        await consumer.admit(payload, authority)
    with pytest.raises(HTTPException) as after_index:
        await admit(database, run, publication, body, "tenant-one", "product-one")
    assert after_index.value.status_code == 404
    with pytest.raises(HTTPException) as cached:
        read_l5_record(pool, principal, "product-one", key, "l5:" + key, source)
    assert cached.value.status_code == 404
    assert database.records[database.publications[key]["id"]] == [record]
    assert admitted["state"] == "admitted"


@pytest.mark.asyncio
async def test_cross_product_and_revoked_task_release(monkeypatch):
    monkeypatch.setenv("TESTING", "1")
    monkeypatch.setenv("BG_TOKEN_SECRET_KEY", "synthetic-test-key-only")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    from src.knowledge import understanding_l5_reads as reads
    from door.acl import CallerPrincipal
    from door.understanding import read_l5_record

    payload, authority, run, publication = example_result("security_result")
    store = Store()
    consumer = Consumer(store, authorized)
    await consumer.admit(payload, authority)
    usage = {"scope": payload["scope"], "result_ref": payload["result_ref"],
             "contribution_id": "contribution-one", "task_id": "later-task", "actor_id": "owner-one",
             "citation": "security_result:result-one@1"}
    use_authority = {**authority, "task_id": "later-task", "actor_id": "owner-one", "usage": usage,
                     "source_task_id": "earlier-task", "action": "use"}
    usage_receipt = await consumer.use(usage, use_authority)
    assert usage_receipt["task_id"] == "later-task"
    assert await consumer.use(usage, use_authority, read_only=True) == usage_receipt

    async def revoked_task(assertion):
        return assertion.get("action") != "use"

    with pytest.raises(Unavailable):
        await Consumer(store, revoked_task).use(usage, use_authority, read_only=True)
    await consumer.invalidate({"invalidation_watermark": 1}, {**authority, "watermark": 1})
    with pytest.raises(Unavailable):
        await consumer.use(usage, use_authority, read_only=True)

    key = authority["storage_key"]
    record = summary_record(payload, Consumer._receipt({**authority, "payload": payload}), key)
    row = {"source_revision": "1", "source_hash": digest(payload), "producer": "security_result",
           "producer_version": "l5-consumer-v1", "configuration_revision": 1,
           "artifact_manifest": [], "record_id": record.record_id,
           "native_document": (await store.read(key))[0]}
    pool = DoorPool(row, tenant_id="tenant-one", product_id="product-one")
    source = {"record_key": key, "binding_generation": 1, "configuration_revision": 1,
              "contribution_hash": digest(payload)}
    foreign = CallerPrincipal(github_login="other", tenant_id="tenant-two", product_id="product-one",
                              owner_sub="other", run_bound=True)
    with pytest.raises(HTTPException) as cross_tenant:
        read_l5_record(pool, foreign, "product-one", key, record.record_id, source)
    assert cross_tenant.value.status_code == 404
    other_product = CallerPrincipal(github_login="other", tenant_id="tenant-one", product_id="product-two",
                                    owner_sub="other", run_bound=True)
    with pytest.raises(HTTPException) as cross_product:
        read_l5_record(pool, other_product, "product-one", key, record.record_id, source)
    assert cross_product.value.status_code == 404

    run = SimpleNamespace(product_id="product-one", tenant_id="tenant-one")
    publication = SimpleNamespace(payload=payload, contribution_hash=digest(payload),
                                  destination="product-context", schema_version="1.0", receipt=usage_receipt)
    monkeypatch.setattr(reads, "current", AsyncMock(return_value=(run, publication)))
    actor = SimpleNamespace(account_type="human", org_id="tenant-one")
    with pytest.raises(HTTPException) as denied_product:
        await reads.read_comparison(object(), actor, "product-two", "contribution-one",
                                    publication_reader=AsyncMock())
    assert denied_product.value.status_code == 404


@pytest.mark.asyncio
async def test_existing_result_to_later_task(monkeypatch):
    monkeypatch.setenv("TESTING", "1")
    monkeypatch.setenv("BG_TOKEN_SECRET_KEY", "synthetic-test-key-only")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    from src.internal import l5_consumer_routes
    from src.knowledge import understanding_l5_reads as reads
    from src.knowledge import understanding_routes as routes

    payload, authority, run, publication = example_result("security_result")
    payload["claims"] = [{"claim": "prior finding", "confidence": "medium"}]
    authority["contribution_hash"] = digest(payload)
    publication.payload = payload
    publication.contribution_hash = digest(payload)
    publication.result_id = "result-one"
    publication.result_version = 1
    run.project_id = "project-one"
    run.service_id = "security"
    store = Store()
    consumer = Consumer(store, authorized)
    publication.receipt = await consumer.admit(payload, authority)
    actor = SimpleNamespace(account_type="human", org_id="tenant-one", user_id="owner-one")
    current_actions = []

    async def current(db, principal, *, tenant_id, contribution_id, destination, action, task_id=None):
        assert principal is actor
        assert (tenant_id, contribution_id, destination) == ("tenant-one", "contribution-one", "product-context")
        if action == "use" and task_id != "later-task":
            raise HTTPException(404, "unqualified task")
        current_actions.append(action)
        return run, publication

    async def native_consumer(principal, selected, *, task_id=None, read_only=True):
        assert principal is actor and selected is publication
        if task_id is None:
            return await consumer.read(authority, projection=True)
        usage = {"scope": payload["scope"], "result_ref": payload["result_ref"],
                 "contribution_id": "contribution-one", "task_id": task_id, "actor_id": actor.user_id,
                 "citation": "security_result:result-one@1"}
        asserted = {**authority, "task_id": task_id, "actor_id": actor.user_id, "usage": usage,
                    "source_task_id": "earlier-task"}
        return await consumer.use(usage, asserted, read_only=read_only)

    monkeypatch.setattr(reads, "current", current)
    monkeypatch.setattr(reads, "snapshot", lambda checked_run, checked_publication:
                        (checked_run.run_id, checked_publication.contribution_hash))
    service = SimpleNamespace(get=AsyncMock(return_value={
        "result_id": "result-one", "run_id": "run-one", "scope": payload["scope"], "revision": 1,
        "finding_count": 1, "observed_at": "2026-01-01T00:00:00Z",
    }))
    monkeypatch.setattr(reads, "GatewayConfigurationBackend", lambda db, principal: SimpleNamespace(
        result_store=AsyncMock(return_value=service)))
    monkeypatch.setattr(l5_consumer_routes, "human_consumer_request", native_consumer)
    access = AsyncMock()
    monkeypatch.setattr(routes, "require_product_access", access)

    async def request_body():
        return {"type": "http.request", "body": b"{}", "more_body": False}

    route = "/agent-context/products/product-one/understanding/l5/contribution-one/tasks/later-task/use"
    database = object()
    first_response = Response()
    first = await routes.use_l5_for_later_task(
        "product-one", "contribution-one", "later-task",
        Request({"type": "http", "method": "POST", "path": route, "headers": []}, request_body),
        first_response, database, actor,
    )
    second = await routes.use_l5_for_later_task(
        "product-one", "contribution-one", "later-task",
        Request({"type": "http", "method": "POST", "path": route, "headers": []}, request_body),
        Response(), database, actor,
    )
    assert first == second
    assert first["readback"]["entries"][0]["publication"]["summary"]["findings"] == payload["claims"]
    assert first["readback"]["entries"][0]["service"]["summary"]["finding_count"] == 1
    assert first["usage_receipt"]["task_id"] == "later-task"
    assert first["usage_receipt"]["actor_id"] == "owner-one"
    assert first["usage_receipt"]["result_ref"] == payload["result_ref"]
    assert first["usage_receipt"]["citation"] == "security_result:result-one@1"
    assert first_response.headers["Cache-Control"] == "no-store"
    assert len(store.records) == 2
    assert set(current_actions) == {"read", "use"}
    assert current_actions.count("use") == 6
    assert service.get.await_count == 2
    assert access.await_count == 2
    assert any(route.path.endswith("/l5/{contribution_id}/tasks/{task_id}/use")
               for route in routes.l5_router.routes)

    async def forbidden_body():
        return {"type": "http.request", "body": b'{"submit": true}', "more_body": False}

    with pytest.raises(HTTPException) as invalid:
        await routes.use_l5_for_later_task(
            "product-one", "contribution-one", "later-task",
            Request({"type": "http", "method": "POST", "path": route, "headers": []}, forbidden_body),
            Response(), database, actor,
        )
    assert invalid.value.status_code == 404
    assert len(store.records) == 2
