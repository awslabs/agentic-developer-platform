"""Pinned Product SCIP fixtures with independently enumerated structural facts."""

import hashlib
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "images" / "ingestion"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from product_structure import source_bundle, structure_records
from adp_platform_common.understanding import MAX_UNDERSTANDING_RECORDS
from scip_proto.scip_pb2 import ROLE_DEFINITION, ROLE_IMPORT, Document, Index, Occurrence

from tests.unit.test_door_auth import identity, token  # noqa: F401


def fixture_index(source, target="r1"):
    index = Index()
    symbols = {
        "f": f"scip-python python fixture {target} src/a.py/f().",
        "g": f"scip-python python fixture {target} src/a.py/g().",
        "external": "scip-python python other 1.0 os/path/",
    }
    document = Document(relative_path="src/a.py")
    index.documents.append(document)
    for symbol, roles, position in [
        ("external", ROLE_IMPORT, [0, 7, 9]),
        ("f", ROLE_DEFINITION, [2, 4, 5]),
        ("g", 0, [3, 11, 12]),
        ("g", ROLE_DEFINITION, [5, 4, 5]),
    ]:
        occurrence = Occurrence(symbol=symbols[symbol], symbol_roles=roles, range=position)
        document.occurrences.append(occurrence)
    return index


def records_for(snapshot, index, *, product="product-one", tenant="tenant-one", asset="asset-one", revision="r1"):
    bundle, offsets = source_bundle(str(snapshot), [index])
    artifact = {"bucket": "fixture-bucket", "object_key": "fixture/structure",
                "version_id": "fixture-version", "sha256": hashlib.sha256(bundle).hexdigest()}
    records = structure_records([index], offsets, tenant_id=tenant, product_id=product,
                                asset_id=asset, source_revision=revision, artifact=artifact)
    return bundle, records


def test_producer_supports_inline_cap_and_refuses_overflow(tmp_path):
    index = Index()
    for number in range(MAX_UNDERSTANDING_RECORDS):
        name = f"module_{number}.py"
        (tmp_path / name).write_text("value = 1\n")
        index.documents.append(Document(relative_path=name))
    _, records = records_for(tmp_path, index)
    assert len(records) == MAX_UNDERSTANDING_RECORDS
    (tmp_path / "overflow.py").write_text("value = 2\n")
    index.documents.append(Document(relative_path="overflow.py"))
    with pytest.raises(ValueError, match="record count exceeds"):
        records_for(tmp_path, index)


class PublishedPool:
    def __init__(self, publications):
        self.publications = publications
        self.queries = []

    def getconn(self):
        return self

    def putconn(self, connection):
        assert connection is self

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def execute(self, sql, parameters):
        self.queries.append((sql, parameters))
        assert "asset.ingestion_attempt_id=p.attempt_id" in sql
        assert "asset.product_source IS NOT NULL" in sql
        assert "p.state='current'" in sql and "p.producer='structure'" in sql
        tenant, product, asset, attempt, record_limit = parameters
        assert record_limit == MAX_UNDERSTANDING_RECORDS + 1
        self.rows = [row for row in self.publications
                     if (row["tenant"], row["product"], row["asset"], row["attempt"])
                     == (tenant, product, asset, attempt) and row["current"]]
        self.description = [SimpleNamespace(name=name) for name in (
            "id", "source_revision", "source_hash", "producer_version", "configuration_revision",
            "binding_generation", "artifact_manifest", "record_id", "kind", "native_ref", "payload",
            "evidence_refs", "origin", "coverage", "from_id", "to_id", "relation_type")]

    def fetchall(self):
        return [tuple(row[field.name] for field in self.description) for row in self.rows]


class ScopedObjects:
    def __init__(self, objects):
        self.objects = objects
        self.requests = []

    def get_object(self, *, Bucket, Key, VersionId):
        self.requests.append((Bucket, Key, VersionId))
        body = self.objects[(Bucket, Key, VersionId)]
        return {"Body": io.BytesIO(body), "VersionId": VersionId}


def scoped_artifact(tenant, product, asset, attempt, revision, source_hash, bundle):
    return {
        "bucket": "fixture-bucket",
        "object_key": f"tenants/{tenant}/products/{product}/content/assets/{asset}/attempts/{attempt}/structure/{source_hash}.bin",
        "version_id": revision,
        "sha256": hashlib.sha256(bundle).hexdigest(),
    }


def test_known_structure_without_neptune(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.py").write_text(
        "import os\n\ndef f():\n    return g()\n\ndef g():\n    return 1\n")
    bundle, records = records_for(tmp_path, fixture_index(tmp_path))
    assert [(record["kind"], record["payload"]["type"]) for record in records] == [
        ("entity", "file"), ("entity", "symbol"), ("entity", "symbol"),
        ("entity", "import"), ("edge", "call"),
    ]
    assert [(record["payload"]["name"], record["payload"]["line"])
            for record in records if record["payload"]["type"] == "symbol"] == [("f", 3), ("g", 6)]
    spans = [bundle[ref["start"]:ref["end"]] for record in records for ref in record["evidence_refs"]]
    assert spans[1:] == [b"f", b"g", b"os", b"g"]
    assert records[-1]["relation_type"] == "calls"
    assert records[-1]["from_id"] == records[1]["record_id"]
    assert records[-1]["to_id"] == records[2]["record_id"]
    assert all(record["native_ref"]["native_revision"] == "r1" for record in records)
    assert all(record["coverage"]["dynamic_calls"] == "unknown" for record in records)


def test_unresolved_dynamic_calls_stay_unknown(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.py").write_text("def f():\n    return getattr(obj, name)()\n")
    index = Index()
    document = Document(relative_path="src/a.py")
    index.documents.append(document)
    occurrence = Occurrence(symbol="scip-python python fixture r1 src/a.py/f().",
                            symbol_roles=ROLE_DEFINITION, range=[0, 4, 5])
    document.occurrences.append(occurrence)
    _, records = records_for(tmp_path, index)
    assert not any(record["kind"] == "edge" for record in records)


def test_typescript_and_javascript_definition_spans(tmp_path):
    (tmp_path / "src").mkdir()
    sources = {"src/b.ts": "export function parse() { return 1; }\n",
               "src/c.js": "export function send() { return 1; }\n"}
    index = Index()
    for path, text in sources.items():
        (tmp_path / path).write_text(text)
        name = "parse" if path.endswith("ts") else "send"
        document = Document(relative_path=path)
        document.occurrences.append(Occurrence(
            symbol=f"scip-typescript npm fixture r1 {path}/{name}().",
            symbol_roles=ROLE_DEFINITION, range=[0, 16, 16 + len(name)]))
        index.documents.append(document)
    bundle, records = records_for(tmp_path, index)
    assert [record["payload"]["name"] for record in records if record["payload"]["type"] == "symbol"] == ["parse", "send"]
    assert [bundle[ref["start"]:ref["end"]] for record in records
            if record["payload"]["type"] == "symbol" for ref in record["evidence_refs"]] == [b"parse", b"send"]


@pytest.mark.parametrize("fault", [None, "links", "failed", "omitted", "missing-manifest", "missing-output", "duplicate"])
def test_product_producer_admits_only_versioned_attempt_artifact(tmp_path, monkeypatch, fault):
    import job_client
    from config import settings
    import product_structure_producer as producer
    from adp_platform_common.understanding import UnderstandingAdmission
    from capability_plan import hash_source
    from isolated_runner import IsolatedParseResult
    from parser_manifest import LanguageResult, ParseOutputManifest

    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.py").write_text(
        "import os\n\ndef f():\n    return g()\n\ndef g():\n    return 1\n")
    if fault == "links":
        (tmp_path / "src/alias.py").symlink_to("a.py")
        (tmp_path / "src/external.ts").symlink_to("/outside/admitted/source")
    plan = {"source_revision": "r1", "binding_generation": 3}
    job = {"context_plan": plan, "registry_asset_id": "asset-one", "ingestion_attempt_id": "attempt-one",
           "callback_grant": "fixture-grant", "source": "fixture/service"}
    monkeypatch.setattr(job_client, "job", lambda: job)
    monkeypatch.setattr(settings, "s3_bucket_name", "fixture-bucket")
    monkeypatch.setenv("INGESTION_SCOPE_VISIBILITY", "product")
    monkeypatch.setenv("INGESTION_SCOPE_TENANT_ID", "tenant-one")
    monkeypatch.setenv("INGESTION_SCOPE_PRODUCT_ID", "product-one")
    monkeypatch.setattr(producer, "StructuralSCIPReader", lambda path: fixture_index(tmp_path))
    manifest = ParseOutputManifest(invocation_id="attempt-one", asset_id="asset-one", attempt_id="attempt-one",
                                   languages=[LanguageResult(language="python", success=True, scip_path="python.scip")])
    parsed = IsolatedParseResult(status="complete", scip_files={"python": "validated.scip"}, output_manifest=manifest)
    if fault in {"failed", "omitted"}:
        (tmp_path / "src/b.ts").write_text("export const value = 1;\n")
        if fault == "failed":
            manifest.languages.append(LanguageResult(language="typescript", success=False, error="exited -9"))
    elif fault == "missing-manifest":
        parsed.output_manifest = None
    elif fault == "missing-output":
        parsed.scip_files = {"typescript": "wrong.scip"}
    elif fault == "duplicate":
        manifest.languages.append(manifest.languages[0])
    cleaned = []
    monkeypatch.setattr(parsed, "cleanup", lambda: cleaned.append(True))
    def parse(self, snapshot, *args, **kwargs):
        assert not any(path.is_symlink() for path in Path(snapshot).rglob("*"))
        assert Path(snapshot, "src/a.py").read_bytes() == (tmp_path / "src/a.py").read_bytes()
        return parsed

    monkeypatch.setattr(producer.IsolatedParserRunner, "run", parse)
    writes = {}

    class Objects:
        def put_object(self, **kwargs):
            writes.update(kwargs)

        def head_object(self, **kwargs):
            return {"ContentLength": len(writes["Body"]), "VersionId": "version-one"}

    monkeypatch.setattr(job_client, "ObjectClient", Objects)
    monkeypatch.setattr(producer, "ProductParserBackend", lambda **kwargs: object())
    monkeypatch.setattr(producer, "hash_source", hash_source)
    admitted = []

    def call(operation, arguments):
        assert operation == "understanding.admit"
        body = UnderstandingAdmission.model_validate(arguments)
        assert len(body.records) == 5
        assert all(record.native_ref.product_id == "product-one" for record in body.records)
        admitted.append(body)
        return {"publication_id": "publication-one"}

    monkeypatch.setattr(job_client, "call", call)
    if fault not in {None, "links"}:
        with pytest.raises(ValueError, match="Incomplete Product structural language coverage"):
            producer.produce_structure(
                snapshot=str(tmp_path), configuration_revision=7, producer_version="scip-v1",
                source_hash=hash_source(str(tmp_path)), dependencies={}, budget_seconds=100, checkpoint=None)
        assert not writes and not admitted
        assert cleaned == [True]
        return
    receipt = producer.produce_structure(
        snapshot=str(tmp_path), configuration_revision=7, producer_version="scip-v1",
        source_hash=hash_source(str(tmp_path)), dependencies={}, budget_seconds=100, checkpoint=None)
    assert receipt.verify()
    assert receipt.publication_id == "publication-one"
    assert receipt.analyzed_revision == "r1"
    assert writes["Key"].startswith("tenants/tenant-one/products/product-one/content/assets/asset-one/attempts/attempt-one/")
    assert hashlib.sha256(writes["Body"]).hexdigest() == admitted[0].artifacts[0].sha256
    if fault == "links":
        assert all(record.coverage == {"dynamic_calls": "unknown", "status": "partial", "omitted_source_symlinks": 2}
                   for record in admitted[0].records)


@pytest.mark.parametrize("record_count", [5, 1307, MAX_UNDERSTANDING_RECORDS, MAX_UNDERSTANDING_RECORDS + 1])
def test_independent_registrations(tmp_path, record_count):
    from door.acl import CallerPrincipal
    from door.structural_backend import read_product_structure

    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.py").write_text(
        "import os\n\ndef f():\n    return g()\n\ndef g():\n    return 1\n")
    products = ("product-one", "product-two")
    assets = ("00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002")
    attempts = ("00000000-0000-0000-0000-000000000011", "00000000-0000-0000-0000-000000000012")
    publications = []
    objects = {}
    for product, asset, attempt, revision in zip(products, assets, attempts, ("r1", "r2")):
        bundle, records = records_for(tmp_path, fixture_index(tmp_path, revision), product=product,
                                      asset=asset, revision=revision)
        records.extend({**records[0], "record_id": f"{records[0]['record_id']}-{index}"}
                       for index in range(record_count - len(records)))
        artifact = scoped_artifact("tenant-one", product, asset, attempt, revision, "a" * 64, bundle)
        objects[(artifact["bucket"], artifact["object_key"], artifact["version_id"])] = bundle
        for record in records:
            record["evidence_refs"] = [{**artifact, "start": ref["start"], "end": ref["end"]}
                                       for ref in record["evidence_refs"]]
            publications.append({
                "id": f"publication-{product}", "tenant": "tenant-one", "product": product,
                "asset": asset, "attempt": attempt, "current": True,
                "source_revision": revision, "source_hash": "a" * 64,
                "producer_version": "scip-v1", "configuration_revision": 1,
                "binding_generation": 1, "artifact_manifest": [artifact],
                **record,
            })
    pool = PublishedPool(publications)
    s3_client = ScopedObjects(objects)

    class ACL:
        def get_allowed_product_assets(self, principal, asset_ids):
            return {asset: attempt for asset, attempt, product in zip(assets, attempts, products)
                    if asset in asset_ids and principal.product_id == product}

    for product, asset, revision in zip(products, assets, ("r1", "r2")):
        principal = CallerPrincipal(owner_sub="member", tenant_id="tenant-one", product_id=product, run_bound=True)
        if record_count > MAX_UNDERSTANDING_RECORDS:
            with pytest.raises(HTTPException, match="exceeds limits"):
                read_product_structure(pool, ACL(), principal, product, asset, s3_client=s3_client, bucket="fixture-bucket")
            continue
        result = read_product_structure(pool, ACL(), principal, product, asset,
                                        s3_client=s3_client, bucket="fixture-bucket")
        assert result["source_revision"] == revision
        assert len(result["records"]) == record_count
        assert all(record["native_ref"]["product_id"] == product for record in result["records"])
        assert all(record["native_ref"]["native_revision"] == revision for record in result["records"])


def test_equal_symbol_names_do_not_join_scopes(tmp_path):
    from door.acl import CallerPrincipal
    from door.structural_backend import read_product_structure
    from fastapi import HTTPException
    import pytest

    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.py").write_text("def f():\n    return 1\n")
    index = Index()
    index.documents.append(Document(relative_path="src/a.py", occurrences=[
        Occurrence(symbol="scip-python python same 1 src/a.py/f().",
                   symbol_roles=ROLE_DEFINITION, range=[0, 4, 5])]))
    asset = "00000000-0000-0000-0000-000000000001"
    _, records_one = records_for(tmp_path, index, asset=asset)
    _, records_two = records_for(tmp_path, index, tenant="tenant-two", product="product-two", asset=asset)
    symbol_one = next(item for item in records_one if item["payload"]["type"] == "symbol")
    symbol_two = next(item for item in records_two if item["payload"]["type"] == "symbol")
    assert symbol_one["payload"]["name"] == symbol_two["payload"]["name"] == "f"
    assert symbol_one["record_id"] != symbol_two["record_id"]
    personal = CallerPrincipal(owner_sub="member", tenant_id="tenant-one", product_id="", run_bound=True)
    with pytest.raises(HTTPException) as denied:
        read_product_structure(PublishedPool([]), object(), personal, "product-one", asset,
                               s3_client=ScopedObjects({}), bucket="fixture-bucket")
    assert denied.value.status_code == 404


def test_no_legacy_fallback_on_missing_or_revoked_source(tmp_path):
    from door.acl import CallerPrincipal
    from door.structural_backend import read_product_structure

    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.py").write_text("def f():\n    return 1\n")
    index = Index()
    index.documents.append(Document(relative_path="src/a.py", occurrences=[
        Occurrence(symbol="scip-python python same 1 src/a.py/f().",
                   symbol_roles=ROLE_DEFINITION, range=[0, 4, 5])]))
    asset = "00000000-0000-0000-0000-000000000001"
    attempt = "00000000-0000-0000-0000-000000000002"
    bundle, records = records_for(tmp_path, index, asset=asset)
    artifact = scoped_artifact("tenant-one", "product-one", asset, attempt, "r1", "a" * 64, bundle)
    record = records[1]
    record["evidence_refs"] = [{**artifact, "start": ref["start"], "end": ref["end"]}
                               for ref in record["evidence_refs"]]
    row = {"tenant": "tenant-one", "product": "product-one", "asset": asset, "attempt": attempt,
           "current": True, "id": "publication-one", "source_revision": "r1", "source_hash": "a" * 64,
           "producer_version": "scip-v1", "configuration_revision": 1, "binding_generation": 1,
           "artifact_manifest": [artifact], **record}
    principal = CallerPrincipal(owner_sub="member", tenant_id="tenant-one", product_id="product-one", run_bound=True)

    class ACL:
        allowed = True

        def get_allowed_product_assets(self, caller, asset_ids):
            return {asset: attempt} if self.allowed else {}

    acl = ACL()
    legacy = ("fixture-bucket", "code-indexes/org-repo.json", "old-version")
    s3_client = ScopedObjects({legacy: b"private legacy structure"})

    def read(pool):
        return read_product_structure(pool, acl, principal, "product-one", asset,
                                      s3_client=s3_client, bucket="fixture-bucket")

    with pytest.raises(HTTPException) as missing_entry:
        read(PublishedPool([]))
    assert missing_entry.value.status_code == 404
    assert not s3_client.requests
    with pytest.raises(HTTPException) as missing_artifact:
        read(PublishedPool([row]))
    assert missing_artifact.value.status_code == 503
    assert s3_client.requests == [(artifact["bucket"], artifact["object_key"], artifact["version_id"])]
    s3_client.objects[(artifact["bucket"], artifact["object_key"], artifact["version_id"])] = b"tampered"
    with pytest.raises(HTTPException) as wrong_digest:
        read(PublishedPool([row]))
    assert wrong_digest.value.status_code == 503
    acl.allowed = False
    s3_client.requests.clear()
    with pytest.raises(HTTPException) as revoked:
        read(PublishedPool([row]))
    assert revoked.value.status_code == 404
    assert not s3_client.requests
    s3_client.objects[(artifact["bucket"], artifact["object_key"], artifact["version_id"])] = bundle
    acl.allowed = True
    calls = 0

    def revoke_during_read(caller, asset_ids):
        nonlocal calls
        calls += 1
        return {asset: attempt} if calls == 1 else {}

    acl.get_allowed_product_assets = revoke_during_read
    with pytest.raises(HTTPException) as interrupted:
        read(PublishedPool([row]))
    assert interrupted.value.status_code == 404
    assert s3_client.requests == [(artifact["bucket"], artifact["object_key"], artifact["version_id"])]


@pytest.mark.asyncio
async def test_current_source_grant_revocation(tmp_path, monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "gateway"))
    from src.agentauth.product_knowledge import authorize_product_structure

    row = {"product_source": {"binding_id": "binding-one", "binding_generation": 1},
           "metadata": {"context_plan": {"binding_generation": 1, "source_revision": "r1"}}}

    class Database:
        async def execute(self, query, params):
            assert "status IN ('complete','partial')" in str(query)
            assert (params["tenant"], params["product"]) == ("tenant-one", "product-one")
            return self

        def mappings(self):
            return self

        def one_or_none(self):
            return row or None

    async def current(db, tenant, product, grant):
        assert grant == row["product_source"]
        return SimpleNamespace(binding=SimpleNamespace(generation=1, observed={"source_revision": "r1"}))

    product_sources = SimpleNamespace(current_grant=current)
    monkeypatch.setitem(sys.modules, "src.knowledge.product_sources", product_sources)
    params = dict(tenant_id="tenant-one", product_id="product-one",
                  asset_id="00000000-0000-0000-0000-000000000001")
    await authorize_product_structure(Database(), object(), **params)
    row["metadata"]["context_plan"]["source_revision"] = "r2"
    with pytest.raises(HTTPException) as superseded:
        await authorize_product_structure(Database(), object(), **params)
    assert superseded.value.status_code == 404
    row["metadata"]["context_plan"]["source_revision"] = "r1"

    async def revoked(*args):
        raise HTTPException(404, "Product source no longer available")

    monkeypatch.setattr(product_sources, "current_grant", revoked)
    with pytest.raises(HTTPException) as denied:
        await authorize_product_structure(Database(), object(), **params)
    assert denied.value.status_code == 404
    row.clear()
    with pytest.raises(HTTPException) as removed:
        await authorize_product_structure(Database(), object(), **params)
    assert removed.value.status_code == 404


def _understand_fixture(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.py").write_text("import os\n\ndef f():\n    return g()\n\ndef g():\n    return 1\n")
    (tmp_path / "src/b.py").write_text("def f():\n    return 2\n")
    index = fixture_index(tmp_path)
    document = Document(relative_path="src/b.py")
    document.occurrences.append(Occurrence(
        symbol="scip-python python fixture r1 src/b.py/f().",
        symbol_roles=ROLE_DEFINITION, range=[0, 4, 5],
    ))
    index.documents.append(document)
    product = "00000000-0000-0000-0000-000000000010"
    asset = "00000000-0000-0000-0000-000000000011"
    attempt = "00000000-0000-0000-0000-000000000012"
    bundle, records = records_for(tmp_path, index, product=product, asset=asset)
    artifact = scoped_artifact("tenant-one", product, asset, attempt, "r1", "a" * 64, bundle)
    rows = []
    for record in records:
        record["evidence_refs"] = [{**artifact, "start": ref["start"], "end": ref["end"]}
                                   for ref in record["evidence_refs"]]
        rows.append({"tenant": "tenant-one", "product": product, "asset": asset, "attempt": attempt,
                     "current": True, "id": "publication-one", "source_revision": "r1", "source_hash": "a" * 64,
                     "producer_version": "scip-v1", "configuration_revision": 1, "binding_generation": 1,
                     "artifact_manifest": [artifact], **record})

    class ACL:
        def get_allowed_product_assets(self, principal, asset_ids):
            return {asset: attempt} if principal.product_id == product and asset in asset_ids else {}

    objects = ScopedObjects({(artifact["bucket"], artifact["object_key"], artifact["version_id"]): bundle})
    return product, asset, PublishedPool(rows), ACL(), objects


def test_disambiguation_bounds_and_compatibility(tmp_path):
    from door.acl import CallerPrincipal
    from door.structural_backend import read_product_structure, understand_product_structure

    product, asset, pool, acl, objects = _understand_fixture(tmp_path)
    principal = CallerPrincipal(owner_sub="member", tenant_id="tenant-one", product_id=product, run_bound=True)
    publication = read_product_structure(pool, acl, principal, product, asset,
                                         s3_client=objects, bucket="fixture-bucket")
    ambiguous = understand_product_structure(publication, "f")
    assert ambiguous["status"] == "ambiguous"
    assert ambiguous["total_candidates"] == 2
    assert {candidate["file"] for candidate in ambiguous["candidates"]} == {"src/a.py", "src/b.py"}
    assert not ambiguous["calls"]
    assert understand_product_structure(publication, "f", max_nodes=1)["truncated"] is True
    selected = understand_product_structure(publication, "src/a.py::f")
    assert selected["status"] == "ok"
    assert {definition["name"] for definition in selected["definitions"]} == {"f", "g"}
    assert [call["line"] for call in selected["calls"]] == [4]
    assert selected["imports"][0]["symbol"] == "scip-python python other 1.0 os/path/"
    assert selected["source_revision"] == "r1"
    assert selected["coverage"]["dynamic_calls"] == "unknown"
    assert understand_product_structure(publication, selected["definitions"][0]["record_id"])["status"] == "ok"
    assert understand_product_structure(publication, "src/b.py")["definitions"][0]["type"] == "file"
    assert understand_product_structure(publication, "missing")["status"] == "not_found"
    with pytest.raises(HTTPException) as wrong_product:
        read_product_structure(pool, acl, principal, "00000000-0000-0000-0000-000000000099", asset,
                               s3_client=objects, bucket="fixture-bucket")
    assert wrong_product.value.status_code == 404


def test_graph_disabled_traversal_is_bounded(tmp_path):
    from door.acl import CallerPrincipal
    from door.structural_backend import read_product_structure, understand_product_structure

    product, asset, pool, acl, objects = _understand_fixture(tmp_path)
    principal = CallerPrincipal(owner_sub="member", tenant_id="tenant-one", product_id=product, run_bound=True)
    publication = read_product_structure(pool, acl, principal, product, asset,
                                         s3_client=objects, bucket="fixture-bucket")
    assert understand_product_structure(publication, "src/a.py::f", max_depth=0)["truncated"] is True
    limited = understand_product_structure(publication, "src/a.py::f", max_nodes=1)
    assert limited["truncated"] is True
    assert len(limited["definitions"]) == 1
    assert limited["calls"] == []
    edge = next(record for record in publication["records"] if record["kind"] == "edge")
    publication["records"].append({**edge, "record_id": edge["record_id"] + "-reverse",
                                   "from_id": edge["to_id"], "to_id": edge["from_id"]})
    cycle = understand_product_structure(publication, "src/a.py::f", max_depth=8)
    assert len(cycle["definitions"]) == 2
    assert len(cycle["calls"]) == 2
    assert cycle["truncated"] is False
    for bounds in ({"max_nodes": 0}, {"max_depth": 9}, {"max_nodes": True}):
        with pytest.raises(ValueError):
            understand_product_structure(publication, "src/a.py::f", **bounds)


@pytest.mark.asyncio
@pytest.mark.door_auth
async def test_product_structure_rest_and_mcp_transport(tmp_path, monkeypatch, identity):  # noqa: F811
    import httpx
    from door import mcp_app, server
    from door.acl import SearchHit

    product, asset, pool, acl, objects = _understand_fixture(tmp_path)
    monkeypatch.setattr(server.state, "db_pool", pool)
    monkeypatch.setattr(server.state, "acl_store", acl)
    monkeypatch.setattr(server.state, "s3_client", objects)
    monkeypatch.setattr(server.config, "s3_bucket", "fixture-bucket")
    monkeypatch.setattr(server.config, "neptune_enabled", False)
    monkeypatch.setattr(mcp_app.mcp_server, "_session_manager", None)
    mount = next(route for route in server.app.routes if getattr(route, "path", None) == "/mcp")
    monkeypatch.setattr(mount, "app", mcp_app.mcp_server.streamable_http_app())

    async def invoke(client, path, arguments, *, signed_product=product):
        packet = {"name": "understand", "arguments": arguments}
        if path == "/mcp/":
            packet = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": packet}
        body = json.dumps(packet).encode()
        response = await client.post(path, content=body, headers={
            "x-adp-door-identity": token(identity, path=path, body=body, product_id=signed_product,
                                         tenant_id="tenant-one"),
            "accept": "application/json, text/event-stream", "content-type": "application/json",
        })
        assert response.status_code == 200
        if path == "/call":
            return response.json()
        rpc = response.json() if response.headers["content-type"].startswith("application/json") else next(
            json.loads(line[5:].strip()) for line in response.text.splitlines() if line.startswith("data:"))
        assert rpc["result"]["isError"] is False
        return json.loads(rpc["result"]["content"][0]["text"])

    async with (mcp_app.mcp_server.session_manager.run(),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://localhost") as client):
        arguments = {"product_id": product, "asset_id": asset, "target": "src/a.py::f", "max_nodes": 1}
        for path in ("/call", "/mcp/"):
            result = await invoke(client, path, arguments)
            assert result.get("status") == "ok", result
            assert result["truncated"] is True
            assert len(result["definitions"]) == 1
            assert result["source_revision"] == "r1"
            ambiguous = await invoke(client, path, {**arguments, "target": "f"})
            assert ambiguous["status"] == "ambiguous" and ambiguous["truncated"] is True
        response = await invoke(client, "/call", arguments, signed_product="00000000-0000-0000-0000-000000000099")
        assert response["code"] == "product_access_denied"
        assert all("code-indexes/" not in request[1] for request in objects.requests)

        objects.objects[("fixture-bucket", "code-indexes/org-repo.json", "old-version")] = b"protected legacy"
        requests_before_revocation = len(objects.requests)
        monkeypatch.setattr(acl, "get_allowed_product_assets", lambda caller, assets: {})
        for path in ("/call", "/mcp/"):
            revoked = await invoke(client, path, arguments)
            assert revoked["code"] == "product_structure_not_found"
        assert len(objects.requests) == requests_before_revocation

        acl.get_allowed_repos = lambda caller: {"org/repo"}

        async def legacy_understand(*args, **kwargs):
            return [SearchHit("org/repo", {"symbol": "f", "file": "src/a.py"})]

        monkeypatch.setattr(server, "understand", legacy_understand)
        personal = {"name": "understand", "arguments": {"target": "org/repo::f"}}
        body = json.dumps(personal).encode()
        response = await client.post("/call", content=body, headers={
            "x-adp-door-identity": token(identity, body=body, tenant_id="tenant-one"),
        })
        assert response.status_code == 200
        assert response.json() == {"target": "org/repo::f", "summary": "Found 1 definition(s) for 'org/repo::f'",
                                   "definitions": [{"symbol": "f", "file": "src/a.py"}]}


def test_cached_publication_retains_its_original_versioned_evidence(tmp_path):
    from door.acl import CallerPrincipal
    from door.structural_backend import read_product_structure

    product, asset, pool, acl, objects = _understand_fixture(tmp_path)
    current_attempt = "00000000-0000-0000-0000-000000000099"
    for row in pool.publications:
        row["attempt"] = current_attempt
    acl.get_allowed_product_assets = lambda principal, assets: {asset: current_attempt}
    principal = CallerPrincipal(owner_sub="member", tenant_id="tenant-one", product_id=product, run_bound=True)
    result = read_product_structure(
        pool, acl, principal, product, asset, s3_client=objects, bucket="fixture-bucket"
    )
    assert result["records"]
    assert all(
        "/attempts/00000000-0000-0000-0000-000000000012/" in ref["object_key"]
        for row in result["records"]
        for ref in row["evidence_refs"]
    )
    assert objects.requests
