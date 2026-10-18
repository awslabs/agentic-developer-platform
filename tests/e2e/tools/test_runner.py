import json
import os
import sys
from pathlib import Path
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
    assert "python -m pip install -e modules/gateway -e modules/tools/facade moto==5.0.27 'aiosqlite>=0.20.0'" in source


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
        identifiers = {case.identifier for case in cases}
        assert {identifier.removeprefix("SCN-TLS-") for identifier in identifiers if identifier.startswith("SCN-TLS-")} == expected
        assert identifiers >= {f"SCN-TLS-{number:04}" for number in range(50, 60)}
        assert all(identifier.startswith("SCN-TLS-") for identifier in identifiers)


def test_repair_registry_keeps_both_story_families_and_local_acceptance_mapping(tmp_path, monkeypatch):
    expected_actions = {
        8064: ("contract_ac01", "contract_ac02", "contract_ac03", "contract_ac04"),
        8065: ("access_ac01", "access_ac02", "access_ac03", "access_live"),
        8066: ("cleanup_ac01", "cleanup_ac02", "cleanup_ac03", "cleanup_ac04"),
        8068: ("release_ac01", "release_ac02", "release_ac03", "release_ac04"),
    }
    expected = {f"SCN-{issue}-{number:02}": (issue, number, action)
                for issue, actions in expected_actions.items()
                for number, action in enumerate(actions, 1)}
    cases = runner.select_scenarios("repair")
    assert {case.identifier: case.action for case in cases} == {
        identifier: mapping[2] for identifier, mapping in expected.items()
    }
    for issue in expected_actions:
        assert {case.identifier for case in runner.select_scenarios(f"SCN-{issue}-*")} == {
            identifier for identifier, mapping in expected.items() if mapping[0] == issue
        }

    success, report = evaluate(tmp_path, monkeypatch, pattern="repair")
    assert not success and report["live_attestation"] is False
    assert set(report["selected_scenario_ids"]) == set(expected)
    rows = report["scenarios"]
    assert len(rows) == 22
    assert {row["scenario_id"] for row in rows} == set(expected)
    for row in rows:
        issue, number, _ = expected[row["scenario_id"]]
        assert row["issue_number"] == issue
        assert row["local_scenario_id"] == f"SCN-{number:02}"
        assert row["tags"] == [f"@scenario {row['scenario_id']}", f"@story {issue}",
                                f"@acceptance AC-{number:02}"]
        assert row["status"] == ("blocked" if issue == 8068 else "not-run") and row["reason"]
        if issue == 8068:
            assert row["evidence_scope"] == "repository-integration"
    assert {row["client"] for row in rows if row["scenario_id"] == "SCN-8064-04"} == set(runner.CLIENTS)
    suite = ElementTree.parse(tmp_path / "junit.xml").getroot()
    names = [entry.attrib["name"] for entry in suite.findall("testcase")]
    assert len(set(names)) == len(rows)
    assert suite.attrib["failures"] == str(len(rows))


@pytest.mark.parametrize("local_id", ("SCN-01", "SCN-02", "SCN-03", "SCN-04"))
def test_ambiguous_local_selector_is_rejected_with_qualified_guidance(tmp_path, monkeypatch, local_id):
    with pytest.raises(ValueError, match="story-qualified selector"):
        runner.select_scenarios(local_id)
    success, report = evaluate(tmp_path, monkeypatch, pattern=local_id)
    assert not success and not report["scenarios"]
    assert "ambiguous local scenario ID" in report["selection_error"]


def test_live_repair_selection_retains_every_id_and_requires_separate_bounded_access_run(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "verify_gateway", lambda *_: pytest.fail("must refuse before network use"))
    success = runner.evaluate("repair", tmp_path, "https://example.invalid", SHA, GATEWAY_IMAGE, IMAGE,
                              command=["adp", "mcp"], live=True,
                              client_factory=lambda *_: pytest.fail("must refuse before client start"))
    report = json.loads((tmp_path / "evidence.json").read_text())
    assert not success and not report["scenarios"]
    assert set(report["selected_scenario_ids"]) == {
        f"SCN-{issue}-{number:02}" for issue in (8064, 8065) for number in range(1, 5)
    } | {"SCN-8066-01", "SCN-8066-02", "SCN-8066-03", "SCN-8066-04", "SCN-8068-01", "SCN-8068-02", "SCN-8068-03", "SCN-8068-04"}
    assert "SCN-8065-04 must run alone" in report["selection_error"]
    assert "qualification must enumerate every repair case" in report["selection_error"]


@pytest.mark.parametrize("number", (1, 2, 3))
def test_local_access_integration_cannot_pass_as_live_acceptance(tmp_path, monkeypatch, number):
    monkeypatch.setattr(runner, "verify_gateway", lambda *_: None)
    success = runner.evaluate(f"SCN-8065-{number:02}", tmp_path, "https://example.invalid", SHA,
                              GATEWAY_IMAGE, IMAGE, command=["adp", "mcp"], live=True,
                              client_factory=FixtureClient,
                              integration_driver_factory=lambda *_: pytest.fail("local driver must not run as live"))
    report = json.loads((tmp_path / "evidence.json").read_text())
    row, = report["scenarios"]
    assert not success and row["status"] == "blocked"
    assert row["evidence_scope"] == "repository-integration"
    assert "cannot establish deployed acceptance" in row["reason"]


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


class ContractClient:
    version = "test-client"

    def __init__(self, command):
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def request(self, method, params=None):
        if method == "tools/list":
            fields = {"websearch___search": ["query"], "code_interpreter___start": [],
                      "code_interpreter___execute": ["session_id", "code", "language", "execution_ref"],
                      "code_interpreter___close": ["session_id", "execution_ref"]}
            return {"tools": [{"name": name, "inputSchema": {"x-adp-schema-version": "1.0",
                "properties": dict.fromkeys(required, {"type": "string"}), "required": required}}
                for name, required in fields.items()]}
        assert method == "tools/call" and set(params) == {"name", "arguments"}
        self.calls.append(params)
        index = len(self.calls)
        if index > 2:
            assert params["arguments"].get("execution_ref") == "00000000-0000-4000-8000-000000000002"
        receipt = {"status": "confirmed", "operation_ref": f"00000000-0000-4000-8000-{index:012d}",
                   "execution_id": "00000000-0000-4000-8000-000000000011", "receipt_id": f"receipt-{index}"}
        if index == 2:
            receipt["result"] = {"result": {"result": {"session_id": "session-owned"}}}
        return {"content": [{"type": "text", "text": json.dumps(receipt)}], "isError": False}


@pytest.mark.parametrize("live", (False, True))
def test_contract_ac01_valid_calls_are_schema_supported_but_not_live_evidence(tmp_path, monkeypatch, live):
    monkeypatch.setattr(runner, "verify_gateway", lambda url: None)
    created = []

    def client_factory(command):
        client = ContractClient(command)
        created.append(client)
        return client

    fixture = {"query": "isolated search", "code": "print(1)", "language": "python"}
    success = runner.evaluate("SCN-8064-01", tmp_path, "https://example.invalid", SHA, GATEWAY_IMAGE, IMAGE,
                              command=["adp", "mcp"], client_factory=client_factory, contract_fixture=fixture, live=live)
    assert not success
    row = json.loads((tmp_path / "evidence.json").read_text())["scenarios"][0]
    assert row["tags"] == ["@scenario SCN-8064-01", "@story 8064", "@acceptance AC-01"]
    assert row["status"] == "blocked" and row["observations"]["cleanup"]["status"] == "not-verified"
    assert row["observations"]["close_receipt_status"] == "confirmed"
    assert len(row["observations"]["request_ids"]) == len(created[0].calls) == 4
    assert [call["name"] for call in created[0].calls] == ["websearch___search", "code_interpreter___start",
                                                             "code_interpreter___execute", "code_interpreter___close"]
    assert created[0].calls[2]["arguments"] == {"execution_ref": "00000000-0000-4000-8000-000000000002",
                                                  "session_id": "session-owned", "code": "print(1)", "language": "python"}


def test_contract_ac01_requires_fixture_and_does_not_claim_execution(tmp_path, monkeypatch):
    success, report = evaluate(tmp_path, monkeypatch, pattern="SCN-8064-01")
    assert not success
    assert report["scenarios"][0]["status"] == "not-run"
    assert report["scenarios"][0]["reason"] == "isolated search and interpreter fixture unavailable"


class RejectingClient:
    version = "test-client"

    def __init__(self, command):
        self.calls = []
        self.provider_calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def request_raw(self, method, params):
        assert method == "tools/call"
        self.calls.append(params)
        messages = ["Tool name and object arguments required", "Server-owned authority arguments are not accepted",
                    "Unknown operation reference", "Arguments do not match the advertised client schema"]
        return {"jsonrpc": "2.0", "id": len(self.calls), "error": {"code": -32603,
                "message": messages[len(self.calls) - 1]}}


@pytest.mark.parametrize("live", (False, True))
def test_contract_ac02_rejects_injected_and_malformed_calls_without_claiming_dispatch(tmp_path, monkeypatch, live):
    monkeypatch.setattr(runner, "verify_gateway", lambda url: None)
    created = []

    def client_factory(command):
        client = RejectingClient(command)
        created.append(client)
        return client

    fixture = {"foreign_ref": "00000000-0000-4000-8000-000000000098", "foreign_session": "other-owner"}
    success = runner.evaluate("SCN-8064-02", tmp_path, "https://example.invalid", SHA, GATEWAY_IMAGE, IMAGE,
                              command=["adp", "mcp"], client_factory=client_factory, contract_fixture=fixture, live=live)
    assert not success
    row = json.loads((tmp_path / "evidence.json").read_text())["scenarios"][0]
    assert row["tags"] == ["@scenario SCN-8064-02", "@story 8064", "@acceptance AC-02"]
    assert row["status"] == "blocked" and row["observations"] == {"rejected_calls": 4,
                                                               "provider_dispatch": "not-verified"}
    assert len(created[0].calls) == 4 and created[0].provider_calls == 0
    assert set(created[0].calls[0]) == {"name", "arguments", "request_id"}
    assert created[0].calls[2]["arguments"]["execution_ref"] == fixture["foreign_ref"]


def test_contract_ac02_does_not_accept_unknown_as_rejection(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "verify_gateway", lambda url: None)

    class UncertainClient(RejectingClient):
        def request_raw(self, method, params):
            packet = super().request_raw(method, params)
            packet["result"] = {"status": "unknown"}
            return packet

    fixture = {"foreign_ref": "00000000-0000-4000-8000-000000000098", "foreign_session": "other-owner"}
    success = runner.evaluate("SCN-8064-02", tmp_path, "https://example.invalid", SHA, GATEWAY_IMAGE, IMAGE,
                              command=["adp", "mcp"], client_factory=UncertainClient, contract_fixture=fixture)
    assert not success
    row = json.loads((tmp_path / "evidence.json").read_text())["scenarios"][0]
    assert row["status"] == "fail" and row["reason"] == "ValueError"


def test_contract_ac02_real_stdio_rejects_before_gateway_request(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "verify_gateway", lambda url: None)
    bridge = Path(__file__).resolve().parents[3] / "modules/gateway/cli/adp-mcp.py"

    def client_factory(command):
        return runner.MCPClient([sys.executable, str(bridge)],
                                environ={**os.environ, "BG_CONFIG_DIR": str(tmp_path)})

    fixture = {"foreign_ref": "00000000-0000-4000-8000-000000000098", "foreign_session": "other-owner"}
    success = runner.evaluate("SCN-8064-02", tmp_path, "https://example.invalid", SHA, GATEWAY_IMAGE, IMAGE,
                              command=["adp", "mcp"], client_factory=client_factory, contract_fixture=fixture)
    assert not success
    row = json.loads((tmp_path / "evidence.json").read_text())["scenarios"][0]
    assert row["status"] == "blocked" and row["observations"]["rejected_calls"] == 4
    assert row["observations"]["provider_dispatch"] == "not-verified"


class LostReplyDriver:
    def __init__(self):
        self.armed = False
        self.count = 0
        self.repeated = False

    def arm_drop(self):
        self.armed = True

    def provider_calls(self):
        return self.count


class RecoveryClient:
    version = "test-client"
    reference = "00000000-0000-4000-8000-000000000071"

    def __init__(self, command, driver):
        self.driver = driver
        self.calls = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def request(self, method, params):
        assert method == "tools/call" and set(params) == {"name", "arguments"}
        self.calls.append(params)
        if params["name"] == "websearch___search":
            assert self.driver.armed and params["arguments"] == {"query": "original"}
            self.driver.count += 1
            raise TimeoutError("reply dropped after dispatch")
        if params["name"] == "adp___operations_list":
            receipt = {"operations": [{"operation_ref": self.reference, "tool": "websearch___search",
                                       "status": "unknown"}]}
        elif params["name"] == "adp___operation_retry":
            assert params["arguments"]["operation_ref"] == self.reference
            query = params["arguments"]["arguments"]["query"]
            assert query in {"original", "changed"}
            if self.driver.repeated and query == "original":
                self.driver.count += 1
            receipt = {"status": "confirmed" if query == "original" else "rejected",
                       "operation_ref": self.reference}
        else:
            raise AssertionError("unexpected MCP call")
        return {"content": [{"type": "text", "text": json.dumps(receipt)}]}


@pytest.mark.parametrize("repeat", [False, True])
@pytest.mark.parametrize("live", (False, True))
def test_contract_ac03_reconnect_preserves_payload_and_detects_repeat(tmp_path, monkeypatch, repeat, live):
    monkeypatch.setattr(runner, "verify_gateway", lambda url: None)
    driver = LostReplyDriver()
    driver.repeated = repeat
    clients = []

    def client_factory(command):
        client = RecoveryClient(command, driver)
        clients.append(client)
        return client

    def driver_factory(case, client_name, tool):
        assert (case.identifier, client_name, tool) == ("SCN-8064-03", "cli", "contract")
        return driver

    fixture = {"query": "original", "changed_query": "changed"}
    success = runner.evaluate("SCN-8064-03", tmp_path, "https://example.invalid", SHA, GATEWAY_IMAGE, IMAGE,
                              command=["adp", "mcp"], client_factory=client_factory,
                              fault_driver_factory=driver_factory, contract_fixture=fixture, live=live)
    assert not success
    row = json.loads((tmp_path / "evidence.json").read_text())["scenarios"][0]
    assert row["tags"] == ["@scenario SCN-8064-03", "@story 8064", "@acceptance AC-03"]
    assert len(clients) == 2 and len(clients[0].calls) == 1 and len(clients[1].calls) == 3
    assert clients[1].calls[1]["arguments"]["arguments"] == {"query": "changed"}
    assert clients[1].calls[2]["arguments"]["arguments"] == {"query": "original"}
    if repeat:
        assert row["status"] == "fail" and row["reason"] == "ValueError" and driver.count == 2
    else:
        assert row["status"] == "blocked" and driver.count == 1
        assert row["observations"]["request_id"] == RecoveryClient.reference
        assert row["observations"]["changed_payload"] == "rejected"
        assert row["observations"]["provider_dispatch"] == "not-independently-verified"


def test_contract_ac03_missing_fault_driver_cannot_dispatch(tmp_path, monkeypatch):
    success, report = evaluate(tmp_path, monkeypatch, pattern="SCN-8064-03")
    assert not success and report["scenarios"][0]["status"] == "not-run"
    assert report["scenarios"][0]["reason"] == "isolated lost-reply fixture or fault driver unavailable"
    monkeypatch.setattr(runner, "verify_gateway", lambda url: None)
    success = runner.evaluate("SCN-8064-03", tmp_path, "https://example.invalid", SHA, GATEWAY_IMAGE, IMAGE,
                              command=["adp", "mcp"], client_factory=FixtureClient,
                              fault_driver_factory=lambda *args: None,
                              contract_fixture={"query": "original", "changed_query": "changed"})
    assert not success
    row = json.loads((tmp_path / "evidence.json").read_text())["scenarios"][0]
    assert row["status"] == "not-run" and row["reason"] == "isolated lost-reply fault driver unavailable"


def priced_client_fixtures():
    return {name: {"query": "isolated search", "code": "print(1)", "language": "python",
                   "client_version": "test-client", "max_seconds": 300, "session_ttl_seconds": 300,
                   "cleanup_seconds": 600, "max_cost_usd": 5, "unit_cost_usd": 0.1,
                   "pricing_source": "private-authorized-price", "authority_confirmed": True}
            for name in ("cli", "claude-code", "codex")}


@pytest.mark.parametrize("field,value", [("authority_confirmed", False), ("pricing_source", ""),
                                          ("unit_cost_usd", None), ("session_ttl_seconds", 301),
                                          ("cleanup_seconds", 601), ("max_cost_usd", 21)])
def test_contract_ac04_missing_authority_pricing_or_bounds_blocks_fixture(field, value):
    fixture = priced_client_fixtures()["cli"]
    fixture[field] = value
    with pytest.raises(runner.FixtureUnavailable):
        runner.validate_contract_ac04_fixture(fixture)


def test_contract_ac04_requires_pinned_adapters_without_claiming_live_success(tmp_path, monkeypatch):
    success, report = evaluate(tmp_path, monkeypatch, pattern="SCN-8064-04")
    assert not success
    assert [(row["client"], row["status"], row["client_version"]) for row in report["scenarios"]] == [
        (name, "not-run", None) for name in ("cli", "claude-code", "codex")]
    assert all(row["reason"] == "priced authorized per-client fixture unavailable" for row in report["scenarios"])


def test_contract_ac04_isolated_cells_remain_blocked_without_provider_readback(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "verify_gateway", lambda url: None)
    created = []

    def pinned_factory(client_name, fixture):
        client = ContractClient([client_name])
        created.append((client_name, client))
        return client

    success = runner.evaluate("SCN-8064-04", tmp_path, "https://example.invalid", SHA, GATEWAY_IMAGE, IMAGE,
                              command=["adp", "mcp"], client_factory=FixtureClient,
                              contract_fixture=priced_client_fixtures(), pinned_client_factory=pinned_factory)
    assert not success
    rows = json.loads((tmp_path / "evidence.json").read_text())["scenarios"]
    assert [(row["client"], row["cell_id"], row["client_version"]) for row in rows] == [
        (name, name + ":contract", "test-client") for name in ("cli", "claude-code", "codex")]
    assert all(row["status"] == "blocked" and row["tags"] == ["@scenario SCN-8064-04", "@story 8064", "@acceptance AC-04"]
               for row in rows)
    assert all(row["observations"]["cleanup"]["status"] == "not-verified" and
               row["observations"]["receipt_ids"] == [f"receipt-{index}" for index in range(1, 5)]
               for row in rows)
    assert [len(client.calls) for _, client in created] == [4, 4, 4]
    assert all(row["fixture_bounds"] == {"max_seconds": 300, "session_ttl_seconds": 300,
                                         "cleanup_seconds": 600, "max_cost_usd": 5} for row in rows)


def test_contract_ac04_live_mode_cannot_replace_independent_provider_observer(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "verify_gateway", lambda *_: None)
    success = runner.evaluate("SCN-8064-04", tmp_path, "https://example.invalid", SHA, GATEWAY_IMAGE, IMAGE,
                              command=["adp", "mcp"], client_factory=FixtureClient, live=True,
                              contract_fixture=priced_client_fixtures(),
                              pinned_client_factory=lambda *_: pytest.fail("observer required before paid calls"))
    rows = json.loads((tmp_path / "evidence.json").read_text())["scenarios"]
    assert not success and len(rows) == 3
    assert all(row["status"] == "not-run" and
               row["reason"] == "pinned client adapter or independent provider observer unavailable"
               for row in rows)


def test_contract_ac04_missing_authority_and_run_wide_cost_prevent_calls(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "verify_gateway", lambda url: None)
    created = []

    def pinned_factory(client_name, fixture):
        created.append(client_name)
        return ContractClient([client_name])

    fixtures = priced_client_fixtures()
    fixtures["cli"]["authority_confirmed"] = False
    fixtures["claude-code"]["max_cost_usd"] = 20
    fixtures["codex"]["max_cost_usd"] = 5
    success = runner.evaluate("SCN-8064-04", tmp_path, "https://example.invalid", SHA, GATEWAY_IMAGE, IMAGE,
                              command=["adp", "mcp"], client_factory=FixtureClient,
                              contract_fixture=fixtures, pinned_client_factory=pinned_factory)
    assert not success and created == ["claude-code"]
    rows = json.loads((tmp_path / "evidence.json").read_text())["scenarios"]
    assert [row["status"] for row in rows] == ["not-run", "blocked", "not-run"]
    assert rows[0]["reason"] == "priced authorized per-client fixture unavailable"
    assert rows[2]["reason"] == "run-wide $20 cost bound exceeded"


def test_contract_ac04_synthetic_oracle_requires_bounded_cost_and_independent_cleanup():
    fixture = priced_client_fixtures()["cli"]
    fixture["client_version"] = "uninstalled-version"
    client = ContractClient(["test"])
    with pytest.raises(ValueError, match="pinned client version"):
        runner.contract_ac04(client, fixture, None, live=False)
    assert client.calls == []
    fixture["client_version"] = "test-client"

    class Observer:
        def __init__(self, cost=1, cleanup="confirmed", ttl=300, cleanup_elapsed=30):
            self.cost = cost
            self.cleanup = cleanup
            self.ttl = ttl
            self.cleanup_elapsed = cleanup_elapsed
            self.timeout = None

        def observe(self, *, execution_id, request_ids, timeout):
            self.timeout = timeout
            return {"source": "provider-control-plane", "execution_id": execution_id,
                    "request_ids": list(request_ids), "receipt_ids": [f"receipt-{index}" for index in range(1, 5)],
                    "provider_request_count": 4, "cost_usd": self.cost,
                    "session_count": 1, "session_ttl_seconds": self.ttl,
                    "cleanup_elapsed_seconds": self.cleanup_elapsed,
                    "cleanup_status": self.cleanup, "termination": "stopped",
                    "termination_observed_at": "synthetic-observation"}

    observer = Observer()
    status, _, evidence = runner.contract_ac04(ContractClient(["test"]), fixture, observer, live=True)
    assert status == "pass" and evidence["cleanup"]["status"] == "confirmed"
    assert observer.timeout == 600
    assert runner.contract_ac04(ContractClient(["test"]), fixture, Observer(cost=6), live=True)[0] == "fail"
    assert runner.contract_ac04(ContractClient(["test"]), fixture, Observer(cleanup="pending"), live=True)[0] == "blocked"
    assert runner.contract_ac04(ContractClient(["test"]), fixture, Observer(ttl=301), live=True)[0] == "fail"
    assert runner.contract_ac04(ContractClient(["test"]), fixture, Observer(cleanup_elapsed=601), live=True)[0] == "fail"
