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


def test_prior_owner_token_is_runner_local_and_not_in_target_config(tmp_path):
    token = "synthetic-fixture-token"
    original = {"prior_l5": {"actor": {"access_token": token, "user_id": "original-owner",
                                       "org_id": "original-tenant", "is_admin": True}}}
    config = ci.protected_s12_binding(original, tmp_path)
    token_path = Path(config["prior_l5"]["actor"]["token_file"])
    assert token_path.read_text() == token
    assert token_path.stat().st_mode & 0o777 == 0o600
    assert token not in json.dumps(config)
    assert original["prior_l5"]["actor"]["access_token"] == token
    with pytest.raises(FileExistsError):
        ci.protected_s12_binding(original, tmp_path)


@pytest.mark.parametrize("actor", [{"user_id": "owner"}, {"access_token": ""},
                                     {"access_token": "fixture", "token_file": "/other"}])
def test_prior_owner_token_binding_fails_closed(tmp_path, actor):
    with pytest.raises(ValueError, match="prior_owner_token_required"):
        ci.protected_s12_binding({"prior_l5": {"actor": actor}}, tmp_path)
    assert not list(tmp_path.iterdir())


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


def test_wave_retry_selects_actual_push_identity_and_keeps_newer_failure():
    revision = "a" * 40
    rows = [{"databaseId": 1, "headSha": revision, "event": "push", "status": "completed", "conclusion": "success"},
            {"databaseId": 2, "headSha": revision, "event": "push", "status": "completed", "conclusion": "failure"},
            {"databaseId": 3, "headSha": "b" * 40, "event": "push", "status": "completed", "conclusion": "success"},
            {"databaseId": 4, "headSha": revision, "event": "workflow_dispatch", "status": "completed", "conclusion": "success"}]
    assert ci.select_wave_run(rows, revision)["databaseId"] == 2
    with pytest.raises(ValueError, match="exact_source_push_run_missing"):
        ci.select_wave_run(rows[2:], revision)


@pytest.fixture
def source_event(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    request = tmp_path / ci.WAVE_REQUEST
    request.parent.mkdir(parents=True)
    request.write_text(json.dumps({"schema_version": 1, "wave": "w1", "request_id": "wave-one"}))
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "terminal source"], cwd=tmp_path, check=True)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", revision], cwd=tmp_path, check=True)
    return tmp_path, {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main",
                      "GITHUB_SHA": revision, "GITHUB_WORKFLOW_SHA": revision}


def test_push_keeps_original_source_when_main_advances(source_event):
    source, environment = source_event
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "--allow-empty", "-qm", "unrelated later merge"], cwd=source, check=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=source, check=True)
    subprocess.run(["git", "checkout", "-q", "--detach", environment["GITHUB_SHA"]], cwd=source, check=True)
    assert ci.select_execution(source, environment) == {
        "source_revision": environment["GITHUB_SHA"], "mode": "integration", "wave": "w1"}


@pytest.mark.parametrize("status,conclusion,retry", [
    ("completed", "failure", True), ("completed", "success", False),
    ("in_progress", None, False),
])
def test_retry_entrypoint_reruns_original_failed_jobs_only(source_event, monkeypatch, status, conclusion, retry):
    source, environment = source_event
    revision = environment["GITHUB_SHA"]
    for key, value in {"PRODUCT_CONTEXT_REVISION": revision, "PRODUCT_CONTEXT_MODE": "integration",
                       "PRODUCT_CONTEXT_WAVE": "w1"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(ci.sys, "argv", [str(SCRIPT), "dispatch", "--source", str(source),
                                       "--directory", str(source / "output")])
    actual_run = subprocess.run
    commands = []

    def run(command, **kwargs):
        if command[0] != "gh":
            return actual_run(command, **kwargs)
        commands.append(command)
        assert kwargs["cwd"] == source
        if command[:3] == ["gh", "run", "list"]:
            assert command[command.index("--commit") + 1] == revision
            return subprocess.CompletedProcess(command, 0, json.dumps([
                {"databaseId": 42, "headSha": revision, "event": "push",
                 "status": status, "conclusion": conclusion}]))
        assert command == ["gh", "run", "rerun", "42", "--failed"]
        return subprocess.CompletedProcess(command, 0, "")

    monkeypatch.setattr(ci.subprocess, "run", run)
    ci.main()
    assert len(commands) == (2 if retry else 1)


@pytest.mark.parametrize("change,reason", [
    ({"GITHUB_REF": "refs/heads/unreviewed"}, "reviewed_main_event_required"),
    ({"GITHUB_WORKFLOW_SHA": "b" * 40}, "workflow_source_mismatch"),
    ({"GITHUB_EVENT_NAME": "pull_request"}, "unsupported_evaluation_event"),
    ({"GITHUB_EVENT_NAME": "workflow_dispatch", "PRODUCT_CONTEXT_REVISION": "b" * 40}, "workflow_source_mismatch"),
])
def test_evaluation_selection_refuses_changed_authority(source_event, change, reason):
    source, environment = source_event
    with pytest.raises(ValueError, match=reason):
        ci.select_execution(source, {**environment, **change})


def test_manual_selection_requires_actual_workflow_source(source_event):
    source, environment = source_event
    environment.update(GITHUB_EVENT_NAME="workflow_dispatch", PRODUCT_CONTEXT_REVISION=environment["GITHUB_SHA"],
                       PRODUCT_CONTEXT_MODE="qualify", PRODUCT_CONTEXT_WAVE="w1")
    assert ci.select_execution(source, environment)["mode"] == "qualify"


@pytest.mark.parametrize("wave_document", [
    {"schema_version": 1, "wave": "w3", "request_id": "live"},
    {"schema_version": True, "wave": "w1", "request_id": "one"},
    {"schema_version": 1, "wave": "w1", "request_id": "one", "mode": "live"},
    {"schema_version": 1, "wave": "w1", "request_id": "newline\noutput=bad"},
])
def test_push_cannot_grant_live_mode_or_unvalidated_outputs(source_event, monkeypatch, wave_document):
    source, environment = source_event
    monkeypatch.setattr(ci.subprocess, "check_output", lambda *args, **kwargs: json.dumps(wave_document).encode())
    with pytest.raises(ValueError, match="invalid_wave_request"):
        ci.wave_request(source, environment["GITHUB_SHA"])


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


@pytest.fixture
def w3_comparison_report(wave_report):
    report, _ = wave_report
    _, required = ci.validate_report({}, "integration", "w3")
    report.update({"wave": "w3", "required_case_ids": list(required), "required_assertions": required,
                   "results": [{"case_id": key, "status": "passed", "assertions": dict.fromkeys(keys, True)}
                               for key, keys in required.items()]})
    assert not ci.validate_report(report, "integration", "w3")[0]["accepted"]
    sources = json.loads((SCRIPT.parent.parent / "eval/product_context/sources.json").read_text())
    tasks = json.loads((SCRIPT.parent.parent / "eval/product_context/baseline-tasks.json").read_text())["cases"]
    for task, row in zip(tasks, report["baselines"]["tasks"]):
        if task.get("source_name"):
            name = task["source_name"]
            row["enhanced"] = {"status": "passed", "transport": "authenticated_product_explain",
                               "source_id": report["fixture"]["products"][name]["asset_id"],
                               "source_revision": sources[name]["revision"],
                               "source_sha256": sources[name]["sha256"],
                               "usage": None, "assertions": dict.fromkeys(
                                   ("transport", "pinned_bytes", "expected_source", "product_isolation",
                                    "source_revision", "citation_span", "expected_fact", "evidence_refs",
                                    "current_coverage"), True)}
        else:
            row["enhanced"] = {"status": "unavailable",
                               "reason": "source_not_registered_in_enhanced_context", "usage": None}
    assert ci.validate_report(report, "integration", "w3")[0]["accepted"]
    return report


@pytest.mark.parametrize("fault", ["missing", "wrong_source", "wrong_revision", "wrong_digest",
                                     "missing_assertion", "false_assertion", "not_observed", "wrong_usage",
                                     "missing_fallback", "false_fallback"])
def test_w3_report_requires_pinned_enhanced_observations(w3_comparison_report, fault):
    report = w3_comparison_report
    registered = next(row for row in report["baselines"]["tasks"] if row["id"] == "click-pinned-document")
    unregistered = next(row for row in report["baselines"]["tasks"] if row["id"] == "adp-python-oracle")
    enhanced = registered["enhanced"]
    if fault == "missing":
        del registered["enhanced"]
    elif fault == "wrong_source":
        enhanced["source_id"] = "asset-foreign"
    elif fault == "wrong_revision":
        enhanced["source_revision"] = "b" * 40
    elif fault == "wrong_digest":
        enhanced["source_sha256"] = "0" * 64
    elif fault == "missing_assertion":
        del enhanced["assertions"]["citation_span"]
    elif fault == "false_assertion":
        enhanced["assertions"]["evidence_refs"] = False
    elif fault == "not_observed":
        enhanced["transport"] = "fixture-only"
    elif fault == "wrong_usage":
        enhanced["usage"] = "unknown"
    elif fault == "missing_fallback":
        del unregistered["enhanced"]
    else:
        unregistered["enhanced"]["status"] = "passed"
    assert not ci.validate_report(report, "integration", "w3")[0]["accepted"]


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


def test_live_workflow_satisfies_dispatch_only_contract_and_preserves_qualification():
    import yaml

    workflows = SCRIPT.parents[3] / ".github/workflows"
    general = yaml.safe_load((workflows / "product-context-evaluation.yml").read_text())
    live = yaml.safe_load((workflows / "product-context-live-evaluation.yml").read_text())
    # A workflow_dispatch run alone is insufficient: the engine validates the
    # definition's entire event set before it can consume a W3 report.
    events = live.get("on", live.get(True))
    assert set(events) == {"workflow_dispatch"}
    inputs = events["workflow_dispatch"]["inputs"]
    assert inputs["source_revision"]["required"] is True
    assert inputs["mode"]["options"] == ["live"]
    assert inputs["mode"]["default"] == "live"
    assert inputs["wave"]["options"] == ["w3"]
    assert inputs["wave"]["default"] == "w3"
    assert "push" in general.get("on", general.get(True))
    # Keep the same source checks, protected identity, evidence assertions,
    # owned cleanup and artifact retention across the two entrypoints.
    for key in ["jobs", "permissions", "concurrency", "run-name"]:
        assert live[key] == general[key]


def test_native_workflow_provenance_uses_exact_source_and_attempt_strings():
    revision = "a" * 40
    environment = {"GITHUB_WORKFLOW_SHA": revision, "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2"}
    assert ci.workflow_provenance(revision, environment) == {
        "source_revision": revision, "definition_revision": revision,
        "gateway_revision": revision, "run_id": "123", "run_attempt": "2",
    }


@pytest.mark.parametrize("key,value", [
    ("GITHUB_WORKFLOW_SHA", "b" * 40), ("GITHUB_RUN_ID", ""),
    ("GITHUB_RUN_ID", "01"), ("GITHUB_RUN_ATTEMPT", "0"), ("GITHUB_RUN_ATTEMPT", "-1"),
])
def test_native_workflow_provenance_rejects_missing_or_changed_identity(key, value):
    environment = {"GITHUB_WORKFLOW_SHA": "a" * 40, "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "2"}
    environment[key] = value
    with pytest.raises(ValueError):
        ci.workflow_provenance("a" * 40, environment)
