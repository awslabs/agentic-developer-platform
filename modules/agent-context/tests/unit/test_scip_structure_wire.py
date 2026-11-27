"""Projection keeps graph facts and forward-compatible fields, with hard bounds."""

from dataclasses import asdict
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "images/ingestion"))
from scip_proto.scip_pb2 import Index
from scip_structure_wire import compact_structure_scip
from tests.unit.test_scip_partitions import field


def test_projection_removes_only_documentation_and_keeps_graph_facts(tmp_path):
    metadata = field(1, field(3, b"file:///repo"))
    unknown = field(99, b"future-compatible")
    symbol = (
        field(1, b"local 1")
        + field(3, b"repeated docs" * 100)
        + field(4, field(1, b"related"))
        + unknown
    )
    occurrence = (
        field(1, bytes([0, 0, 3]))
        + field(2, b"local 1")
        + b"\x18\x01"
        + field(4, b"overridden docs")
        + unknown
    )
    document = field(1, b"app.py") + field(2, occurrence) + field(3, symbol) + unknown
    raw = metadata + field(2, document) + field(3, symbol) + unknown
    source, target = tmp_path / "input.scip", tmp_path / "output.scip"
    source.write_bytes(raw)
    compact_structure_scip(source, target, limit=512)
    assert target.stat().st_size < 512 < len(raw)
    before, after = Index(), Index()
    before.ParseFromString(raw)
    after.ParseFromString(target.read_bytes())
    before.documents[0].symbols[0].documentation = []
    before.documents[0].occurrences[0].override_documentation = []
    before.external_symbols[0].documentation = []
    assert asdict(before) == asdict(after)
    assert target.read_bytes().count(unknown) == raw.count(unknown)
    assert source.read_bytes() == raw


@pytest.mark.parametrize("raw,limit", [(b"\x12\xff", 512), (field(2, field(1, b"app.py")), 1)])
def test_projection_failure_never_replaces_original_output(tmp_path, raw, limit):
    source, target = tmp_path / "input.scip", tmp_path / "output.scip"
    source.write_bytes(raw)
    target.write_bytes(b"previous")
    with pytest.raises(ValueError):
        compact_structure_scip(source, target, limit=limit)
    assert target.read_bytes() == b"previous"
    assert not target.with_name(target.name + ".compacting").exists()


def test_streamed_graph_and_evidence_equal_decoded_cross_file_graph(tmp_path, monkeypatch):
    from scip_structure_wire import StructuralSCIPReader
    from product_structure import source_bundles, structure_records
    from scip_proto import scip_pb2

    symbols = [b"scip-python python fixture v1 a/f().", b"scip-python python fixture v1 b/g()."]

    def occurrence(position, symbol, definition=False):
        return field(2, field(1, bytes(position)) + field(2, symbol) + (b"\x18\x01" if definition else b""))

    (tmp_path / "a.py").write_text("def f():\n    return g()\n")
    (tmp_path / "b.py").write_text("def g():\n    return 1\n")
    raw = field(2, field(1, b"a.py") + occurrence([0, 4, 5], symbols[0], True)
                + occurrence([1, 11, 12], symbols[1]))
    raw += field(2, field(1, b"b.py") + occurrence([0, 4, 5], symbols[1], True))
    source = tmp_path / "index.scip"
    source.write_bytes(raw)
    decoded = Index()
    decoded.ParseFromString(raw)
    reader = StructuralSCIPReader(source)
    decode = scip_pb2._decode_document
    calls = []

    def tracked(data):
        calls.append(len(data))
        return decode(data)

    monkeypatch.setattr(scip_pb2, "_decode_document", tracked)
    assert list(reader.source_paths) == ["a.py", "b.py"]
    assert calls == []
    assert [asdict(d) for d in reader.documents] == [asdict(d) for d in decoded.documents]
    assert len(calls) == 2
    bundles, offsets = source_bundles(str(tmp_path), [reader])
    assert (bundles, offsets) == source_bundles(str(tmp_path), [decoded])
    assert len(calls) == 2
    arguments = dict(tenant_id="tenant", product_id="product", asset_id="asset",
                     source_revision="v1", artifact={"version_id": "fixture"})
    expected = structure_records([decoded], offsets, **arguments)
    actual = structure_records([reader], offsets, **arguments)
    assert actual == expected
    assert len(calls) == 6
    assert sum(record["relation_type"] == "calls" for record in actual) == 1


@pytest.mark.parametrize("raw", [b"", b"\x12\xff", b"\x10\x01", field(2, b"\x0a\x7f")])
def test_streamed_reader_rejects_malformed_input(tmp_path, raw):
    from scip_structure_wire import StructuralSCIPReader

    source = tmp_path / "bad.scip"
    source.write_bytes(raw)
    for attribute in ("documents", "source_paths"):
        with pytest.raises(ValueError):
            list(getattr(StructuralSCIPReader(source), attribute))


def test_streamed_reader_enforces_bound_before_mapping(tmp_path, monkeypatch):
    import scip_structure_wire as wire

    source = tmp_path / "oversized.scip"
    source.write_bytes(field(2, field(1, b"a.py")))
    monkeypatch.setattr(wire, "MAX_INPUT_BYTES", 1)
    with pytest.raises(ValueError, match="reader bounds"):
        list(wire.StructuralSCIPReader(source).documents)
