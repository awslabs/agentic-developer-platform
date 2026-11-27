"""Partitioned source programs preserve repository identity and fail together."""

import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "images/ingestion"))
import scip_indexer
from scip_proto.scip_pb2 import Index


def field(number, value):
    def varint(value):
        result = bytearray()
        while value > 127:
            result.append((value & 127) | 128)
            value >>= 7
        result.append(value)
        return bytes(result)
    return varint(number << 3 | 2) + varint(len(value)) + value


@pytest.mark.parametrize("fault", [None, "crash", "root", "foreign", "duplicate", "missing", "stale"])
def test_python_partition_ownership_and_failure(tmp_path, monkeypatch, fault):
    files = [f"package/m{n}.py" for n in range(201)]
    config = tmp_path / "scip-pyrightconfig.json"
    config.write_text('{"pythonVersion":"3.12"}')
    original = config.read_bytes()
    output = tmp_path / "index.scip"
    calls = []

    def execute(command, **kwargs):
        selected = json.loads(config.read_text())["include"]
        assert len(selected) <= 200
        assert "**/.*" not in json.loads(config.read_text())["exclude"]
        assert json.loads(config.read_text())["exclude"]
        assert "--target-only" not in command
        calls.append(selected)
        if len(calls) == 2 and fault == "crash":
            return SimpleNamespace(returncode=-9)
        root = b"file:///repository" if len(calls) == 1 or fault != "root" else b"file:///wrong"
        paths = [*selected, files[-1]] if len(calls) == 1 else selected
        if fault == "missing":
            paths.remove(selected[0])
        if fault == "stale" and len(calls) == 2:
            return SimpleNamespace(returncode=0)
        if fault == "foreign":
            paths.append("outside.py")
        if fault == "duplicate":
            paths.append(selected[0])
        raw = field(1, field(3, root))
        raw += b"".join(field(2, field(1, path.encode()) + field(99, b"preserved")) for path in paths)
        output.write_bytes(raw)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(scip_indexer.subprocess, "run", execute)
    path, error = scip_indexer._index_python_partitions(str(tmp_path), files, ["trusted-indexer"], {}, str(output))
    assert config.read_bytes() == original
    if fault:
        assert path is None and error
    else:
        assert path == str(output) and error is None
        combined = Index()
        combined.ParseFromString(output.read_bytes())
        assert sorted(document.relative_path for document in combined.documents) == sorted(files)
        assert combined.metadata.project_root == "file:///repository"
        assert output.read_bytes().count(b"preserved") == 201


@pytest.mark.parametrize("name", ["scip-pyrightconfig.json", "pyrightconfig.json"])
def test_interpreter_choice_is_refused_in_both_pyright_configurations(tmp_path, name):
    (tmp_path / name).write_text(json.dumps({"pythonPath": "./untrusted/python"}))
    assert scip_indexer._pyright_interpreter_override(str(tmp_path)) == name + " sets pythonPath"


@pytest.mark.parametrize("oversized", [False, True])
def test_partition_input_and_retained_output_have_independent_bounds(tmp_path, monkeypatch, oversized):
    files = [f"f{n}.py" for n in range(201)]
    metadata = field(1, field(3, b"file:///repo"))
    documents = [field(2, field(1, path.encode())) for path in files]
    # Unused external-symbol bytes recur in every program. The final index
    # retains local documents, so adding all raw program sizes is incorrect.
    extra = field(3, b"external" * 1000)
    payloads = [metadata + b"".join(documents[:200]) + extra, metadata + documents[200] + extra]
    limit = max(map(len, payloads)) - int(oversized)
    monkeypatch.setattr(scip_indexer, "PYTHON_PARTITION_OUTPUT_LIMIT", limit)
    output = tmp_path / "index.scip"
    def execute(command, **kwargs):
        output.write_bytes(payloads.pop(0))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(scip_indexer.subprocess, "run", execute)
    result, error = scip_indexer._index_python_partitions(str(tmp_path), files, ["indexer"], {}, str(output))
    if oversized:
        assert result is None and "limit" in error
    else:
        assert result == str(output) and error is None
        assert output.read_bytes() == metadata + b"".join(documents)


@pytest.mark.parametrize("failed_offset", [0, 200])
def test_heap_exhaustion_splits_only_failed_batch_without_losing_documents(tmp_path, monkeypatch, failed_offset):
    files = [f"f{n:04}.py" for n in range(401)]
    output = tmp_path / "index.scip"
    calls = []
    metadata = field(1, field(3, b"file:///repo"))

    def execute(command, **kwargs):
        selected = json.loads((tmp_path / "scip-pyrightconfig.json").read_text())["include"]
        assert kwargs["env"]["NODE_OPTIONS"] == "--max-old-space-size=2560"
        calls.append(selected)
        if selected == files[failed_offset:failed_offset + 200]:
            output.write_bytes(b"incomplete output must not survive")
            return SimpleNamespace(returncode=-6, stderr=b"FATAL ERROR: Reached heap limit Allocation failed - JavaScript heap out of memory")
        output.write_bytes(metadata + b"".join(field(2, field(1, p.encode())) for p in selected))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(scip_indexer.subprocess, "run", execute)
    result, error = scip_indexer._index_python_partitions(str(tmp_path), files, ["indexer"], {}, str(output))
    assert result == str(output) and error is None
    assert len(calls) == 5
    assert output.read_bytes() == metadata + b"".join(field(2, field(1, p.encode())) for p in files)
    assert not (tmp_path / "scip-pyrightconfig.json").exists()


def test_heap_exhaustion_has_a_minimum_batch_and_remains_a_failure(tmp_path, monkeypatch):
    calls = []
    def execute(command, **kwargs):
        selected = json.loads((tmp_path / "scip-pyrightconfig.json").read_text())["include"]
        calls.append(len(selected))
        return SimpleNamespace(returncode=-6, stderr=b"JavaScript heap out of memory")
    monkeypatch.setattr(scip_indexer.subprocess, "run", execute)
    result, error = scip_indexer._index_python_partitions(str(tmp_path), [f"f{n}.py" for n in range(200)], ["indexer"], {}, str(tmp_path / "index.scip"))
    assert result is None and "heap out of memory" in error
    assert calls == [200, 100, 50, 25]
    assert not (tmp_path / "index.scip.partitions").exists()


def test_partition_merge_compacts_documentation_before_retained_bound(tmp_path, monkeypatch):
    files = [f"f{n}.py" for n in range(201)]
    output = tmp_path / "index.scip"
    metadata = field(1, field(3, b"file:///repo"))
    symbol = field(1, b"symbol") + field(3, b"documentation" * 100) + field(99, b"unknown")
    def execute(command, **kwargs):
        selected = json.loads((tmp_path / "scip-pyrightconfig.json").read_text())["include"]
        output.write_bytes(metadata + b"".join(field(2, field(1, p.encode()) + field(3, symbol)) for p in selected))
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(scip_indexer.subprocess, "run", execute)
    result, error = scip_indexer._index_python_partitions(str(tmp_path), files, ["indexer"], {}, str(output))
    assert result == str(output) and error is None
    data = output.read_bytes()
    assert b"documentation" not in data
    assert data.count(b"unknown") == 201
    parsed = Index()
    parsed.ParseFromString(data)
    assert sorted(d.relative_path for d in parsed.documents) == sorted(files)


@pytest.mark.parametrize("overflow", [False, True])
def test_merged_repository_can_exceed_one_partition_but_remains_bounded(tmp_path, monkeypatch, overflow):
    files = [f"f{n:04}.py" for n in range(400)]
    metadata = field(1, field(3, b"file:///repo"))
    expected = metadata + b"".join(field(2, field(1, p.encode())) for p in files)
    monkeypatch.setattr(scip_indexer, "PYTHON_PARTITION_OUTPUT_LIMIT", len(expected) * 3 // 4)
    monkeypatch.setattr(scip_indexer, "PYTHON_MERGED_OUTPUT_LIMIT", len(expected) - int(overflow))
    output = tmp_path / "index.scip"

    def execute(command, **kwargs):
        selected = json.loads((tmp_path / "scip-pyrightconfig.json").read_text())["include"]
        output.write_bytes(metadata + b"".join(field(2, field(1, p.encode())) for p in selected))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(scip_indexer.subprocess, "run", execute)
    result, error = scip_indexer._index_python_partitions(str(tmp_path), files, ["indexer"], {}, str(output))
    if overflow:
        assert result is None and "Merged Python output" in error
        assert not (tmp_path / "index.scip.partitions").exists()
    else:
        assert result == str(output) and error is None
        assert output.read_bytes() == expected
