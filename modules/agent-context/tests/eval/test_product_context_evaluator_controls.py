"""Adversarial controls; these unit tests do not claim installed qualification."""

import copy
import importlib.util
import json
from pathlib import Path
import sys

import pytest

HARNESS = Path(__file__).resolve().parents[2] / "eval" / "product_context"
sys.path.insert(0, str(HARNESS))
spec = importlib.util.spec_from_file_location("context_qualification", HARNESS / "runner.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
from oracles import digest, evidence_assertions, finalize, result  # noqa: E402


@pytest.fixture
def evidence():
    raw = b"# Example\n\nA Python package supports composable command line interfaces.\n"
    source = {"url": "https://example.invalid/" + "a" * 40 + "/README.md",
              "revision": "a" * 40, "sha256": digest(raw), "fact": "supports composable command line interfaces"}
    fixture = {"asset": {"id": "owned-asset"}, "response": {"product_id": "owned-product"}}
    items = [{"asset": {"id": "owned-asset", "product_id": "owned-product", "source_ref": source["url"]},
              "excerpt": raw.decode()}]
    return items, fixture, source, raw


def test_pinned_source_oracle_and_all_fault_controls(evidence):
    assert all(evidence_assertions(*evidence).values())
    assert all(runner.fault_controls(*evidence).values())


@pytest.mark.parametrize("fault", ["other_asset", "extra_product", "duplicate", "empty", "changed_bytes", "unsupported_fact"])
def test_wrong_or_unsupported_evidence_is_rejected(evidence, fault):
    items, fixture, source, raw = copy.deepcopy(evidence)
    if fault == "other_asset":
        items[0]["asset"]["id"] = "other"
    elif fault == "extra_product":
        other = copy.deepcopy(items[0])
        other["asset"]["product_id"] = "other"
        items.append(other)
    elif fault == "duplicate":
        items.append(copy.deepcopy(items[0]))
    elif fault == "empty":
        items = []
    elif fault == "changed_bytes":
        raw += b"changed"
    else:
        source["fact"] = "cannot be found in the source"
    assert not all(evidence_assertions(items, fixture, source, raw).values())


@pytest.mark.parametrize("mutation", ["missing", "skipped", "blocked", "missing_assertion", "false_assertion", "string_true", "duplicate", "extra", "cleanup", "empty_cleanup"])
def test_report_cannot_pass_with_coverage_or_cleanup_fault(mutation):
    required = {"case": ["fact", "scope"]}
    rows = [result("case", {"fact": True, "scope": True})]
    cleanup = {"status": "passed", "assertions": {"removed": True}}
    assert finalize(required, rows, cleanup)["accepted"]
    if mutation == "missing":
        rows = []
    elif mutation in ("skipped", "blocked"):
        rows[0]["status"] = mutation
    elif mutation == "missing_assertion":
        del rows[0]["assertions"]["fact"]
    elif mutation in ("false_assertion", "string_true"):
        rows[0]["assertions"]["fact"] = False if mutation == "false_assertion" else "true"
    elif mutation == "duplicate":
        rows *= 2
    elif mutation == "extra":
        rows.append(result("undeclared", {"fact": True}))
    elif mutation == "cleanup":
        cleanup["assertions"]["removed"] = False
    else:
        cleanup["assertions"] = {}
    assert not finalize(required, rows, cleanup)["accepted"]


def test_manifest_contains_every_published_scenario_and_is_cumulative():
    cases = json.loads((HARNESS / "cases.json").read_text())["cases"]
    published = json.loads((runner.ROOT / "docs/delivery-flow/plans/adp-8149/cases.refinement.proposed.json").read_text())["cases"]
    assert {c["id"]: (c["story"], c["ac"], c["wave"]) for c in cases} == {
        c["id"]: (c["story"], c["ac"], c["wave"]) for c in published}
    assert len(cases) == len({c["id"] for c in cases}) == 58
    assert len(runner.selected_cases("w1")) == 35
    assert len(runner.selected_cases("w2")) == 54
    assert len(runner.selected_cases("w3")) == 58
    assert all(c["ac"] in {"AC-01", "AC-02", "AC-03", "AC-04"} for c in cases)


def test_absent_future_selector_is_incomplete(tmp_path):
    assertions, status, evidence = runner.execute_case(
        {"selector": "modules/agent-context/tests/no_such_test.py::test_future", "id": "future"},
        tmp_path, tmp_path / "private.json", "integration")
    assert status == "blocked"
    assert assertions == {}
    assert evidence["reason"] == "selector_not_implemented"


@pytest.mark.parametrize("case_id", ["s5-SCN-01", "s5-SCN-02", "s5-SCN-03", "s5-SCN-04", "s7-SCN-04"])
def test_wave_selectors_run_without_prior_suite_initialization(tmp_path, monkeypatch, case_id):
    monkeypatch.delenv("BG_TOKEN_SECRET_KEY", raising=False)
    case = next(case for case in runner.selected_cases("w2") if case["id"] == case_id)
    assertions, status, evidence = runner.execute_case(
        case, tmp_path, tmp_path / "unused-target.json", "integration")
    assert status is None
    assert all(assertions.values()), (tmp_path / (case_id + ".log")).read_text()
    assert evidence["junit_sha256"]


@pytest.mark.parametrize("module", ["gateway", "agent-context"])
@pytest.mark.parametrize("outcome", ["pass", "skip", "fail"])
def test_case_process_uses_selected_source_and_rejects_nonpassing_tests(tmp_path, monkeypatch, module, outcome):
    root = tmp_path / "evaluated"
    suite = root / "modules" / module
    (suite / "tests").mkdir(parents=True)
    (suite / "selected_source.py").write_text("VALUE = 'evaluated'\n")
    body = {"pass": "assert selected_source.VALUE == 'evaluated'",
            "skip": "pytest.skip('missing capability')", "fail": "assert False"}[outcome]
    (suite / "tests/test_case.py").write_text(
        "import pytest, selected_source\ndef test_case():\n    " + body + "\n")
    monkeypatch.setattr(runner, "ROOT", root)
    output = tmp_path / "reports"
    output.mkdir()
    assertions, status, evidence = runner.execute_case(
        {"id": "case", "selector": f"modules/{module}/tests/test_case.py::test_case"},
        output, tmp_path / "private.json", "integration")
    assert status is None
    assert all(assertions.values()) is (outcome == "pass")
    assert evidence["junit_sha256"]


@pytest.mark.parametrize("module", ["gateway", "agent-context"])
@pytest.mark.parametrize("relative_config,relative_output", [(True, False), (False, True), (True, True)])
def test_case_process_reads_relative_config_and_fixture_paths(tmp_path, monkeypatch, module,
                                                            relative_config, relative_output):
    root = tmp_path / "evaluated"
    suite = root / "modules" / module / "tests"
    suite.mkdir(parents=True)
    (suite / "test_case.py").write_text(
        "import json, os\nfrom pathlib import Path\n"
        "def test_case():\n"
        "    config = Path(os.environ['ADP_CONTEXT_TARGET_CONFIG'])\n"
        "    journal = Path(os.environ['ADP_CONTEXT_FIXTURE_JOURNAL'])\n"
        "    assert json.loads(config.read_text()) == {'target': 'selected'}\n"
        "    assert json.loads(journal.read_text()) == {'run_id': 'owned-fixture'}\n"
        "    assert config.is_absolute() and journal.is_absolute()\n")
    config = root / "private.json"
    config.write_text(json.dumps({"target": "selected"}))
    output = root / "reports" / "evaluation"
    output.mkdir(parents=True)
    (output / "fixtures.json").write_text(json.dumps({"run_id": "owned-fixture"}))
    monkeypatch.setattr(runner, "ROOT", root)
    monkeypatch.chdir(root)
    if relative_config:
        config = config.relative_to(root)
    if relative_output:
        output = output.relative_to(root)
    assertions, status, evidence = runner.execute_case(
        {"id": "case", "selector": f"modules/{module}/tests/test_case.py::test_case"},
        output, config, "integration", output)
    assert status is None
    assert all(assertions.values()), (output / "case.log").read_text()
    assert evidence["junit_sha256"]


def test_case_does_not_reuse_stale_success_report(tmp_path, monkeypatch):
    from types import SimpleNamespace

    suite = tmp_path / "modules/gateway/tests"
    suite.mkdir(parents=True)
    (suite / "test_case.py").write_text("def test_case(): pass\n")
    (tmp_path / "case.xml").write_text('<testsuite><testcase name="old-success"/></testsuite>')
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    monkeypatch.setattr(runner.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))
    assertions, _, evidence = runner.execute_case(
        {"id": "case", "selector": "modules/gateway/tests/test_case.py::test_case"},
        tmp_path, tmp_path / "private.json", "integration")
    assert not assertions["selector_executed"]
    assert not assertions["no_skip_or_failure"]
    assert evidence["junit_sha256"] is None


def test_actual_mcp_serialization_preserves_evidence(evidence):
    items, fixture, source, raw = evidence
    hit = items[0]
    payload = {"results": [{"asset_id": hit["asset"]["id"], "product_id": hit["asset"]["product_id"],
                            "source_ref": source["url"], "chunk_text": json.dumps(hit["excerpt"])[1:-1]}]}
    assert all(evidence_assertions(runner.mcp_items(payload), fixture, source, raw).values())
