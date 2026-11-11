"""Regressions replaying occurrences captured from the image's pinned SCIP engines."""

import hashlib
import json
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from adp_platform_common.understanding import UnderstandingAdmission

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "images" / "ingestion"))

from product_structure import _occurrence_span, source_bundle, structure_records
from scip_proto.scip_pb2 import Document, Index, Occurrence, ToolInfo

INGESTION = Path(__file__).resolve().parents[2] / "images" / "ingestion"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "product_structure"


def captured_index(language):
    captured = json.loads((FIXTURES / f"{language}.scip.json").read_text())
    assert captured["tool"] == {
        "name": f"scip-{language}", "version": "0.6.6" if language == "python" else "0.4.0",
    }
    index = Index()
    index.metadata.tool_info = ToolInfo(**captured["tool"])
    for document in captured["documents"]:
        data = (FIXTURES / language / document["relative_path"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == document["source_sha256"]
        index.documents.append(Document(
            relative_path=document["relative_path"], language=document["language"],
            occurrences=[Occurrence(**occurrence) for occurrence in document["occurrences"]],
        ))
    return index


def publication(language):
    index = captured_index(language)
    bundle, offsets = source_bundle(str(FIXTURES / language), [index])
    artifact = {"bucket": "fixture-bucket", "object_key": "fixture/structure",
                "version_id": "fixture-version", "sha256": hashlib.sha256(bundle).hexdigest()}
    records = structure_records([index], offsets, tenant_id="tenant-one", product_id="product-one",
                                asset_id="asset-one", source_revision="r1", artifact=artifact)
    return bundle, artifact, records


@pytest.mark.parametrize(("language", "expected"), [
    ("python", {("inner", "target", "main.py", 11), ("outer", "target", "main.py", 13),
                ("unicode_call", "target", "main.py", 17), ("method_call", "target", "main.py", 26)}),
    ("typescript", {("inner", "target", "main.ts", 7), ("outer", "target", "main.ts", 9),
                    ("parse", "target", "main.ts", 16), ("methodCall", "target", "main.ts", 23),
                    ("useOver", "over", "main.ts", 24), ("jsCall", "target", "functions.js", 4)}),
])
def test_actual_invocations_and_lexical_callers(language, expected):
    bundle, _, records = publication(language)
    names = {record["record_id"]: record["payload"].get("name") for record in records}
    calls = [record for record in records if record["kind"] == "edge"]
    assert {(names[record["from_id"]], names[record["to_id"]], record["payload"]["file"],
             record["payload"]["line"]) for record in calls} == expected
    for record in calls:
        for ref in record["evidence_refs"]:
            assert bundle[ref["start"]:ref["end"]].decode() == names[record["to_id"]]
    assert all(record["coverage"]["dynamic_calls"] == "unknown" for record in records)


@pytest.mark.parametrize("language", ["python", "typescript"])
def test_imports_without_import_role(language):
    index = captured_index(language)
    assert not any(occurrence.symbol_roles & 2 for document in index.documents
                   for occurrence in document.occurrences)
    bundle, _, records = publication(language)
    imports = [record for record in records if record["payload"]["type"] == "import"
               and record["payload"]["name"] == "target"]
    assert {record["payload"]["file"] for record in imports} == (
        {"main.py"} if language == "python" else {"main.ts", "functions.js"})
    for record in imports:
        assert record["payload"]["resolved"] is True
        assert [bundle[ref["start"]:ref["end"]] for ref in record["evidence_refs"]] == [b"target"]


def test_overloads_keep_all_spans_and_pass_real_admission():
    bundle, artifact, records = publication("typescript")
    main_start = bundle.index((FIXTURES / "typescript" / "main.ts").read_bytes())
    admitted = UnderstandingAdmission.model_validate({
        "source_revision": "r1", "source_hash": artifact["sha256"], "binding_generation": 1,
        "producer": "structure", "producer_version": "scip-v1", "configuration_revision": 1,
        "artifacts": [artifact], "records": records,
    })
    assert len(admitted.records) == len({record["record_id"] for record in records})
    for name in ("over", "input"):
        matches = [record for record in records if record["payload"].get("name") == name]
        assert len(matches) == 1
        spans = matches[0]["evidence_refs"]
        assert [bundle[ref["start"]:ref["end"]].decode() for ref in spans] == [name] * 3
        assert [bundle[main_start:ref["start"]].count(b"\n") for ref in spans] == [11, 12, 13]
    over = next(record for record in records if record["payload"].get("name") == "over")
    assert any(record["to_id"] == over["record_id"] for record in records if record["kind"] == "edge")


def test_utf16_definition_after_non_bmp_character():
    bundle, _, records = publication("typescript")
    parse = next(record for record in records if record["payload"].get("name") == "parse")
    assert [bundle[ref["start"]:ref["end"]] for ref in parse["evidence_refs"]] == [b"parse"]


@pytest.mark.parametrize("coordinates", [
    [0, -1, 2], [0, 0, 99], [0, 1, 2], [0, 2, 3], [1, 0, 1], [0, 0, 0], [0, 0],
])
def test_invalid_columns_and_split_surrogates_are_rejected(coordinates):
    assert _occurrence_span("a😀b".encode(), coordinates) is None


def test_multiline_unicode_offsets():
    data = "a😀\r\nb\u2028c\n".encode()
    span = _occurrence_span(data, [0, 1, 1, 3])
    assert data[slice(*span)] == "😀\r\nb\u2028c".encode()


def test_packaged_default_producer_smoke(tmp_path):
    dockerfile = (INGESTION / "Dockerfile").read_text().replace("\\\n", " ")
    for line in dockerfile.splitlines():
        words = shlex.split(line) if line.startswith("COPY ") else []
        if not words or any(word.startswith("--from=") for word in words):
            continue
        for name in words[1:-1]:
            if name.endswith(".py") and "/" not in name:
                shutil.copy2(INGESTION / name, tmp_path / name)
    shutil.copytree(INGESTION / "scip_proto", tmp_path / "scip_proto")
    smoke = next(command for command in re.findall(r'python -c "([^"]+)"', dockerfile)
                 if "from capability_plan import run_selected" in command)
    result = subprocess.run([sys.executable, "-I", "-c",
                             f"import sys; sys.path.insert(0, {str(tmp_path)!r}); " + smoke],
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_ci_installs_declared_parser_dependencies():
    project = tomllib.loads((INGESTION.parents[1] / "pyproject.toml").read_text())
    expected = {dependency for dependency in project["project"]["dependencies"]
                if dependency.startswith("tree-sitter")}
    workflow = yaml.safe_load(
        (INGESTION.parents[3] / ".github/workflows/agent-context-ci.yml").read_text())
    install = next(step["run"] for step in workflow["jobs"]["test"]["steps"]
                   if step.get("name") == "Install dependencies")
    installed = set(shlex.split(install.replace("\\\n", " "), comments=True))
    assert expected <= installed, f"CI is missing parser dependencies: {sorted(expected - installed)}"
