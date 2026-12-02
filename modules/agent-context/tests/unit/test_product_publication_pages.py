import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "images/ingestion"))
from product_publication_pages import publish, record_pages
from product_structure import source_bundles, structure_records
from types import SimpleNamespace


def record(number):
    return {
        "record_id": str(number),
        "evidence_refs": [
            {"bucket": "b", "object_key": str(number), "version_id": "v", "sha256": "a" * 64}
        ],
    }


def test_pages_bound_record_count_evidence_reads_and_bytes():
    records = [record(number) for number in range(9)]
    pages = record_pages(records)
    assert [len(page) for page in pages] == [4, 4, 1]
    repeated = [{**record(1), "record_id": str(number)} for number in range(2049)]
    assert [len(page) for page in record_pages(repeated)] == [2048, 1]
    oversized = [{**record(1), "payload": "x" * (4 * 1024 * 1024)}]
    with pytest.raises(ValueError, match="bounds"):
        record_pages(oversized)


def test_publication_requires_every_exact_page_receipt_before_commit():
    calls = []

    def call(operation, arguments):
        calls.append((operation, arguments))
        if operation == "understanding.begin":
            assert [page["record_count"] for page in arguments["pages"]] == [4, 1]
            return {"publication_id": "publication", "state": "staging"}
        if operation == "understanding.page":
            return {
                "publication_id": "publication",
                "state": "admitted",
                "page_index": arguments["page_index"],
            }
        return {"publication_id": "publication", "state": "admitted"}

    assert (
        publish(call, {"producer": "structure"}, [], [record(n) for n in range(5)]) == "publication"
    )
    assert [operation for operation, _ in calls] == [
        "understanding.begin",
        "understanding.page",
        "understanding.page",
        "understanding.commit",
    ]

    def failed(operation, arguments):
        if operation == "understanding.page":
            return {"state": "failed"}
        return call(operation, arguments)

    calls.clear()
    with pytest.raises(ValueError, match="receipt"):
        publish(failed, {}, [], [record(n) for n in range(5)])
    assert not any(operation == "understanding.commit" for operation, _ in calls)


def test_evidence_bundles_split_between_files_and_preserve_spans(tmp_path, monkeypatch):
    import product_structure

    monkeypatch.setattr(product_structure, "MAX_EVIDENCE_BYTES", 10)
    (tmp_path / "a.py").write_bytes(b"a = 1\n")
    (tmp_path / "b.py").write_bytes(b"b = 2\n")
    index = SimpleNamespace(
        documents=[SimpleNamespace(relative_path=name, occurrences=[]) for name in ["a.py", "b.py"]]
    )
    bundles, offsets = source_bundles(str(tmp_path), [index])
    assert bundles == [b"a = 1\n", b"b = 2\n"]
    artifacts = [({"object_key": str(n)}, n * 6, n * 6 + 6) for n in range(2)]
    records = structure_records(
        [index],
        offsets,
        tenant_id="t",
        product_id="p",
        asset_id="a",
        source_revision="r",
        artifact=artifacts,
    )
    assert [row["evidence_refs"] for row in records] == [
        [{"object_key": str(n), "start": 0, "end": 6}] for n in range(2)
    ]


def test_paged_contract_supports_measured_capacity_and_still_rejects_overflow():
    from adp_platform_common.understanding_paging import PublicationBegin
    from pydantic import ValidationError

    identity = dict(source_revision='fixture-revision', source_hash='a' * 64,
                    binding_generation=1, producer_version='fixture', configuration_revision=1,
                    artifacts=[dict(bucket='fixture-bucket', object_key='fixture/source',
                                    version_id='fixture-version', sha256='b' * 64)])
    # The complete mixed-language fixture needs 830,771 records and ~1.24 GiB.
    pages = [dict(sha256='c' * 64, record_count=2048, byte_count=4 * 1024 * 1024)] * 405
    pages += [dict(sha256='d' * 64, record_count=1331, byte_count=1024)]
    assert sum(p['record_count'] for p in pages) == 830771
    PublicationBegin(**identity, pages=pages)
    maximum = [dict(sha256='c' * 64, record_count=2048, byte_count=1024)] * 488
    maximum += [dict(sha256='d' * 64, record_count=576, byte_count=1024)]
    PublicationBegin(**identity, pages=maximum)
    with pytest.raises(ValidationError, match='record limit'):
        PublicationBegin(**identity, pages=[*maximum[:-1], {**maximum[-1], 'record_count':577}])
    with pytest.raises(ValidationError):
        PublicationBegin(**identity, pages=[dict(sha256='c' * 64, record_count=1, byte_count=1)] * 513)
    with pytest.raises(ValidationError):
        PublicationBegin(**identity, pages=[dict(sha256='c' * 64, record_count=1, byte_count=4 * 1024 * 1024 + 1)])
