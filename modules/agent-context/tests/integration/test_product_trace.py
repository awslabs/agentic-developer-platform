"""Independent expected paths through Product structural publications (SCN-01–04)."""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from door.acl import CallerPrincipal
from door.structural_backend import read_product_structure, trace_product_structure
from tests.integration.test_product_structure import PublishedPool, ScopedObjects, records_for, scoped_artifact
from scip_proto.scip_pb2 import ROLE_DEFINITION, Document, Index, Occurrence


def _known_path(tmp_path: Path):
    (tmp_path / "src").mkdir()
    source = ("def endpoint():\n    return handler()\n\n"
              "def handler():\n    return worker()\n\n"
              "def worker():\n    return data()\n\n"
              "def data():\n    return 1\n")
    (tmp_path / "src/feature.py").write_text(source)
    index = Index()
    document = Document(relative_path="src/feature.py")
    index.documents.append(document)
    for name, definition_line, call_line in (("endpoint", 0, None), ("handler", 3, 1),
                                              ("worker", 6, 4), ("data", 9, 7)):
        symbol = f"scip-python python fixture r1 src/feature.py/{name}()."
        document.occurrences.append(Occurrence(symbol=symbol, symbol_roles=ROLE_DEFINITION,
                                                range=[definition_line, 4, 4 + len(name)]))
        if call_line is not None:
            document.occurrences.append(Occurrence(symbol=symbol, range=[call_line, 11, 11 + len(name)]))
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
                     "current": True, "id": "publication-one", "source_revision": "r1",
                     "source_hash": "a" * 64, "producer_version": "scip-v1", "configuration_revision": 1,
                     "binding_generation": 1, "artifact_manifest": [artifact], **record})

    class ACL:
        def get_allowed_product_assets(self, principal, asset_ids):
            return {asset: attempt} if principal.product_id == product and asset in asset_ids else {}

    principal = CallerPrincipal(owner_sub="member", tenant_id="tenant-one", product_id=product, run_bound=True)
    objects = ScopedObjects({(artifact["bucket"], artifact["object_key"], artifact["version_id"]): bundle})
    publication = read_product_structure(PublishedPool(rows), ACL(), principal, product, asset,
                                         s3_client=objects, bucket="fixture-bucket")
    return publication, bundle


def test_known_feature_path(tmp_path):
    publication, bundle = _known_path(tmp_path)
    symbols = {record["payload"].get("name"): record["record_id"] for record in publication["records"]
               if record["kind"] == "entity"}
    assert sum(record["kind"] == "edge" for record in publication["records"]) == 3
    result = trace_product_structure([publication], symbols["endpoint"])
    assert result["status"] == "ok"
    assert result["truncated"] is False
    assert len(result["paths"]) == 1
    path = result["paths"][0]
    assert [entity["record_id"] for entity in path["entities"]] == [symbols[name] for name in
                                                                          ("endpoint", "handler", "worker", "data")]
    assert [edge["relation_type"] for edge in path["relationships"]] == ["calls"] * 3
    assert [bundle[edge["evidence_refs"][0]["start"]:edge["evidence_refs"][0]["end"]]
            for edge in path["relationships"]] == [b"handler", b"worker", b"data"]
    assert all(record["source_revision"] == "r1" and record["publication_id"] == "publication-one"
               and record["native_ref"]["native_revision"] == "r1"
               for record in [*path["entities"], *path["relationships"]])


@pytest.mark.parametrize("destination_name", [None, "data"])
@pytest.mark.parametrize("max_nodes", [4, 200])
def test_converging_paths_preserve_relationships(tmp_path, destination_name, max_nodes):
    publication, bundle = _known_path(tmp_path)
    symbols = {record["payload"].get("name"): record["record_id"] for record in publication["records"]
               if record["kind"] == "entity"}
    templates = {record["to_id"]: record for record in publication["records"] if record["kind"] == "edge"}
    publication["records"] = [record for record in publication["records"] if record["kind"] == "entity"]
    connections = {}
    for source, target in (("endpoint", "handler"), ("endpoint", "worker"),
                           ("handler", "data"), ("worker", "data")):
        edge = deepcopy(templates[symbols[target]])
        edge.update(record_id=edge["record_id"] + "-" + source, from_id=symbols[source])
        publication["records"].append(edge)
        connections[source, target] = edge
    destination = symbols[destination_name] if destination_name is not None else None
    result = trace_product_structure([publication], symbols["endpoint"],
                                     destination=destination, max_nodes=max_nodes)
    assert result["status"] == "ok"
    assert result["truncated"] is False
    assert result["coverage"]["entities_visited"] == 4
    assert result["coverage"]["cycles_skipped"] == 0
    expected = [("endpoint", "handler", "data"), ("endpoint", "worker", "data")]
    assert [[entity["record_id"] for entity in path["entities"]] for path in result["paths"]] == [
        [symbols[name] for name in names] for names in expected]
    for path, names in zip(result["paths"], expected):
        expected_edges = [{**connections[source, target], "publication_id": "publication-one", "source_revision": "r1"}
                          for source, target in zip(names, names[1:])]
        assert path["relationships"] == expected_edges
        assert [bundle[edge["evidence_refs"][0]["start"]:edge["evidence_refs"][0]["end"]]
                for edge in path["relationships"]] == [name.encode() for name in names[1:]]
    publication["records"].reverse()
    assert trace_product_structure([publication], symbols["endpoint"],
                                   destination=destination, max_nodes=max_nodes) == result
    assert trace_product_structure([publication], symbols["endpoint"], max_depth=1)["truncated"] is True
    assert trace_product_structure([publication], symbols["endpoint"], max_nodes=3)["truncated"] is True


def test_depth_limit_reports_omitted_converging_relationship(tmp_path):
    publication, _ = _known_path(tmp_path)
    symbols = {record["payload"].get("name"): record["record_id"] for record in publication["records"]
               if record["kind"] == "entity"}
    shortcut = deepcopy(next(record for record in publication["records"]
                             if record.get("to_id") == symbols["data"]))
    shortcut.update(record_id=shortcut["record_id"] + "-shortcut", from_id=symbols["endpoint"])
    publication["records"].append(shortcut)
    result = trace_product_structure([publication], symbols["endpoint"], max_depth=2)
    assert result["truncated"] is True
    assert result["coverage"]["cycles_skipped"] == 0
    assert result["coverage"]["entities_visited"] == 4
    assert [[entity["record_id"] for entity in path["entities"]] for path in result["paths"]] == [
        [symbols[name] for name in names] for names in (("endpoint", "data"), ("endpoint", "handler", "worker"))]


def test_converging_path_count_is_bounded(tmp_path):
    publication, _ = _known_path(tmp_path)
    template = next(record for record in publication["records"] if record["kind"] == "entity")
    edge_template = next(record for record in publication["records"] if record["kind"] == "edge")
    root = template["record_id"]
    publication["records"] = [template]
    previous = [root]
    for level in range(4):
        current = []
        for branch in range(6):
            entity = deepcopy(template)
            entity["record_id"] = f"{root}-level-{level}-branch-{branch}"
            current.append(entity["record_id"])
            publication["records"].append(entity)
            for predecessor_index, predecessor in enumerate(previous):
                edge = deepcopy(edge_template)
                edge.update(record_id=f"{edge['record_id']}-{level}-{branch}-{predecessor_index}",
                            from_id=predecessor, to_id=entity["record_id"])
                publication["records"].append(edge)
        previous = current
    result = trace_product_structure([publication], root, max_depth=4)
    assert result["truncated"] is True
    assert result["coverage"]["entities_visited"] == len({entity["record_id"] for path in result["paths"]
                                                        for entity in path["entities"]}) <= 25
    assert result["coverage"]["cycles_skipped"] == 0
    assert len(result["paths"]) == result["coverage"]["max_paths"] == 200
    publication["records"].reverse()
    assert trace_product_structure([publication], root, max_depth=4) == result


@pytest.mark.parametrize("missing_name", ["worker", "data"])
def test_target_only_unavailable_transition(tmp_path, missing_name):
    publication, _ = _known_path(tmp_path)
    symbols = {record["payload"].get("name"): record["record_id"] for record in publication["records"]
               if record["kind"] == "entity"}
    publication["records"] = [record for record in publication["records"]
                              if record["record_id"] != symbols[missing_name]]
    unavailable = next(record for record in publication["records"]
                       if record.get("to_id") == symbols[missing_name])
    unavailable["payload"] = {"name": "private-transition-payload"}
    unavailable["evidence_refs"] = [{**unavailable["evidence_refs"][0], "object_key": "private-evidence"}]
    result = trace_product_structure([publication], symbols["endpoint"])
    assert result["status"] == "partial"
    assert result["gaps"] == [{"after_id": unavailable["from_id"], "reason": "missing_transition"}]
    assert result["paths"][0]["entities"][-1]["record_id"] == unavailable["from_id"]
    assert result["truncated"] is False
    assert symbols[missing_name] not in str(result)
    assert unavailable["record_id"] not in str(result)
    assert "private-transition-payload" not in str(result)
    assert "private-evidence" not in str(result)


def test_unavailable_branch_preserves_visible_continuation(tmp_path):
    publication, _ = _known_path(tmp_path)
    symbols = {record["payload"].get("name"): record["record_id"] for record in publication["records"]
               if record["kind"] == "entity"}
    unavailable = deepcopy(next(record for record in publication["records"]
                                if record.get("from_id") == symbols["handler"]))
    unavailable.update(record_id=unavailable["record_id"] + "-unavailable",
                       to_id=symbols["worker"] + "-unavailable")
    publication["records"].extend([unavailable, deepcopy(unavailable)])
    result = trace_product_structure([publication], symbols["endpoint"])
    assert result["status"] == "partial"
    assert result["gaps"] == [{"after_id": symbols["handler"], "reason": "missing_transition"}]
    assert result["truncated"] is False
    assert [entity["record_id"] for entity in result["paths"][0]["entities"]] == [
        symbols[name] for name in ("endpoint", "handler", "worker", "data")]
    assert "-unavailable" not in str(result)
    publication["records"] = [record for record in publication["records"]
                              if record.get("from_id") != symbols["endpoint"]]
    unreachable = trace_product_structure([publication], symbols["endpoint"])
    assert unreachable["status"] == "ok"
    assert unreachable["gaps"] == []


def test_ambiguous_and_inferred_edges(tmp_path):
    publication, _ = _known_path(tmp_path)
    endpoint = next(record for record in publication["records"] if record["payload"].get("name") == "endpoint")
    worker = next(record for record in publication["records"] if record["payload"].get("name") == "worker")
    foreign = deepcopy(worker)
    foreign["record_id"] = foreign["record_id"].replace(
        ":00000000-0000-0000-0000-000000000011:", ":00000000-0000-0000-0000-000000000099:")
    foreign["native_ref"]["source_id"] = "00000000-0000-0000-0000-000000000099"
    foreign["payload"]["name"] = "handler"
    other = {**publication, "publication_id": "publication-two", "records": [foreign]}
    baseline = trace_product_structure([publication, other], endpoint["record_id"])
    assert [entity["payload"].get("name") for entity in baseline["paths"][0]["entities"]] == [
        "endpoint", "handler", "worker", "data"]
    assert foreign["record_id"] not in str(baseline)

    inferred = deepcopy(next(record for record in publication["records"] if record["kind"] == "edge"))
    inferred.update(record_id=inferred["record_id"] + "-inferred", from_id=endpoint["record_id"],
                    to_id=foreign["record_id"], origin="inferred", relation_type="calls")
    other["records"].append(inferred)
    inferred_result = trace_product_structure([publication, other], endpoint["record_id"])
    asserted = [edge for path in inferred_result["paths"] for edge in path["relationships"]
                if edge["record_id"] == inferred["record_id"]]
    assert len(asserted) == 1
    assert asserted[0]["origin"] == "inferred"
    assert asserted[0]["relation_type"] == "calls"
    assert [edge["origin"] for path in inferred_result["paths"] for edge in path["relationships"]
            if edge["record_id"] != inferred["record_id"]] == ["extracted"] * 3

    unauthorized = deepcopy(other)
    unauthorized["records"] = [deepcopy(foreign)]
    unauthorized["records"][0]["native_ref"]["product_id"] = "other-product"
    assert foreign["record_id"] not in str(trace_product_structure([publication, unauthorized], endpoint["record_id"]))


@pytest.mark.asyncio
@pytest.mark.parametrize("with_destination", [False, True])
async def test_missing_and_revoked_transition(tmp_path, monkeypatch, with_destination):
    publication, _ = _known_path(tmp_path)
    symbols = {record["payload"].get("name"): record["record_id"] for record in publication["records"]
               if record["kind"] == "entity"}
    missing = deepcopy(publication)
    missing["records"] = [record for record in missing["records"]
                          if record.get("from_id") != symbols["handler"]]
    gap = trace_product_structure([missing], symbols["endpoint"], destination=symbols["data"])
    assert gap["status"] == "partial"
    assert gap["gaps"] == [{"after_id": symbols["handler"], "reason": "missing_transition"}]
    assert [entity["payload"].get("name") for entity in gap["paths"][0]["entities"]] == [
        "endpoint", "handler"]
    assert symbols["worker"] not in str(gap)

    monkeypatch.setenv("BG_TOKEN_SECRET_KEY", "synthetic-test-key-only")
    from src.knowledge import product_trace

    source_one = "00000000-0000-0000-0000-000000000011"
    source_two = "00000000-0000-0000-0000-000000000099"
    foreign = deepcopy(next(record for record in publication["records"]
                            if record["payload"].get("name") == "worker"))
    foreign["record_id"] = foreign["record_id"].replace(source_one, source_two)
    foreign["native_ref"]["source_id"] = source_two
    foreign["payload"]["name"] = "private_worker"
    bridge = deepcopy(next(record for record in publication["records"]
                           if record.get("from_id") == symbols["handler"]))
    bridge["to_id"] = foreign["record_id"]
    bridge["origin"] = "inferred"
    bridge["evidence_refs"] = [{**bridge["evidence_refs"][0], "object_key": "private-bridge-evidence"}]
    rows = []
    for asset, records in ((source_one, [record for record in missing["records"]
                                         if record["kind"] != "edge" or record.get("from_id") != symbols["handler"]]
                                    + [bridge]), (source_two, [foreign])):
        for record in records:
            rows.append({"asset_id": asset, "publication_id": "publication-" + asset,
                         "source_revision": "r1", **record})

    class Result:
        def mappings(self):
            return rows

    class Database:
        async def execute(self, statement, parameters):
            assert "p.producer='structure'" in str(statement)
            assert "asset.ingestion_attempt_id=p.attempt_id" in str(statement)
            assert parameters["assets"] == [source_one, source_two]
            return Result()

    granted = {source_one, source_two}

    async def product_access(*args, **kwargs):
        return None

    async def source_access(context_db, gateway_db, *, asset_id, **kwargs):
        if asset_id not in granted:
            raise HTTPException(404, "Source unavailable")

    monkeypatch.setattr(product_trace, "require_product_access", product_access)
    monkeypatch.setattr(product_trace, "authorize_product_structure", source_access)
    actor = SimpleNamespace(org_id="tenant-one")

    async def read():
        return await product_trace.assemble_trace(Database(), object(), actor,
                                                  "00000000-0000-0000-0000-000000000010",
                                                  symbols["endpoint"], source_filters=[source_one, source_two],
                                                  destination=foreign["record_id"] if with_destination else None)

    visible = await read()
    assert visible["status"] == "ok"
    assert visible["paths"][0]["relationships"][-1]["origin"] == "inferred"
    granted.remove(source_two)
    hidden = await read()
    assert hidden["status"] == "partial"
    assert hidden["gaps"] == [{"after_id": symbols["handler"], "reason": "missing_transition"}]
    assert foreign["record_id"] not in str(hidden)
    assert "private_worker" not in str(hidden)
    assert bridge["record_id"] not in str(hidden)
    assert "private-bridge-evidence" not in str(hidden)
    granted.remove(source_one)
    absent = await read()
    assert absent["status"] == "not_found"
    assert not absent["paths"]

    granted.update((source_one, source_two))
    checks = 0

    async def revoke_before_release(*args, **kwargs):
        nonlocal checks
        checks += 1
        if checks == 2:
            granted.remove(source_two)

    monkeypatch.setattr(product_trace, "require_product_access", revoke_before_release)
    with pytest.raises(HTTPException) as denied:
        await read()
    assert denied.value.status_code == 404


def test_cycle_limits_and_client_parity(tmp_path):
    publication, _ = _known_path(tmp_path)
    symbols = {record["payload"].get("name"): record["record_id"] for record in publication["records"]
               if record["kind"] == "entity"}
    endpoint = symbols["endpoint"]
    cycle = deepcopy(publication)
    cycle["records"] = [record for record in cycle["records"]
                        if record["kind"] != "edge" or record["from_id"] == endpoint]
    back_edge = deepcopy(next(record for record in cycle["records"] if record["kind"] == "edge"))
    back_edge.update(record_id=back_edge["record_id"] + "-back", from_id=symbols["handler"], to_id=endpoint)
    cycle["records"].append(back_edge)
    result = trace_product_structure([cycle], endpoint)
    assert result["status"] == "ok"
    assert result["truncated"] is False
    assert result["coverage"]["cycles_skipped"] == 1
    assert [entity["record_id"] for entity in result["paths"][0]["entities"]] == [endpoint, symbols["handler"]]

    fanout = deepcopy(publication)
    fanout["records"] = [record for record in fanout["records"] if record["kind"] == "entity"]
    template = next(record for record in fanout["records"] if record["record_id"] == symbols["handler"])
    edge = next(record for record in publication["records"] if record["from_id"] == endpoint)
    for index in reversed(range(210)):
        branch = deepcopy(template)
        branch["record_id"] = f"{endpoint.rsplit(':', 1)[0]}:symbol:branch-{index:03}"
        branch["payload"]["name"] = f"branch-{index:03}"
        connection = deepcopy(edge)
        connection["record_id"] = f"{endpoint.rsplit(':', 1)[0]}:call:branch-{index:03}"
        connection["to_id"] = branch["record_id"]
        fanout["records"].extend((branch, connection))
    limited = trace_product_structure([fanout], endpoint, max_nodes=3)
    assert limited["coverage"]["entities_visited"] == 3
    assert limited["truncated"] is True
    assert [path["entities"][-1]["payload"]["name"] for path in limited["paths"]] == [
        "branch-000", "branch-001"]
    assert trace_product_structure([fanout], endpoint, max_nodes=200)["coverage"]["entities_visited"] == 200
    depth = trace_product_structure([publication], endpoint, max_depth=0)
    assert depth["truncated"] is True
    assert depth["coverage"]["entities_visited"] == 1
    for invalid in ({"max_nodes": 201}, {"max_nodes": 0}, {"max_nodes": True},
                    {"max_depth": 9}, {"max_depth": -1}, {"max_depth": 2.5}):
        with pytest.raises(ValueError):
            trace_product_structure([publication], endpoint, **invalid)
