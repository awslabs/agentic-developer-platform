"""Isolated fixture lifecycle and independent cleanup readback for evaluation."""

import importlib.util
import json
import os
from pathlib import Path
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
    monkeypatch.setattr(runner, "evaluate_baselines", lambda _target: {"complete": True})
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
