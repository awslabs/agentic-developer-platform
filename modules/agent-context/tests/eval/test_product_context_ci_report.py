"""The workflow checks the trusted manifest instead of a candidate verdict."""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/product-context-ci.py"
spec = importlib.util.spec_from_file_location("context_ci_report", SCRIPT)
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


@pytest.fixture
def report():
    _, required = ci.validate_report({}, "qualify", "w1")
    return {"mode": "qualify", "wave": "w1", "required_case_ids": list(required),
            "required_assertions": required,
            "results": [{"case_id": key, "status": "passed", "assertions": dict.fromkeys(ids, True)}
                        for key, ids in required.items()],
            "cleanup": {"status": "passed", "assertions": {"removed": True}}}


def test_workflow_recomputes_verdict_from_complete_assertions(report):
    report["accepted"] = False
    verdict, _ = ci.validate_report(report, "qualify", "w1")
    assert verdict["accepted"]
    assert verdict["counts"]["passed"] == 14


@pytest.mark.parametrize("fault", ["missing_case", "missing_assertion", "fake_counts", "cleanup", "wrong_wave", "invented_manifest"])
def test_workflow_rejects_forged_success(report, fault):
    report = copy.deepcopy(report)
    report["accepted"] = True
    report["counts"] = {"required": 14, "passed": 14}
    if fault == "missing_case":
        report["results"].pop()
    elif fault == "missing_assertion":
        report["results"][0]["assertions"].popitem()
    elif fault == "fake_counts":
        report["results"][0]["status"] = "skipped"
    elif fault == "cleanup":
        report["cleanup"]["assertions"]["removed"] = False
    elif fault == "wrong_wave":
        report["wave"] = "w3"
    else:
        report["required_case_ids"].pop()
    verdict, _ = ci.validate_report(report, "qualify", "w1")
    assert not verdict["accepted"]


def test_source_preflight_requires_exact_reviewed_commit(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "reviewed"], check=True)
    reviewed = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", reviewed], cwd=tmp_path, check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "unreviewed"], check=True)
    unreviewed = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    ci.verify_source(tmp_path, reviewed)
    with pytest.raises(ValueError, match="immutable_source_required"):
        ci.verify_source(tmp_path, "main")
    with pytest.raises(ValueError, match="reviewed_main_source_required"):
        ci.verify_source(tmp_path, unreviewed)
    with pytest.raises(ValueError, match="evaluated_checkout_mismatch"):
        ci.verify_source(tmp_path, reviewed, reviewed=False)


def test_duplicate_dispatch_reuses_active_or_successful_exact_wave_only():
    revision = "a" * 40
    title = f"Product Context integration w1 at {revision}"
    assert not ci.should_dispatch([{"displayTitle": title, "status": "in_progress"}], revision, "integration", "w1")
    assert not ci.should_dispatch([{"displayTitle": title, "status": "completed", "conclusion": "success"}],
                                  revision, "integration", "w1")
    assert ci.should_dispatch([{"displayTitle": title, "status": "completed", "conclusion": "failure"}],
                              revision, "integration", "w1")
    assert ci.should_dispatch([{"displayTitle": title, "status": "queued"}], revision, "integration", "w2")
    assert ci.should_dispatch([{"displayTitle": "Product Context integration w1 at main", "status": "queued"}],
                              revision, "integration", "w1")


@pytest.fixture
def wave_report():
    _, required = ci.validate_report({}, "integration", "w1")
    tasks_path = SCRIPT.parent.parent / "eval/product_context/baseline-tasks.json"
    tasks = json.loads(tasks_path.read_text())["cases"]
    sources = json.loads(tasks_path.with_name("sources.json").read_text())
    revision = "b" * 40
    report = {"mode": "integration", "wave": "w1", "required_case_ids": list(required),
              "required_assertions": required, "revisions": {"source": revision},
              "results": [{"case_id": key, "status": "passed", "assertions": dict.fromkeys(ids, True)}
                          for key, ids in required.items()],
              "cleanup": {"status": "passed", "assertions": {"owned": True}},
              "baselines": {"schema_version": 1, "tasks_sha256": hashlib.sha256(tasks_path.read_bytes()).hexdigest(),
                            "complete": True, "tasks": []}}
    for task in tasks:
        source = sources[task["source_name"]] if task.get("source_name") else task["source"]
        citation = {"span": task["expected"]["span"],
                    "source": source.get("url", source.get("path")),
                    "revision": source.get("revision", revision), "sha256": source.get("sha256", "c" * 64)}
        registered = bool(task.get("source_name"))
        report["baselines"]["tasks"].append({
            "id": task["id"], "kind": task["kind"], "direct": {
                "status": "passed", "citation": citation,
                "assertions": {"fact": True, "citation_span": True,
                               **({"edge_tokens": True} if "edge" in task["expected"] else {})}},
            "current": {"status": "passed" if registered else "unavailable",
                        "citation": copy.deepcopy(citation) if registered else {},
                        "assertions": dict.fromkeys(("pinned_bytes", "expected_asset_once", "product_isolation",
                                                     "source_revision", "citation_span", "expected_fact"), True)
                        if registered else {}},
            "decision": {"engine": "current_context" if registered else "direct_repository_search",
                         "observation": "current" if registered else "direct"}})
    pins = {name: {key: source[key] for key in ("url", "sha256", "revision")}
            for name, source in sources.items()}
    products = {name: {"asset": {"id": "asset-" + name},
                       "response": {"product_id": "product-" + name}, "cleaned": True}
                for name in pins}
    journal = {"run_id": "unique", "products": products, "source_pins": pins,
               "cleanup_attempts": [copy.deepcopy(report["cleanup"])]}
    report.update({"fixture_run_id": "unique", "fixture": {"run_id": "unique", "source_pins": pins,
                   "products": {name: {"asset_id": row["asset"]["id"], "product_id": row["response"]["product_id"]}
                                for name, row in products.items()}}})
    return report, journal


def test_wave_report_requires_pinned_baselines_and_no_incomplete_reason(wave_report):
    report, journal = wave_report
    assert ci.validate_fixture(report, journal)
    assert ci.validate_report(report, "integration", "w1")[0]["accepted"]
    fallback = copy.deepcopy(report)
    document = next(row for row in fallback["baselines"]["tasks"] if row["kind"] == "document")
    document["current"]["status"] = "failed"
    document["decision"] = {"engine": "direct_repository_search", "observation": "direct"}
    assert ci.validate_report(fallback, "integration", "w1")[0]["accepted"]
    for fault in ("missing_baseline", "invented_current", "bad_revision", "incomplete_reason"):
        forged = copy.deepcopy(report)
        if fault == "missing_baseline":
            forged["baselines"]["tasks"].pop()
        elif fault == "invented_current":
            forged["baselines"]["tasks"][0]["decision"]["engine"] = "current_context"
        elif fault == "bad_revision":
            forged["baselines"]["tasks"][0]["direct"]["citation"]["revision"] = "a" * 40
        else:
            forged["incomplete_reason"] = "unavailable_capability"
        assert not ci.validate_report(forged, "integration", "w1")[0]["accepted"], fault


@pytest.mark.parametrize("assertion", ["pinned_bytes", "expected_asset_once", "product_isolation",
                                       "source_revision", "citation_span", "expected_fact"])
@pytest.mark.parametrize("fault", ["missing", "false", "substituted", "non_boolean"])
def test_current_baseline_requires_every_evidence_assertion(wave_report, assertion, fault):
    report, journal = wave_report
    assert ci.validate_report(report, "integration", "w1")[0]["accepted"]
    document = next(row for row in report["baselines"]["tasks"] if row["kind"] == "document")
    assertions = document["current"]["assertions"]
    if fault in ("missing", "substituted"):
        del assertions[assertion]
        if fault == "substituted":
            assertions["irrelevant"] = True
    else:
        assertions[assertion] = False if fault == "false" else 1
    assert ci.validate_fixture(report, journal)
    assert not ci.validate_report(report, "integration", "w1")[0]["accepted"]


@pytest.mark.parametrize("observation", ["direct", "current"])
@pytest.mark.parametrize("pin", ["source", "revision", "sha256"])
@pytest.mark.parametrize("fault", ["missing", "altered"])
@pytest.mark.parametrize("current_status", ["passed", "failed"])
def test_document_baseline_citations_require_trusted_pins(wave_report, observation, pin, fault, current_status):
    report, journal = wave_report
    document = next(row for row in report["baselines"]["tasks"] if row["kind"] == "document")
    if current_status == "failed":
        document["current"]["status"] = "failed"
        document["current"]["assertions"]["expected_fact"] = False
        document["decision"] = {"engine": "direct_repository_search", "observation": "direct"}
    assert ci.validate_report(report, "integration", "w1")[0]["accepted"]
    citation = document[observation]["citation"]
    if fault == "missing":
        del citation[pin]
    else:
        citation[pin] = {"source": "https://example.invalid/fabricated.md",
                         "revision": "d" * 40, "sha256": "e" * 64}[pin]
    assert ci.validate_fixture(report, journal)
    assert not ci.validate_report(report, "integration", "w1")[0]["accepted"]


def test_private_fixture_journal_must_match_report_and_cleanup():
    sources = json.loads((SCRIPT.parent.parent / "eval/product_context/sources.json").read_text())
    pins = {name: {key: source[key] for key in ("url", "sha256", "revision")}
            for name, source in sources.items()}
    products = {name: {"asset": {"id": "asset-" + name},
                       "response": {"product_id": "product-" + name}, "cleaned": True}
                for name in pins}
    cleanup = {"status": "passed", "assertions": {"owned": True}}
    journal = {"run_id": "unique", "products": products, "source_pins": pins, "cleanup_attempts": [cleanup]}
    report = {"fixture_run_id": "unique", "fixture": {"run_id": "unique", "source_pins": pins,
              "products": {name: {"asset_id": row["asset"]["id"], "product_id": row["response"]["product_id"]}
                           for name, row in products.items()}}, "cleanup": cleanup}
    assert ci.validate_fixture(report, journal)
    changed = copy.deepcopy(journal)
    changed["cleanup_attempts"][-1]["assertions"]["owned"] = False
    assert not ci.validate_fixture(report, changed)
    changed = copy.deepcopy(journal)
    del changed["products"]["owner"]
    assert not ci.validate_fixture(report, changed)
