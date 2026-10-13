import json
from xml.etree import ElementTree

import pytest

from tests.e2e.tools import runner

SHA = "a" * 40
IMAGE = "example.invalid/adp-tools-facade@sha256:" + "b" * 64
GATEWAY_IMAGE = "example.invalid/adp-gateway@sha256:" + "c" * 64


class FixtureClient:
    version = "1.0.0"

    def __init__(self, command):
        self.command = command

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def request(self, method):
        assert method == "tools/list"
        return {"tools": [{"name": "websearch___search"}]}


def evaluate(tmp_path, monkeypatch, *, cases=runner.SCENARIOS, pattern="SCN-TLS-0017"):
    monkeypatch.setattr(runner, "verify_gateway", lambda url: None)
    success = runner.evaluate(pattern, tmp_path, "https://example.invalid", SHA, GATEWAY_IMAGE, IMAGE,
                              scenarios=cases, client_factory=FixtureClient, command=["adp", "mcp"])
    return success, json.loads((tmp_path / "evidence.json").read_text())


def test_filter_publishes_per_scenario_tags_and_junit(tmp_path, monkeypatch):
    success, report = evaluate(tmp_path, monkeypatch)
    assert not success
    assert report["live_attestation"] is False
    assert report["evidence_schema"] == "workflow-evaluation/v1"
    assert report["deployed_revisions"] == {"gateway": SHA, "gateway_image": GATEWAY_IMAGE,
                                            "facade_image": IMAGE}
    assert report["scenarios"][0]["tags"] == ["@scenario SCN-TLS-0017", "@story TLS-C06"]
    assert report["scenarios"][0]["status"] == "blocked"
    assert report["scenarios"][0]["observations"]["tools_list_sha256"]
    suite = ElementTree.parse(tmp_path / "junit.xml").getroot()
    assert suite.attrib["tests"] == "1" and suite.attrib["failures"] == "1"


def test_missing_filter_rejected(tmp_path, monkeypatch):
    success, report = evaluate(tmp_path, monkeypatch, pattern="SCN-TLS-9999")
    assert not success and report["error"] == "ValueError"
    suite = ElementTree.parse(tmp_path / "junit.xml").getroot()
    assert suite.attrib["failures"] == "1"


def test_skipped_scenario_remains_visible_and_fails(tmp_path, monkeypatch):
    cases = (runner.Scenario("SCN-TLS-0099", ("TLS-C06",), "missing_fixture"),)
    success, report = evaluate(tmp_path, monkeypatch, cases=cases, pattern="SCN-TLS-0099")
    assert success is False
    assert report["scenarios"][0]["status"] == "not-run"
    assert ElementTree.parse(tmp_path / "junit.xml").getroot().attrib["failures"] == "1"


def test_unverifiable_gateway_publishes_failure_not_a_false_pass(tmp_path, monkeypatch):
    def unavailable(_):
        raise ValueError("revision unverified")

    monkeypatch.setattr(runner, "verify_gateway", unavailable)
    assert not runner.evaluate("SCN-TLS-00*", tmp_path, "https://example.invalid", SHA,
                               GATEWAY_IMAGE, IMAGE, client_factory=FixtureClient, command=["adp", "mcp"])
    report = json.loads((tmp_path / "evidence.json").read_text())
    assert report["error"] == "ValueError" and report["scenarios"][0]["status"] == "not-run"


def test_incomplete_image_binding_refused(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="verified gateway"):
        runner.evaluate("SCN-TLS-00*", tmp_path, "https://example.invalid", SHA,
                        "latest", IMAGE, client_factory=FixtureClient, command=["adp", "mcp"])


def test_workflow_requires_protected_identity_and_verified_images():
    from pathlib import Path

    import yaml

    workflow = yaml.load(
        (Path(__file__).resolve().parents[3] / ".github/workflows/tools-live-evaluation.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    assert list(workflow["on"]) == ["workflow_dispatch"]
    job = workflow["jobs"]["evaluate"]
    assert job["runs-on"] == "arc-runner-org"
    assert job["environment"] == "adp-tools-deploy-dev"
    steps = job["steps"]
    assert any(step.get("uses") == "./.github/actions/trusted-deployment" for step in steps)
    source = "\n".join(step.get("run", "") for step in steps)
    assert 'imageTag=$revision' in source and '"$digest" == "$expected"' in source
    assert 'secrets.TLS_EVAL_REFRESH_TOKEN' in str(steps)
    assert "bg-cognito-auth.sh import" in source and "tests.e2e.tools.runner" in source
    upload = next(step for step in steps if step.get("uses") == "./.github/actions/upload-ci-evidence-s3")
    assert upload["if"] == "always()"
    assert upload["with"] == {
        "name": "tools-live-evaluation-${{ github.run_id }}-${{ github.run_attempt }}",
        "path": "${{ runner.temp }}/tools-eval-evidence/",
        "if-no-files-found": "error",
        "retention-days": "14",
    }
    preserve = next(step for step in steps if "CI_EVIDENCE_RUNNER_ROLE_ARN=" in step.get("run", ""))
    assume = next(step for step in steps if step.get("uses") == "./.github/actions/trusted-deployment")
    assert steps.index(preserve) < steps.index(assume) < steps.index(upload)
    assert 'test -n "$AWS_ROLE_ARN"' in preserve["run"]
    assert 'test -f "$AWS_WEB_IDENTITY_TOKEN_FILE"' in preserve["run"]
    assert 'CI_EVIDENCE_RUNNER_TOKEN_FILE=%s' in preserve["run"]


def test_lint_accepts_registered_tags():
    runner.validate_scenarios(runner.SCENARIOS)
    assert runner.main(["--lint"]) == 0


def test_lint_rejects_missing_story_even_when_filter_excludes_it(tmp_path, monkeypatch, capsys):
    missing = runner.Scenario("SCN-TLS-0099", (), "list_tools")
    cases = runner.SCENARIOS + (missing,)
    with pytest.raises(ValueError, match="story tag is required"):
        runner.validate_scenarios(cases)
    success, report = evaluate(tmp_path, monkeypatch, cases=cases, pattern="SCN-TLS-0017")
    assert not success and report["error"] == "ValueError"
    assert not report["scenarios"]
    monkeypatch.setattr(runner, "SCENARIOS", cases)
    assert runner.main(["--lint"]) == 2
    assert "story tag is required" in capsys.readouterr().err


def test_lint_rejects_duplicate_ids_and_invalid_story_values():
    for cases in ((runner.SCENARIOS[0], runner.SCENARIOS[0]),
                  (runner.Scenario("SCN-TLS-0088", ("random",), "list_tools"),),
                  (runner.Scenario("SCN-TLS-888", ("TLS-S05",), "list_tools"),)):
        with pytest.raises(ValueError):
            runner.validate_scenarios(cases)


def test_pr_ci_runs_tag_lint_before_unit_fixtures():
    from pathlib import Path

    import yaml

    workflow = yaml.load((Path(__file__).resolve().parents[3] / ".github/workflows/tools-ci.yml").read_text(),
                         Loader=yaml.BaseLoader)
    paths = workflow["on"]["pull_request"]["paths"]
    assert "tests/e2e/tools/**" in paths
    assert ".github/workflows/tools-live-evaluation.yml" in paths
    source = "\n".join(step.get("run", "") for step in workflow["jobs"]["verify"]["steps"])
    assert "python -m tests.e2e.tools.runner --lint" in source
    assert "python -m pytest -q tests/e2e/tools" in source


def test_default_filter_includes_lifecycle_faults_without_false_green(tmp_path, monkeypatch):
    success, report = evaluate(tmp_path, monkeypatch, pattern="SCN-TLS-00*")
    assert not success and report["live_attestation"] is False
    assert {row["scenario_id"] for row in report["scenarios"]} >= {
        f"SCN-TLS-{number:04}" for number in range(50, 60)
    }
    for row in report["scenarios"]:
        if row["scenario_id"] != "SCN-TLS-0017":
            assert row["status"] == "not-run"
            if row["scenario_id"] in {f"SCN-TLS-{number:04}" for number in range(50, 60)}:
                assert row["cleanup"]["status"] == "not-run"
                assert row["fixture"]["scope"] == "run-owned-isolated"


def test_runner_invokes_isolated_fault_driver_without_accepting_simulated_outcome(tmp_path, monkeypatch):
    from tests.e2e.tools.test_scenarios import IsolatedDriver

    monkeypatch.setattr(runner, "verify_gateway", lambda url: None)
    case = next(case for case in runner.SCENARIOS if case.identifier == "SCN-TLS-0051")
    driver = IsolatedDriver()
    success = runner.evaluate(case.identifier, tmp_path, "https://example.invalid", SHA,
                              GATEWAY_IMAGE, IMAGE, command=["adp", "mcp"], scenarios=(case,),
                              client_factory=FixtureClient, fault_driver_factory=lambda *_: driver)
    report = json.loads((tmp_path / "evidence.json").read_text())
    assert not success and not report["live_attestation"]
    row = report["scenarios"][0]
    assert row["status"] == "blocked" and row["execution_id"] and row["request_ids"]
    assert row["operation_ids"] and row["provider_request_observations"]
    assert row["artifact_sha256"] and row["cleanup"]["status"] == "confirmed"
    assert driver.calls[-1][0] == "stop"


def test_full_and_l5_include_prior_gates_and_every_lifecycle_id():
    expected = set(runner.BASE_STORIES)
    expected |= {f"{number:04}" for number in range(50, 60)}
    for selection in ("full", "l5", "SCN-TLS-00*"):
        cases = runner.select_scenarios(selection)
        assert {case.identifier.removeprefix("SCN-TLS-") for case in cases} == expected
        assert {case.identifier for case in cases} >= {f"SCN-TLS-{number:04}" for number in range(50, 60)}


def test_real_clients_and_workloads_have_separate_nonpassing_cells(tmp_path, monkeypatch):
    success, report = evaluate(tmp_path, monkeypatch, pattern="l5")
    assert not success
    core = [row for row in report["scenarios"] if row["scenario_id"] == "SCN-TLS-0050"]
    assert {(row["client"], row["tool"]) for row in core} == {
        (client, tool) for client in ("cli", "claude-code", "codex")
        for tool in ("search", "interpreter", "browser")
    }
    for identifier in ("SCN-TLS-0058", "SCN-TLS-0059"):
        workload = [row for row in report["scenarios"] if row["scenario_id"] == identifier]
        assert {(row["client"], row["tool"]) for row in workload} == {
            (client, tool) for client in ("crew-pod", "engine-worker") for tool in ("interpreter", "browser")
        }
    assert all(row["status"] != "pass" for row in core)
    assert all(row["client_version"] is None for row in core if row["client"] != "cli")
    suite = ElementTree.parse(tmp_path / "junit.xml").getroot()
    names = [entry.attrib["name"] for entry in suite.findall("testcase")]
    assert len(names) == len(set(names)) == len(report["scenarios"])
    assert suite.attrib["failures"] == str(len(report["scenarios"]))


def test_each_cli_tool_cell_gets_a_separate_bounded_0050_execution(tmp_path, monkeypatch):
    from tests.e2e.tools.test_scenarios import IsolatedDriver

    monkeypatch.setattr(runner, "verify_gateway", lambda url: None)
    drivers = {}

    def driver_for_cell(case, client_name, tool):
        assert case.identifier == "SCN-TLS-0050" and client_name == "cli"
        drivers[tool] = IsolatedDriver()
        return drivers[tool]

    success = runner.evaluate("SCN-TLS-0050", tmp_path, "https://example.invalid", SHA,
                              GATEWAY_IMAGE, IMAGE, command=["adp", "mcp"],
                              client_factory=FixtureClient, fault_driver_factory=driver_for_cell)
    assert not success
    rows = json.loads((tmp_path / "evidence.json").read_text())["scenarios"]
    assert len(drivers) == 3
    for row in rows:
        if row["client"] == "cli":
            assert row["fixture"]["fault_actions"] == [row["tool"], "confirm_stop"]
            assert row["fixture"]["max_provider_calls"] == 1
            assert row["status"] == "blocked"
        else:
            assert row["status"] == "not-run"
    assert len({row["request_ids"][0] for row in rows if row["client"] == "cli"}) == 3
