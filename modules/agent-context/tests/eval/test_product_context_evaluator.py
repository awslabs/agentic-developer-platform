"""Isolated fixture lifecycle and independent cleanup readback for evaluation."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from copy import deepcopy

import pytest

HARNESS = Path(__file__).resolve().parents[2] / "eval" / "product_context"
sys.path.insert(0, str(HARNESS))
from oracles import answer_fact_assertions, digest  # noqa: E402
from targets import Target, Unavailable  # noqa: E402
import targets  # noqa: E402
import engines  # noqa: E402

spec = importlib.util.spec_from_file_location("context_evaluation_runner", HARNESS / "runner.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


@pytest.fixture
def fact_evidence(tmp_path):
    oracle = json.loads((HARNESS / "answer-facts.json").read_text())
    source = runner.SOURCES[oracle["source_name"]]
    fixture_journal = os.environ.get("ADP_CONTEXT_FIXTURE_JOURNAL")
    if os.environ.get("ADP_CONTEXT_EVAL_MODE") in ("integration", "live"):
        assert fixture_journal, "fact oracle needs the owned wave fixture"
    if fixture_journal:
        target = Target(Path(os.environ["ADP_CONTEXT_TARGET_CONFIG"]), Path(fixture_journal).parent)
        target.login("owner")
        name = oracle["source_name"]
        fixture = target.journal["products"][name]
        raw = (target.directory / (name + "-source.md")).read_bytes()
        status, payload = target.search(name, source["query"])
        assert status == 200
        items = payload["items"]
    else:
        raw = b"# Click\nClick is a Python package for creating beautiful command line interfaces.\n"
        source = {**source, "sha256": digest(raw)}
        fixture = {"response": {"product_id": "owned-product"}, "asset": {"id": "owned-asset"}}
        items = [{"asset": {"id": "owned-asset", "product_id": "owned-product",
                            "source_ref": source["url"]}, "excerpt": raw.decode()}]
    return oracle["facts"], items, fixture, source, raw


def test_missing_capability_and_semantic_oracles(fact_evidence):
    facts, items, fixture, source, raw = fact_evidence
    answers = ("Click creates command line interfaces.",
               "Command line interfaces are built using Click.")
    for answer in answers:
        assert all(answer_fact_assertions(answer, items, fixture, source, raw, facts).values())
    assert not all(answer_fact_assertions("Click provides a universal graph.", items, fixture,
                                          source, raw, facts).values())
    altered = deepcopy(items)
    altered[0]["asset"]["source_ref"] = "https://example.invalid/stale"
    assert not all(answer_fact_assertions(answers[0], altered, fixture, source, raw, facts).values())
    cleanup = {"status": "passed", "assertions": {"owned_cleanup": True}}
    required = {"supported_document": ["source", "answer"], "future_capability": ["supported_fact"]}
    rows = [runner.result("supported_document", {"source": True, "answer": True}),
            runner.result("future_capability", {}, status="blocked")]
    incomplete = runner.finalize(required, rows, cleanup)
    assert incomplete["counts"]["blocked"] == 1
    assert not incomplete["accepted"]


def test_unavailable_capability_and_unsupported_facts_do_not_pass(fact_evidence):
    facts, items, fixture, source, raw = fact_evidence
    assert all(answer_fact_assertions("Click creates command line interfaces.", items, fixture,
                                      source, raw, facts).values())
    for answer in ("Click creates dashboards.", "Command line interfaces exist.", "Clickable creates CLIs.", ""):
        assert not all(answer_fact_assertions(answer, items, fixture, source, raw, facts).values())
    altered = deepcopy(items)
    altered[0]["excerpt"] = "A fabricated Click excerpt about creating command line interfaces."
    assert not all(answer_fact_assertions("Click creates command line interfaces.", altered, fixture,
                                          source, raw, facts).values())
    assert not all(answer_fact_assertions("Click creates command line interfaces.", items, fixture,
                                          source, raw, []).values())


@pytest.mark.parametrize("answer", [
    "Click does not create command line interfaces.",
    "Click never creates command line interfaces.",
    "Click cannot create command line interfaces.",
    "Click doesn't create command line interfaces.",
    "Click doesn’t create command line interfaces.",
    "Command line interfaces are not built using Click.",
    "Click creates command line interfaces. Click does not create command line interfaces.",
    "Click does not create command line interfaces. Click creates command line interfaces.",
    "Click creates command line interfaces; Click does not create command line interfaces.",
    "There is no doubt that Click does not create command line interfaces.",
    "Click does not actually create command line interfaces.",
    "Click creates no command line interfaces.",
    "Command line interfaces are built without Click.",
    "Command line interfaces are built using another package, not Click.",
])
def test_fact_oracle_rejects_explicit_negation_and_contradiction(fact_evidence, answer):
    facts, items, fixture, source, raw = fact_evidence
    checks = answer_fact_assertions(answer, items, fixture, source, raw, facts)
    assert checks["source_fact:click_builds_command_line_interfaces"]
    assert checks["citation_span"]
    assert not checks["answer_fact:click_builds_command_line_interfaces"]


@pytest.mark.parametrize("answer", [
    "Click creates command line interfaces. It is not a database.",
    "Click creates command line interfaces; it is not a database.",
    "Click creates command line interfaces, and it is not a database.",
    "Click is not a database; it creates command line interfaces.",
    "Click, which is not a database, creates command line interfaces.",
    "There is no doubt that Click creates command line interfaces.",
    "Without a doubt, Click creates command line interfaces.",
    "Click creates command line interfaces without extra work.",
    "Click creates command line interfaces with no extra work.",
    "Click not only creates command line interfaces, it also supports options.",
    "Click creates command line interfaces but does not create databases.",
    "Click does not create databases but creates command line interfaces.",
    "Command line interfaces are built using Click without extra work.",
])
def test_fact_oracle_keeps_supported_fact_with_unrelated_negation(fact_evidence, answer):
    facts, items, fixture, source, raw = fact_evidence
    assert all(answer_fact_assertions(answer, items, fixture, source, raw, facts).values())


def test_qualified_transport_and_fault_controls(tmp_path, monkeypatch):
    fixture_journal = os.environ.get("ADP_CONTEXT_FIXTURE_JOURNAL")
    if os.environ.get("ADP_CONTEXT_EVAL_MODE") in ("integration", "live"):
        assert fixture_journal, "wave evaluation requires the owned fixture journal"
    if fixture_journal:
        target = Target(Path(os.environ["ADP_CONTEXT_TARGET_CONFIG"]), Path(fixture_journal).parent)
        assert target.journal_path.resolve() == Path(fixture_journal).resolve()
        observations = []
        runner.qualify(target, lambda key, assertions, **_kwargs: observations.append(
            runner.result(key, assertions)))
        assert runner.finalize(runner.qualification_manifest(), observations,
                               {"status": "passed", "assertions": {"pending_runner_cleanup": True}})["accepted"]
        return

    config = tmp_path / "private.json"
    config.write_text("{}")
    config.chmod(0o600)
    cleanup_calls = []

    class ScopedTarget:
        def __init__(self, _config, directory):
            self.directory = directory
            self.journal = {"run_id": "unique-fixture-run", "products": {}}
            self.config = {"expected_identities": {
                "owner": {"org_id": "tenant-one"}, "nonmember": {"org_id": "tenant-two"}}}

        def login(self, actor):
            return {"org_id": "tenant-one" if actor == "owner" else "tenant-two", "is_admin": False}

        def clients(self, _actor):
            pass

        def setup(self, sources):
            self.journal["source_pins"] = {key: {pin: source[pin] for pin in ("url", "sha256", "revision")}
                                           for key, source in sources.items()}
            self.journal["products"] = {key: {"response": {"product_id": "product-" + key},
                                               "asset": {"id": "asset-" + key}} for key in sources}

        def cleanup(self):
            cleanup_calls.append(True)
            return {"status": "passed", "assertions": {"asset_removed": True, "product_archived": True}}

    source = {"url": "https://example.invalid/" + "a" * 40 + "/README.md",
              "revision": "a" * 40, "sha256": digest(b"fixture facts"), "fact": "fixture facts"}
    monkeypatch.setattr(runner, "SOURCES", {"document": source})
    monkeypatch.setattr(runner, "Target", ScopedTarget)
    monkeypatch.setattr(runner, "selected_cases", lambda _wave: [{"id": "s11-SCN-01"}])

    def execute_case(case, directory, _config, _mode, fixture_directory=None):
        assert fixture_directory == directory
        assert case["id"] == "s11-SCN-01"
        raw = b"# A pinned fixture with enough independent source text to verify citation spans. fixture facts"
        pinned = {**source, "sha256": digest(raw)}
        fixture = {"response": {"product_id": "product-document"}, "asset": {"id": "asset-document"}}
        items = [{"asset": {"id": "asset-document", "product_id": "product-document",
                            "source_ref": source["url"]}, "excerpt": raw.decode()}]
        controls = runner.fault_controls(items, fixture, pinned, raw)
        assert all(controls.values())
        return {"selector_executed": True, "no_skip_or_failure": True, "process_succeeded": True}, None, controls

    monkeypatch.setattr(runner, "execute_case", execute_case)
    comparisons = []

    def evaluate_stub(_target, *, include_enhanced):
        comparisons.append(include_enhanced)
        return {"complete": not include_enhanced}

    monkeypatch.setattr(runner, "evaluate_baselines", evaluate_stub)
    output = tmp_path / "report.json"
    assert runner.main(["--mode", "integration", "--wave", "w1", "--target-config", str(config),
                        "--output", str(output)]) == 0
    report = json.loads(output.read_text())
    assert report["fixture_identity"] == {"owner_bound": True, "foreign_bound": True,
                                          "ordinary_users": True, "different_tenants": True}
    assert report["fixture"]["run_id"] == report["fixture_run_id"] == "unique-fixture-run"
    assert report["results"][0]["evidence"] == dict.fromkeys(
        ("wrong_product", "fabricated_citation", "stale_revision", "missing_assertion",
         "skipped_selector", "failed_cleanup", "missing_capability"), True)
    assert cleanup_calls == [True]
    assert comparisons == [False]
    w3_output = tmp_path / "w3-report.json"
    assert runner.main(["--mode", "integration", "--wave", "w3", "--target-config", str(config),
                        "--output", str(w3_output)]) == 1
    w3_report = json.loads(w3_output.read_text())
    assert w3_report["incomplete_reason"] == "pinned_baseline_incomplete"
    assert w3_report["accepted"] is False
    assert comparisons == [False, True]


def test_missing_assertion_and_cleanup_fail_closed():
    required = {"s11-SCN-02": ["selector_executed", "no_skip_or_failure", "process_succeeded"]}
    success = runner.result("s11-SCN-02", dict.fromkeys(required["s11-SCN-02"], True))
    cleanup = {"status": "passed", "assertions": {"owned_asset_removed": True}}
    assert runner.finalize(required, [success], cleanup)["accepted"]
    for fault in ("missing_assertion", "skipped", "blocked", "absent", "failed_cleanup"):
        row, observed = deepcopy(success), deepcopy(cleanup)
        if fault == "missing_assertion":
            del row["assertions"]["selector_executed"]
        elif fault in ("skipped", "blocked"):
            row["status"] = fault
        elif fault == "failed_cleanup":
            observed["assertions"]["owned_asset_removed"] = False
        results = [] if fault == "absent" else [row]
        verdict = runner.finalize(required, results, observed)
        assert not verdict["accepted"], fault
        assert verdict["counts"]["passed"] != 1 or fault == "failed_cleanup"
        if fault == "absent":
            assert verdict["counts"]["not_run"] == 1


def test_cleanup_observer_error_writes_incomplete_report(tmp_path, monkeypatch):
    config = tmp_path / "private.json"
    config.write_text("{}")

    class BrokenObserver:
        def __init__(self, _config, directory):
            self.directory = directory
            self.journal = {"run_id": "fixture-run", "products": {}}

        def setup(self, _sources):
            self.journal["source_pins"] = {}

        def cleanup(self):
            raise RuntimeError("sensitive observer exception")

    monkeypatch.setattr(runner, "Target", BrokenObserver)
    monkeypatch.setattr(runner, "authenticate_target", lambda _target: {"owner_bound": True})
    monkeypatch.setattr(runner, "selected_cases", lambda _wave: [{"id": "s11-SCN-02"}])
    monkeypatch.setattr(runner, "execute_case", lambda *_args: (
        {"selector_executed": True, "no_skip_or_failure": True, "process_succeeded": True}, None, {}))
    output = tmp_path / "report.json"
    assert runner.main(["--mode", "integration", "--wave", "w1", "--target-config", str(config),
                        "--output", str(output)]) == 1
    report = json.loads(output.read_text())
    assert report["counts"]["passed"] == 1
    assert not report["accepted"]
    assert report["cleanup"]["status"] == "failed"
    assert report["incomplete_reason"] == "cleanup_observer_failed:RuntimeError"
    assert "sensitive" not in output.read_text()


@pytest.mark.parametrize("fault", ["third_activation", "cleanup_incomplete"])
def test_recovery_or_child_cleanup_failure_keeps_final_report_incomplete(tmp_path, monkeypatch, fault):
    config = tmp_path / "private.json"
    config.write_text(json.dumps({"base_url": "https://example.invalid"}))
    config.chmod(0o600)
    source = {"url": "https://example.invalid/" + "a" * 40,
              "sha256": digest(b"fixture"), "revision": "a" * 40}
    monkeypatch.setattr(runner, "SOURCES", {"owned": source})
    monkeypatch.setattr(runner, "authenticate_target", lambda _target: {"owner_bound": True})
    monkeypatch.setattr(runner, "selected_cases", lambda _wave: [{"id": "s12-SCN-04"}])
    monkeypatch.setattr(runner, "evaluate_baselines", lambda *_args, **_kwargs: {"complete": True})

    def setup(target, _sources):
        target.journal["source_pins"] = {"owned": source}
        target.journal["products"]["owned"] = {"response": {
            "product_id": "product-one", "project_id": "project-one"}, "asset": {"id": "asset-one"}}
        target.save()

    monkeypatch.setattr(Target, "setup", setup)

    def api(_target, method, path, body=None, *, actor="owner", headers=None):
        if path == "/chat/sessions/child-session/project":
            return 200, {"product_id": "product-one", "project_id": "project-one"}
        if path == "/chat/sessions/child-session/end":
            return 200, {}
        if path == "/chat/sessions/child-session/mode":
            return 200, {"mode": "persistent", "health": "ending" if fault == "cleanup_incomplete" else "ended"}
        if path == "/agent-context/assets/asset-one":
            return (204 if method == "DELETE" else 404), None
        if path == "/v1/products/product-one/projects/project-one":
            return 200, {"revision": 1, "archived_at": "fixture-clock"}
        raise AssertionError((method, path))

    monkeypatch.setattr(Target, "api", api)
    monkeypatch.setattr(Target, "search", lambda *_args: (200, {"items": []}))
    monkeypatch.setattr(targets.time, "sleep", lambda _seconds: None)

    def execute_case(_case, _directory, _config, _mode, fixture_directory):
        child = Target(config, fixture_directory)
        child.journal["owned_chat_sessions"] = ["child-session"]
        child.save()
        if fault == "third_activation":
            release_path = HARNESS.parents[1] / "scripts" / "product-context-release.py"
            release_spec = importlib.util.spec_from_file_location("s12_release_recovery", release_path)
            release = importlib.util.module_from_spec(release_spec)
            release_spec.loader.exec_module(release)
            release.rehearse_recovery({}, {}, {}, {}, 2)
        return {"selector_executed": True, "no_skip_or_failure": True,
                "process_succeeded": True}, None, {}

    monkeypatch.setattr(runner, "execute_case", execute_case)
    output = tmp_path / "report.json"
    assert runner.main(["--mode", "integration", "--wave", "w1", "--target-config", str(config),
                        "--output", str(output)]) == 1
    report = json.loads(output.read_text())
    assert report["accepted"] is False
    assert report["cleanup"]["assertions"]["chat_session:child-session"] is (fault == "third_activation")
    assert report["cleanup"]["status"] == ("failed" if fault == "cleanup_incomplete" else "passed")
    assert report["counts"]["not_run"] == (1 if fault == "third_activation" else 0)
    if fault == "third_activation":
        assert report["incomplete_reason"] == "ValueError"
    assert json.loads((tmp_path / "report" / "fixtures.json").read_text())["owned_chat_sessions"] == ["child-session"]


def test_two_fresh_owned_fixture_namespaces_and_cleanup(tmp_path, monkeypatch):
    raw = b"# Independently pinned documentation\n"
    sources = {"document": {"url": "https://example.invalid/" + "a" * 40 + "/README.md",
                            "sha256": digest(raw), "revision": "a" * 40}}
    config = tmp_path / "private.json"
    config.write_text(json.dumps({"base_url": "https://example.invalid"}))
    config.chmod(0o600)

    class Download:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self, _):
            return raw

    monkeypatch.setattr(targets, "urlopen", lambda *_args, **_kwargs: Download())
    namespaces = set()
    def build_api(target, names, state):
        def api(method, path, body=None, **_kwargs):
            if method == "POST" and path == "/v1/products":
                names.append(body["name"])
                return 201, {"product_id": "product-" + target.journal["run_id"],
                             "project_id": "project"}
            if method == "POST" and path == "/agent-context/assets":
                return 201, {"id": "asset-" + target.journal["run_id"]}
            if path.startswith("/agent-context/assets/"):
                if method == "DELETE":
                    state["asset_removed"] = True
                    return 204, None
                return (404 if state["asset_removed"] else 200), None
            if path.endswith("/lifecycle"):
                state["archived"] = True
                return 200, {}
            return 200, {"revision": 1, "archived_at": "today" if state["archived"] else None}

        return api

    for attempt in range(2):
        target = Target(config, tmp_path / f"attempt-{attempt}")
        target.sessions["owner"] = {"access_token": "test"}
        names = []
        state = {"asset_removed": False, "archived": False}
        monkeypatch.setattr(target, "api", build_api(target, names, state))
        monkeypatch.setattr(target, "search", lambda *_args, state=state: (200, {"items": [] if state["asset_removed"] else [1]}))
        target.setup(sources)
        assert len(names) == 1
        namespaces.add(names[0])
        assert target.journal["source_pins"]["document"]["sha256"] == digest(raw)
        cleanup = target.cleanup()
        assert cleanup["status"] == "passed"
        assert cleanup["assertions"] == {"document:asset_removed": True,
                                         "document:search_invalidated": True,
                                         "document:product_archived": True}
        assert json.loads(target.journal_path.read_text())["cleanup_attempts"] == [cleanup]
        with pytest.raises(Unavailable, match="fresh_namespace_required"):
            target.setup(sources)
    assert len(namespaces) == 2


def test_parent_cleanup_closes_executions_opened_by_child_selector(tmp_path, monkeypatch):
    config = tmp_path / "private.json"
    config.write_text(json.dumps({"base_url": "https://example.invalid"}))
    config.chmod(0o600)
    target = Target(config, tmp_path / "attempt")
    target.sessions["owner"] = {"access_token": "test"}
    targets.write_private(target.directory / "operations.json", [["owner", "owned-operation"]])
    observed = []

    def close(tool, arguments, *, actor):
        observed.append((tool, arguments["operation_ref"], actor))
        return {}, {"state": "closed", "cleanup_status": "confirmed"}

    monkeypatch.setattr(target, "mcp", close)
    outcome = target.cleanup()
    assert observed == [("adp___execution_close", "owned-operation", "owner")]
    assert outcome["assertions"]["execution:owned-operation"] is True
    targets.write_private(target.directory / "operations.json", [["unknown-actor", "bad"]])
    outcome = target.cleanup()
    assert not outcome["assertions"]["execution_journal_valid"]
    assert outcome["status"] == "failed"
    assert len(json.loads(target.journal_path.read_text())["cleanup_attempts"]) == 2


@pytest.mark.parametrize("fault", [None, "foreign_run", "foreign_product", "foreign_source",
                                   "malformed", "missing"])
def test_parent_cleanup_reads_child_owned_chats_without_losing_identity(tmp_path, monkeypatch, fault):
    config = tmp_path / "private.json"
    config.write_text(json.dumps({"base_url": "https://example.invalid"}))
    config.chmod(0o600)
    parent = Target(config, tmp_path / "attempt")
    parent.journal["products"]["owned"] = {"response": {
        "product_id": "product-one", "project_id": "project-one"}}
    parent.save()
    child = Target(config, parent.directory)
    child.journal["owned_chat_sessions"] = ["child-session"]
    child.save()
    journal_path = parent.journal_path
    if fault == "foreign_run":
        child.journal["run_id"] = "foreign-run"
        child.save()
    elif fault == "foreign_product":
        child.journal["products"]["owned"]["response"]["product_id"] = "foreign-product"
        child.save()
    elif fault == "foreign_source":
        child.journal["source_pins"] = {"owner": "foreign-source"}
        child.save()
    elif fault == "malformed":
        journal_path.write_text("{")
    elif fault == "missing":
        journal_path.unlink()

    requests = []

    def api(method, path, body=None, *, actor="owner", headers=None):
        requests.append((method, path))
        if path == "/chat/sessions/child-session/project":
            return 200, {"product_id": "product-one", "project_id": "project-one"}
        if path == "/chat/sessions/child-session/end":
            return 200, {}
        if path == "/chat/sessions/child-session/mode":
            return 200, {"mode": "persistent", "health": "ended"}
        if path == "/v1/products/product-one/projects/project-one":
            return 200, {"revision": 1, "archived_at": "fixture-clock"}
        raise AssertionError((method, path))

    monkeypatch.setattr(parent, "api", api)
    if fault:
        with pytest.raises(Unavailable, match="invalid_fixture_journal"):
            parent.cleanup()
        assert not requests
        assert (not journal_path.exists()) if fault == "missing" else journal_path.read_text() == (
            "{" if fault == "malformed" else json.dumps(child.journal, indent=2))
    else:
        outcome = parent.cleanup()
        assert outcome["status"] == "passed"
        assert outcome["assertions"]["chat_session:child-session"] is True
        assert ("POST", "/chat/sessions/child-session/end") in requests
        assert json.loads(journal_path.read_text())["owned_chat_sessions"] == ["child-session"]


@pytest.mark.parametrize("timed_out", [False, True])
def test_parent_cleanup_reloads_child_chat_sidecar_and_retains_private_evidence(
    tmp_path, monkeypatch, timed_out,
):
    config = tmp_path / "private.json"
    targets.write_private(config, {"base_url": "https://example.invalid",
                                   "playwright_module": "/private/playwright"})
    parent = Target(config, tmp_path / "run-one")
    parent.sessions["owner"] = {"access_token": "fixture"}
    parent.journal["products"]["owner"] = {"response": {
        "product_id": "owned-product", "project_id": "owned-project"}}
    parent.save()
    child = Target(config, parent.directory)
    child.sessions["owner"] = parent.sessions["owner"]

    def browser(_command, *, payload, timeout):
        request = json.loads(payload)
        targets.write_private(Path(request["session_journal"]), {
            "run_id": request["run_id"], "product_id": request["product_id"],
            "project_id": request["project_id"], "sessions": ["child-session"],
            "complete": not timed_out,
        })
        if timed_out:
            raise subprocess.TimeoutExpired("node", 150)
        return 0, json.dumps({"session_id": "child-session"})

    monkeypatch.setattr(targets, "run", browser)
    if timed_out:
        with pytest.raises(Unavailable, match="served_chat_observation_failed"):
            child.chat("owner", "question", "fact")
    else:
        assert child.chat("owner", "question", "fact") == "child-session"
    assert "owned_chat_sessions" not in parent.journal
    assert "chat_sidecars" not in parent.journal
    workflow = (HARNESS.parents[3] / ".github/workflows/product-context-evaluation.yml").read_text()
    assert "run-*/chat-sessions-*.json" in workflow
    assert len(list(tmp_path.glob("run-*/chat-sessions-*.json"))) == 1
    requested = []

    def api(method, path, *_args, **_kwargs):
        requested.append((method, path))
        if path == "/chat/sessions/child-session/project":
            return 200, {"product_id": "owned-product", "project_id": "owned-project"}
        if path == "/chat/sessions/child-session/end":
            return 200, {}
        if path == "/chat/sessions/child-session/mode":
            return 200, {"mode": "persistent", "health": "ended"}
        if path == "/v1/products/owned-product/projects/owned-project":
            return 200, {"revision": 1, "archived_at": "fixture-clock"}
        raise AssertionError((method, path))

    parent.api = api
    cleanup = parent.cleanup()
    assert cleanup["assertions"]["chat_session:child-session"] is True
    assert cleanup["assertions"]["chat_observation:" + child.journal["chat_sidecars"][0]] is not timed_out
    assert cleanup["status"] == ("failed" if timed_out else "passed")
    assert ("POST", "/chat/sessions/child-session/end") in requested
    assert parent.journal["owned_chat_sessions"] == ["child-session"]


@pytest.mark.parametrize("fault", ["missing", "unreadable", "malformed", "invalid_record"])
def test_lost_child_operation_journal_fails_cleanup_and_attachment(tmp_path, monkeypatch, fault):
    config = tmp_path / "private.json"
    config.write_text(json.dumps({"base_url": "https://example.invalid", "cli": "/unused/adp"}))
    config.chmod(0o600)
    target = Target(config, tmp_path / "attempt")
    target.sessions["owner"] = {"access_token": "test"}
    target.journal["products"]["document"] = {
        "response": {"product_id": "owned-product", "project_id": "owned-project"},
        "asset": {"id": "owned-asset"},
    }
    target.save()
    child = Target(config, target.directory)
    child.environments["owner"] = {}
    receipt = {"execution_id": "owned-execution", "operation_ref": "owned-operation"}
    monkeypatch.setattr(targets, "run", lambda *_args, **_kwargs: (
        0, json.dumps({"result": {"content": [{"text": json.dumps(receipt)}]}})))
    child.mcp("knowledge___search", {"query": "Click"})
    assert not target.operations
    operation_path = target.directory / "operations.json"
    assert json.loads(operation_path.read_text()) == [["owner", "owned-operation"]]
    if fault == "missing":
        operation_path.unlink()
    elif fault == "unreadable":
        original_read = Path.read_text

        def read_text(path, *args, **kwargs):
            if path == operation_path:
                raise PermissionError("unreadable journal")
            return original_read(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_text)
    elif fault == "malformed":
        operation_path.write_text("{")
    else:
        operation_path.write_text(json.dumps([["owner", ""]]))

    observed = []

    def api(method, path, *_args, **_kwargs):
        observed.append((method, path))
        if path == "/agent-context/assets/owned-asset":
            return (204 if method == "DELETE" else 404), None
        return 200, {"revision": 1, "archived_at": "today"}

    monkeypatch.setattr(target, "api", api)
    monkeypatch.setattr(target, "search", lambda *_args: (200, {"items": []}))
    outcome = target.cleanup()
    assert outcome["status"] == "failed"
    assert outcome["assertions"]["execution_journal_valid"] is False
    assert outcome["assertions"]["document:asset_removed"] is True
    assert outcome["assertions"]["document:product_archived"] is True
    assert ("DELETE", "/agent-context/assets/owned-asset") in observed
    assert json.loads(target.journal_path.read_text())["cleanup_attempts"] == [outcome]
    with pytest.raises(Unavailable, match="invalid_execution_journal"):
        Target(config, target.directory)


def test_fresh_fixture_initializes_private_operation_journal(tmp_path):
    config = tmp_path / "private.json"
    config.write_text(json.dumps({"base_url": "https://example.invalid"}))
    config.chmod(0o600)
    target = Target(config, tmp_path / "attempt")
    operation_path = target.directory / "operations.json"
    assert json.loads(operation_path.read_text()) == []
    assert operation_path.stat().st_mode & 0o077 == 0
    assert Target(config, target.directory).operations == []


def test_installed_chat_uses_real_browser_and_journals_server_session(tmp_path, monkeypatch):
    config = tmp_path / "private.json"
    config.write_text(json.dumps({"base_url": "https://example.invalid", "playwright_module": "/private/playwright"}))
    config.chmod(0o600)
    target = Target(config, tmp_path / "attempt")
    target.sessions["owner"] = {"access_token": "fixture", "id_token": "fixture"}
    target.journal["products"] = {"owner": {"response": {"product_id": "owned-product", "project_id": "owned-project"}}}
    target.save()
    observed = []

    def browser(command, *, payload, timeout):
        input_data = json.loads(payload)
        observed.append((command, input_data, timeout))
        targets.write_private(Path(input_data["session_journal"]), {
            "run_id": input_data["run_id"], "product_id": input_data["product_id"],
            "project_id": input_data["project_id"], "sessions": ["server-issued-id"],
            "complete": True,
        })
        return 0, json.dumps({"session_id": "server-issued-id"})

    monkeypatch.setattr(targets, "run", browser)
    assert target.chat("owner", "independent question", "independent fact") == "server-issued-id"
    assert observed[0][1]["mode"] == "chat" and observed[0][1]["product_id"] == "owned-product"
    assert observed[0][0][1].endswith("browser.cjs")
    assert json.loads(target.journal_path.read_text())["owned_chat_sessions"] == ["server-issued-id"]
    name = target.journal["chat_sidecars"][0]

    def api(method, path, *_args, **_kwargs):
        if path == "/chat/sessions/server-issued-id/project":
            return 200, {"product_id": "owned-product", "project_id": "owned-project"}
        if path == "/chat/sessions/server-issued-id/end":
            return 200, {}
        if path == "/chat/sessions/server-issued-id/mode":
            return 200, {"mode": "persistent", "health": "ended"}
        if path == "/v1/products/owned-product/projects/owned-project":
            return 200, {"revision": 1, "archived_at": "fixture-clock"}
        raise AssertionError((method, path))

    target.api = api
    cleanup = target.cleanup()
    assert cleanup["assertions"]["chat_observation:" + name] is True
    assert cleanup["assertions"]["chat_session:server-issued-id"] is True
    assert cleanup["status"] == "passed"


@pytest.mark.parametrize("failure", ["timeout", "crash", "invalid_output"])
def test_chat_child_failure_preserves_server_session_for_owned_cleanup(tmp_path, monkeypatch, failure):
    script = tmp_path / "fake-playwright.cjs"
    ending = {"timeout": "await new Promise(() => setInterval(() => {}, 1000));",
              "crash": "process.exit(7);",
              "invalid_output": "process.stdout.write('not-json'); process.exit(0);"}[failure]
    script.write_text("""
      const { EventEmitter } = require('node:events');
      module.exports.chromium = { launch: async () => ({
        newContext: async () => ({
          route: async () => {}, addInitScript: async () => {},
          newPage: async () => {
            const page = new EventEmitter();
            page.waitForResponse = () => new Promise(() => {});
            page.goto = async () => {
              const socket = new EventEmitter();
              page.emit('websocket', socket);
              socket.emit('framesent', { payload: JSON.stringify({ action: 'create-session', request_id: 'request' }) });
              socket.emit('framereceived', { payload: JSON.stringify({ request_id: 'request', session_id: 'owned-session' }) });
              ENDING
            };
            return page;
          }
        }), close: async () => {}
      }) };
    """.replace("ENDING", ending))
    config = tmp_path / "private.json"
    targets.write_private(config, {"base_url": "https://example.invalid", "playwright_module": str(script)})
    target = Target(config, tmp_path / "attempt")
    target.sessions["owner"] = {"access_token": "fixture", "id_token": "fixture"}
    target.journal["products"] = {"owner": {"response": {
        "product_id": "owned-product", "project_id": "owned-project"}}}
    target.save()
    original_run = targets.run
    timeouts = []

    def timed_browser(command, *, payload, timeout):
        try:
            return original_run(command, payload=payload, timeout=1)
        except subprocess.TimeoutExpired:
            timeouts.append(True)
            raise

    monkeypatch.setattr(targets, "run", timed_browser)
    with pytest.raises(Unavailable, match="served_chat_observation_failed"):
        target.chat("owner", "question", "expected fact")
    assert bool(timeouts) is (failure == "timeout")
    assert target.journal["owned_chat_sessions"] == ["owned-session"]
    name = target.journal["chat_sidecars"][0]
    sidecar = target.directory / name
    assert sidecar.stat().st_mode & 0o077 == 0
    assert json.loads(sidecar.read_text())["complete"] is False
    observed = []

    def api(method, path, *_args, **_kwargs):
        observed.append((method, path))
        if path == "/chat/sessions/owned-session/project":
            return 200, {"product_id": "owned-product", "project_id": "owned-project"}
        if path == "/chat/sessions/owned-session/end":
            return 200, {}
        if path == "/chat/sessions/owned-session/mode":
            return 200, {"mode": "persistent", "health": "ended"}
        if path == "/v1/products/owned-product/projects/owned-project":
            return 200, {"revision": 1, "archived_at": "fixture-clock"}
        raise AssertionError((method, path))

    target.api = api
    outcome = Target(config, target.directory)
    outcome.sessions["owner"] = target.sessions["owner"]
    outcome.api = api
    cleanup = outcome.cleanup()
    assert cleanup["assertions"]["chat_session:owned-session"] is True
    assert cleanup["assertions"]["chat_observation:" + name] is False
    assert cleanup["status"] == "failed"
    assert ("POST", "/chat/sessions/owned-session/end") in observed

    recorded = json.loads(sidecar.read_text())
    recorded["product_id"] = "foreign-product"
    targets.write_private(sidecar, recorded)
    with pytest.raises(Unavailable, match="invalid_chat_session_journal"):
        outcome.cleanup()
    recorded["product_id"] = "owned-product"
    targets.write_private(sidecar, recorded)
    tampered = json.loads(target.journal_path.read_text())
    tampered.pop("chat_sidecars")
    targets.write_private(target.journal_path, tampered)
    with pytest.raises(Unavailable, match="invalid_chat_session_journal"):
        Target(config, target.directory).cleanup()


def test_fixture_source_pins_cannot_change_on_retry(tmp_path):
    config = tmp_path / "private.json"
    config.write_text(json.dumps({"base_url": "https://example.invalid"}))
    config.chmod(0o600)
    target = Target(config, tmp_path / "attempt")
    target.journal["source_pins"] = {"document": {"url": "pinned", "sha256": "digest", "revision": "r"}}
    target.save()
    with pytest.raises(Unavailable, match="fixture_source_pins_changed"):
        target.setup({"document": {"url": "changed", "sha256": "digest", "revision": "r"}})
    assert target.journal["products"] == {}


def test_comparison_provenance_and_engine_decisions(tmp_path, monkeypatch):
    tasks = json.loads(engines.TASKS.read_text())["cases"]
    assert {task["kind"] for task in tasks} == {"python", "ts-js", "document", "l5-fixture"}
    assert len({task["id"] for task in tasks}) == len(tasks) == 5
    assert all("revision" in task["source"] and "sha256" in task["source"]
               for task in tasks if task.get("source", {}).get("url"))
    raw = b"# Pinned document\nClick is a Python package for creating beautiful command line interfaces.\n"
    source = {"url": "https://example.invalid/" + "a" * 40 + "/README.md",
              "revision": "a" * 40, "sha256": digest(raw)}
    (tmp_path / "owner-source.md").write_bytes(raw)

    class ScopedTarget:
        directory = tmp_path
        config = {"model_id": "model-pinned-test"}
        journal = {"source_pins": {"owner": source},
                   "products": {"owner": {"response": {"product_id": "one"},
                                          "asset": {"id": "asset-one"}}}}

        def search(self, name, query):
            assert (name, query) == ("owner", tasks[3]["expected"]["fact"])
            return 200, {"items": [{"asset": {"id": "asset-one", "product_id": "one",
                                              "source_ref": source["url"]}, "excerpt": raw.decode()}],
                         "usage": {"model_tokens": 17}}

    selected = [tasks[0], tasks[3]]
    monkeypatch.setattr(engines, "pinned_bytes", lambda task, target, root: (
        (b"def evidence_assertions():\n    source_revision = citation_span\n",
         {"revision": "b" * 40, "path": "oracles.py", "sha256": digest(b"code")})
        if task["id"] == selected[0]["id"] else (raw, source)))
    report = engines.evaluate(ScopedTarget(), selected)
    assert report["complete"]
    code, document = report["tasks"]
    assert code["direct"]["status"] == "passed"
    assert code["current"]["status"] == "unavailable"
    assert code["decision"]["engine"] == "direct_repository_search"
    assert document["current"]["status"] == "passed"
    assert document["current"]["usage"] == {"model_tokens": 17}
    assert document["decision"]["engine"] == "current_context"
    assert document["direct"]["usage"]["basis"] == "local_literal_search"
    assert {row["direct"]["citation"]["revision"] for row in report["tasks"]} == {"a" * 40, "b" * 40}
    assert all(row["direct"]["elapsed_seconds"] >= 0 for row in report["tasks"])
    assert all(candidate["decision"] == "not_selected" for candidate in report["candidates"])
    assert not engines.evaluate(ScopedTarget(), [{**selected[0], "expected": {"fact": "unsupported",
                                                                                  "span": "missing"}}])["complete"]
    unsupported_direct = {**selected[1], "expected": {**selected[1]["expected"], "span": "absent citation"}}
    failed = engines.evaluate(ScopedTarget(), [unsupported_direct])
    assert failed["tasks"][0]["current"]["status"] == "passed"
    assert failed["tasks"][0]["direct"]["status"] == "failed"
    assert not failed["complete"]


def test_enhanced_comparison_uses_independent_two_product_oracle(monkeypatch):
    sources = {
        "owner": {"revision": "a" * 40, "sha256": digest(b"Product one publishes a cited fact."),
                  "fact": "Product one publishes a cited fact.", "product": "one"},
        "other": {"revision": "b" * 40, "sha256": digest(b"Product two has an unrelated fact."),
                  "fact": "Product two has an unrelated fact.", "product": "two"},
    }

    class TargetFixture:
        config = {"model_id": "fixture-model"}
        journal = {"products": {
            name: {"response": {"product_id": row["product"]}, "asset": {"id": "asset-" + name}}
            for name, row in sources.items()}}

        def api(self, method, path, body):
            name = path.split("/")[3]
            name = next(key for key, row in sources.items() if row["product"] == name)
            row = sources[name]
            assert method == "POST"
            assert body == {"question": row["fact"], "source_filters": ["asset-" + name]}
            return 200, {"sections": [{"claims": [{"source_id": "asset-" + name,
                         "native_revision": row["revision"], "analyzed_revision": row["revision"],
                         "text": row["fact"], "evidence": [{"ref": "source:1"}],
                         "citation_id": "observed-citation"}]}],
                         "coverage": {"status": "complete"}, "mixed_revisions": [],
                         "usage": {"model_tokens": 12}}

        def search(self, name, query):
            row = sources[name]
            assert query == row["fact"]
            return 200, {"items": [{"asset": {"id": "asset-" + name, "product_id": row["product"],
                                                    "source_ref": row["url"]},
                                     "excerpt": row["raw"].decode()}], "usage": {"model_tokens": 3}}

    target = TargetFixture()
    tasks = []
    for name, source in sources.items():
        source["raw"] = (source["fact"] + " The evidence is independently pinned to the original document.").encode()
        source["sha256"] = digest(source["raw"])
        source["url"] = "https://example.invalid/" + source["revision"] + "/README.md"
        task = {"id": name, "kind": "document", "source_name": name,
                "expected": {"fact": source["fact"], "span": source["fact"]}}
        tasks.append(task)
        observation = engines.enhanced_observation(target, task, source, source["raw"])
        assert observation["status"] == "passed"
        assert all(observation["assertions"].values())
        assert observation["usage"] == {"model_tokens": 12}
        assert observation["transport"] == "authenticated_product_explain"
    target.journal["source_pins"] = sources
    target.directory = HARNESS
    monkeypatch.setattr(engines, "pinned_bytes", lambda task, *_: (
        sources[task["source_name"]]["raw"], sources[task["source_name"]]))
    report = engines.evaluate(target, tasks, include_enhanced=True)
    assert report["complete"]
    assert {row["id"] for row in report["tasks"]} == set(sources)
    assert all(row["direct"]["status"] == "passed" and row["current"]["status"] == "passed"
               and row["enhanced"]["status"] == "passed" for row in report["tasks"])


def test_w3_runner_does_not_accept_unimplemented_or_unverified_installed_journey(tmp_path):
    case = next(case for case in runner.selected_cases("w3") if case["id"] == "s12-SCN-03")
    assert case["selector"] == "modules/agent-context/tests/test_product_context_release.py::test_installed_product_journeys"
    assert case["phase"] == "automatic-e2e"
    assertions, status, evidence = runner.execute_case(case, tmp_path, tmp_path / "absent-target.json",
                                                       "integration", tmp_path)
    assert status == "blocked" or not all(assertions.values())
    assert evidence.get("reason") == "selector_not_implemented" or evidence.get("junit_sha256")


@pytest.mark.parametrize("fault", ["no_evidence", "foreign_source", "stale_revision", "missing_span",
                                     "missing_usage", "denied", "partial", "unregistered",
                                     "wrong_digest", "mixed", "malformed"])
def test_enhanced_comparison_does_not_invent_installed_evidence(fault):
    raw = b"A separately pinned source states the expected fact."
    source = {"revision": "a" * 40, "sha256": digest(raw)}
    task = {"source_name": "owner", "expected": {"fact": "expected fact", "span": "separately pinned source"}}
    claim = {"source_id": "asset-owner", "native_revision": source["revision"],
             "analyzed_revision": source["revision"], "text": raw.decode(),
             "evidence": [{"ref": "source:1"}], "citation_id": "observed-citation"}
    payload = {"sections": [{"claims": [claim]}], "coverage": {"status": "complete"},
               "mixed_revisions": []}
    if fault == "no_evidence":
        claim["evidence"] = []
    elif fault == "foreign_source":
        claim["source_id"] = "asset-foreign"
    elif fault == "stale_revision":
        claim["analyzed_revision"] = "b" * 40
    elif fault == "missing_span":
        claim["text"] = "expected fact"
    elif fault == "partial":
        payload["coverage"]["status"] = "partial"
    elif fault == "mixed":
        payload["mixed_revisions"] = [{"source_id": "asset-owner"}]
    elif fault == "malformed":
        payload["sections"] = [{"claims": [{**claim, "text": None}]}]
    elif fault == "wrong_digest":
        source["sha256"] = "0" * 64

    class TargetFixture:
        config = {"model_id": "fixture-model"}
        journal = {"products": {"owner": {"response": {"product_id": "one"},
                                         "asset": {"id": "asset-owner"}}}}

        def api(self, method, path, body):
            assert path == "/agent-context/products/one/explain"
            return (404, None) if fault == "denied" else (200, payload)

    name = "unregistered" if fault == "unregistered" else "owner"
    observation = engines.enhanced_observation(TargetFixture(), {**task, "source_name": name}, source, raw)
    if fault == "unregistered":
        assert observation["status"] == "unavailable"
    elif fault == "missing_usage":
        assert observation["status"] == "passed"
        assert observation["usage"] is None
    else:
        assert observation["status"] == "failed"


def test_direct_baseline_rejects_changed_pinned_bytes(tmp_path, monkeypatch):
    class Download:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def read(self, _):
            return b"changed bytes"

    monkeypatch.setattr(engines, "urlopen", lambda *_args, **_kwargs: Download())
    task = json.loads(engines.TASKS.read_text())["cases"][1]
    with pytest.raises(Unavailable, match="baseline_source_digest_mismatch"):
        engines.pinned_bytes(task, None, tmp_path)
