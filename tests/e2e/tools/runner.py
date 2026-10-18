"""Protected tools evaluation via the installed stdio MCP client."""

import argparse
import fnmatch
import hashlib
import importlib
import json
import math
import os
import re
import select
import subprocess
import sys
import time
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.request import urlopen
from uuid import UUID
from xml.etree import ElementTree

from modules.tools.scripts.reconcile_release import reconcile
from modules.tools.scripts.release_journal import decision as journal_decision, load as load_journal, prerequisites
from modules.tools.scripts.release_scope import operator_sequence
from modules.tools.scripts.release_window import verify_window
from tests.e2e.tools.access_integration import access_ac01, access_ac02, access_ac03
from tests.e2e.tools.access_scenarios import ACCESS_LIVE_FIXTURE, access_verdict, run_access_fixture
from tests.e2e.tools.cleanup_integration import cleanup_ac01, cleanup_ac02, cleanup_ac03, cleanup_ac04
from tests.e2e.tools.release_observer import from_environment as release_observer_from_environment, private_json
from tests.e2e.tools.scenarios import (
    BASE_STORIES,
    CLIENTS,
    LIFECYCLE_FIXTURES,
    FixtureUnavailable,
    fixture_for_cell,
    fixture_summary,
    lifecycle_verdict,
    matrix_cells,
    run_fixture,
)

REVISION = re.compile(r"[0-9a-f]{40}\Z")
IMAGE = re.compile(r"[a-z0-9./-]+@sha256:[0-9a-f]{64}\Z")
REPAIR_SCENARIO = re.compile(r"SCN-([1-9][0-9]*)-(0[1-4])\Z")


@dataclass(frozen=True)
class Scenario:
    identifier: str
    stories: tuple[str, ...]
    action: str


SCENARIOS = tuple(
    Scenario("SCN-TLS-" + number, stories, "list_tools" if number == "0017" else "unavailable")
    for number, stories in BASE_STORIES.items()
) + tuple(Scenario(fixture.identifier, fixture.stories, "lifecycle") for fixture in LIFECYCLE_FIXTURES) + (
    Scenario("SCN-8064-01", ("AC-01",), "contract_ac01"),
    Scenario("SCN-8064-02", ("AC-02",), "contract_ac02"),
    Scenario("SCN-8064-03", ("AC-03",), "contract_ac03"),
    Scenario("SCN-8064-04", ("AC-04",), "contract_ac04"),
    Scenario("SCN-8065-01", ("AC-01",), "access_ac01"),
    Scenario("SCN-8065-02", ("AC-02",), "access_ac02"),
    Scenario("SCN-8065-03", ("AC-03",), "access_ac03"),
    Scenario("SCN-8065-04", ("AC-04",), "access_live"),
    Scenario("SCN-8066-01", ("AC-01",), "cleanup_ac01"),
    Scenario("SCN-8066-02", ("AC-02",), "cleanup_ac02"),
    Scenario("SCN-8066-03", ("AC-03",), "cleanup_ac03"),
    Scenario("SCN-8066-04", ("AC-04",), "cleanup_ac04"),
    Scenario("SCN-8068-01", ("AC-01",), "release_ac01"),
    Scenario("SCN-8068-02", ("AC-02",), "release_ac02"),
    Scenario("SCN-8068-03", ("AC-03",), "release_ac03"),
    Scenario("SCN-8068-04", ("AC-04",), "release_ac04"),
)
FIXTURES = {fixture.identifier: fixture for fixture in LIFECYCLE_FIXTURES}


def validate_scenarios(scenarios):
    identifiers = set()
    for case in scenarios:
        if (not (re.fullmatch(r"SCN-TLS-[0-9]{4}", case.identifier) or REPAIR_SCENARIO.fullmatch(case.identifier))
                or case.identifier in identifiers):
            raise ValueError("scenario IDs must be unique SCN-TLS-nnnn or SCN-<issue>-0n values")
        if not case.stories or len(set(case.stories)) != len(case.stories) or any(
            not re.fullmatch(r"(?:TLS-(?:S|C|D)[0-9]{2}|AC-0[1-4])", story) for story in case.stories
        ):
            raise ValueError(f"{case.identifier}: at least one valid, unique story tag is required")
        identifiers.add(case.identifier)
    if not identifiers:
        raise ValueError("scenario registry is empty")


def private_access_bindings():
    module_name = os.environ.get("ADP_TOOLS_ACCESS_FIXTURE_MODULE", "")
    if not re.fullmatch(r"tests\.e2e\.tools\.private_access_[a-z0-9_]+", module_name):
        return None, None
    try:
        module = importlib.import_module(module_name)
        return module.driver_factory, module.observer
    except (ImportError, AttributeError):
        return None, None



def private_release_bindings():
    try:
        manifest = private_json(os.environ["ADP_TOOLS_RELEASE_MANIFEST_FILE"])
        observer = release_observer_from_environment()
        return manifest, observer.readback
    except (OSError, KeyError, TypeError, ValueError):
        return None, None


def select_scenarios(pattern, scenarios=SCENARIOS):
    if re.fullmatch(r"SCN-0[1-4]", pattern):
        raise ValueError("ambiguous local scenario ID; use a story-qualified selector such as SCN-8064-01 or SCN-8065-01")
    selected = [case for case in scenarios if (pattern in {"full", "l5"} and
                case.identifier.startswith("SCN-TLS-")) or
                (pattern == "repair" and REPAIR_SCENARIO.fullmatch(case.identifier)) or
                fnmatch.fnmatchcase(case.identifier, pattern)]
    if not selected:
        raise ValueError("scenario filter selected no registered scenarios")
    return selected


class MCPClient:
    def __init__(self, command, *, environ=None):
        self.command = command
        self.environ = environ
        self.process = None
        self.sequence = 0
        self.version = None
        self.pending = bytearray()

    def __enter__(self):
        self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, env=self.environ)
        try:
            initialized = self.request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                                      "clientInfo": {"name": "adp-tools-evaluation", "version": "1"}})
            self.version = initialized["serverInfo"]["version"]
            return self
        except Exception:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        if self.process is not None:
            if self.process.poll() is None:
                self.process.terminate()
            try:
                self.process.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.communicate(timeout=3)

    def request_raw(self, method, params=None):
        self.sequence += 1
        payload = {"jsonrpc": "2.0", "id": self.sequence, "method": method}
        if params is not None:
            payload["params"] = params
        self.process.stdin.write((json.dumps(payload) + "\n").encode())
        self.process.stdin.flush()
        deadline = time.monotonic() + 35
        while b"\n" not in self.pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                raise TimeoutError("MCP response timed out")
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk or len(self.pending) + len(chunk) > 1024 * 1024:
                raise ValueError("MCP response missing or oversized")
            self.pending.extend(chunk)
        line, _, rest = self.pending.partition(b"\n")
        self.pending = bytearray(rest)
        decoded = json.loads(line)
        if decoded.get("id") != self.sequence or decoded.get("jsonrpc") != "2.0":
            raise ValueError("MCP request returned an unexpected response")
        return decoded

    def request(self, method, params=None):
        decoded = self.request_raw(method, params)
        if decoded.get("id") != self.sequence or decoded.get("jsonrpc") != "2.0" or "error" in decoded:
            raise ValueError("MCP request failed or returned an unexpected response")
        return decoded["result"]


def contract_ac01(client, fixture):
    """Exercise advertised arguments without claiming synthetic results as live acceptance."""
    if set(fixture) != {"query", "code", "language"} or not all(
        isinstance(value, str) and value for value in fixture.values()
    ):
        raise ValueError("isolated search and interpreter fixture required")
    listing = client.request("tools/list")
    required = {"websearch___search": ["query"], "code_interpreter___start": [],
                "code_interpreter___execute": ["session_id", "code", "language", "execution_ref"],
                "code_interpreter___close": ["session_id", "execution_ref"]}
    schemas = {tool["name"]: tool["inputSchema"] for tool in listing["tools"]}
    for name, fields in required.items():
        schema = schemas[name]
        if (schema.get("x-adp-schema-version") != "1.0" or
                set(schema.get("required", [])) != set(fields) or
                not set(fields) <= set(schema.get("properties", {})) or
                {"request_id", "execution_id", "adp_assertion"} & set(schema.get("properties", {}))):
            raise ValueError("advertised tool schema requires unusable authority")

    def invoke(name, arguments):
        response = client.request("tools/call", {"name": name, "arguments": arguments})
        receipt = json.loads(response["content"][0]["text"])
        if response.get("isError") or receipt.get("status") != "confirmed":
            raise ValueError("tool did not return a confirmed receipt")
        return receipt

    search = invoke("websearch___search", {"query": fixture["query"]})
    start = invoke("code_interpreter___start", {})
    session = start.get("result")
    while isinstance(session, dict) and "session_id" not in session:
        session = session.get("result")
    if not isinstance(session, dict) or not isinstance(session.get("session_id"), str):
        raise ValueError("start did not return a session handle")
    reference = str(UUID(start["operation_ref"]))
    binding = {"execution_ref": reference, "session_id": session["session_id"]}
    try:
        execute = invoke("code_interpreter___execute", {**binding, "code": fixture["code"],
                                                          "language": fixture["language"]})
    finally:
        close = invoke("code_interpreter___close", binding)
    return {"request_ids": [str(UUID(receipt["operation_ref"])) for receipt in (search, start, execute, close)],
            "execution_id": str(UUID(start["execution_id"])), "close_receipt_status": close["status"],
            "receipt_ids": [receipt.get("receipt_id") for receipt in (search, start, execute, close)],
            "cleanup": {"status": "not-verified", "provider_termination": None}}


def contract_ac02(client, fixture):
    if (set(fixture) != {"foreign_ref", "foreign_session"} or
            not isinstance(fixture["foreign_ref"], str) or
            not isinstance(fixture["foreign_session"], str) or not fixture["foreign_session"] or
            str(UUID(fixture["foreign_ref"])) != fixture["foreign_ref"]):
        raise ValueError("isolated foreign-handle fixture required")
    cases = [
        ({"name": "websearch___search", "arguments": {"query": "isolated search"},
          "request_id": fixture["foreign_ref"]}, ("Tool name and object arguments required",)),
        ({"name": "websearch___search", "arguments": {"query": "isolated search",
          "adp_assertion": "untrusted"}}, ("Server-owned authority arguments are not accepted",)),
        ({"name": "code_interpreter___execute", "arguments": {"execution_ref": fixture["foreign_ref"],
          "session_id": fixture["foreign_session"], "code": "print(1)", "language": "python"}},
         ("Unknown operation reference", "Execution reference belongs to a different login")),
        ({"name": "websearch___search", "arguments": {"query": 42}},
         ("Arguments do not match the advertised client schema",)),
    ]
    for params, messages in cases:
        packet = client.request_raw("tools/call", params)
        error = packet.get("error", {})
        if (packet.get("jsonrpc") != "2.0" or error.get("code") != -32603 or
                not any(message in error.get("message", "") for message in messages) or "result" in packet):
            raise ValueError("invalid call was not rejected before dispatch")
    return {"rejected_calls": len(cases), "provider_dispatch": "not-verified"}


def contract_ac03(client, client_factory, command, fault_driver, fixture):
    if (set(fixture) != {"query", "changed_query"} or
            not all(isinstance(value, str) and value for value in fixture.values()) or
            fixture["query"] == fixture["changed_query"]):
        raise ValueError("isolated lost-reply fixture required")
    before = fault_driver.provider_calls()
    fault_driver.arm_drop()
    try:
        client.request("tools/call", {"name": "websearch___search", "arguments": {"query": fixture["query"]}})
    except TimeoutError:
        pass
    else:
        raise ValueError("reply-loss injection did not occur")

    with client_factory(command) as recovered:
        listed = recovered.request("tools/call", {"name": "adp___operations_list", "arguments": {}})
        operations = json.loads(listed["content"][0]["text"])["operations"]
        if len(operations) != 1 or operations[0]["tool"] != "websearch___search":
            raise ValueError("original operation was not retained in the isolated store")
        reference = str(UUID(operations[0]["operation_ref"]))
        if operations[0]["status"] != "unknown":
            raise ValueError("lost reply did not preserve uncertain operation")

        def retry(query):
            response = recovered.request("tools/call", {"name": "adp___operation_retry", "arguments": {
                "operation_ref": reference, "tool": "websearch___search", "arguments": {"query": query}}})
            return json.loads(response["content"][0]["text"])

        conflict = retry(fixture["changed_query"])
        if conflict.get("status") != "rejected" or conflict.get("operation_ref") != reference:
            raise ValueError("changed payload did not conflict with original operation")
        receipt = retry(fixture["query"])
        if receipt.get("status") != "confirmed" or receipt.get("operation_ref") != reference:
            raise ValueError("original operation could not be recovered")
    if fault_driver.provider_calls() - before != 1:
        raise ValueError("provider action was repeated after reconnect")
    return {"request_id": reference, "status": "confirmed", "changed_payload": "rejected",
            "observed_provider_calls": 1, "provider_dispatch": "not-independently-verified",
            "cleanup": {"status": "not-applicable", "reason": "read-only search"}}


def validate_contract_ac04_fixture(fixture):
    fields = {"query", "code", "language", "client_version", "max_seconds", "cleanup_seconds",
              "session_ttl_seconds", "max_cost_usd", "unit_cost_usd", "pricing_source", "authority_confirmed"}
    if not isinstance(fixture, dict) or set(fixture) != fields:
        raise FixtureUnavailable("private client, pricing and authority fixture required")
    if (fixture["authority_confirmed"] is not True or
            any(not isinstance(fixture[name], str) or not fixture[name] for name in
                ("query", "code", "language", "client_version", "pricing_source")) or
            type(fixture["max_seconds"]) is not int or not 0 < fixture["max_seconds"] <= 300 or
            type(fixture["session_ttl_seconds"]) is not int or not 0 < fixture["session_ttl_seconds"] <= 300 or
            type(fixture["cleanup_seconds"]) is not int or not 0 < fixture["cleanup_seconds"] <= 600 or
            any(type(fixture[name]) not in {int, float} or not math.isfinite(fixture[name]) or fixture[name] <= 0 for name in
                ("max_cost_usd", "unit_cost_usd")) or
            fixture["max_cost_usd"] > 20 or fixture["unit_cost_usd"] * 4 > fixture["max_cost_usd"]):
        raise FixtureUnavailable("confirmed authority and priced bounded fixture required")


def contract_ac04(client, fixture, observer, *, live=False, clock=time.monotonic):
    validate_contract_ac04_fixture(fixture)
    if getattr(client, "version", None) != fixture["client_version"]:
        raise ValueError("pinned client version does not match fixture")
    started = clock()
    result = contract_ac01(client, {key: fixture[key] for key in ("query", "code", "language")})
    if clock() - started > fixture["max_seconds"]:
        raise ValueError("stateful fixture exceeded its bounded duration")
    if not all(isinstance(receipt_id, str) and receipt_id for receipt_id in result["receipt_ids"]):
        raise ValueError("client did not retain authorization receipts")
    if not live or observer is None or not callable(getattr(observer, "observe", None)):
        return "blocked", "independent provider readback and cleanup unavailable", result
    try:
        observed = observer.observe(execution_id=result["execution_id"],
                                    request_ids=tuple(result["request_ids"]),
                                    timeout=fixture["cleanup_seconds"])
    except (FixtureUnavailable, ValueError, TimeoutError, OSError, KeyError):
        return "blocked", "independent provider readback unavailable", result
    if (not isinstance(observed, dict) or
            any(not isinstance(observed.get(name), list) or
                any(not isinstance(value, str) for value in observed[name])
                for name in ("request_ids", "receipt_ids"))):
        return "blocked", "independent provider readback unavailable", result
    if (observed.get("source") != "provider-control-plane" or
            observed.get("execution_id") != result["execution_id"] or
            set(observed.get("request_ids", [])) != set(result["request_ids"]) or
            set(observed.get("receipt_ids", [])) != set(result["receipt_ids"])):
        return "blocked", "provider readback does not match client receipts", result
    if observed.get("termination") == "failed" or observed.get("cleanup_status") == "failed":
        return "fail", "provider cleanup failed", result
    if (observed.get("termination") != "stopped" or observed.get("cleanup_status") != "confirmed" or
            not observed.get("termination_observed_at") or
            type(observed.get("provider_request_count")) is not int or
            type(observed.get("session_count")) is not int or
            type(observed.get("session_ttl_seconds")) is not int or
            type(observed.get("cleanup_elapsed_seconds")) not in {int, float} or
            type(observed.get("cost_usd")) not in {int, float}):
        return "blocked", "independent provider count, session, cost or cleanup missing", result
    if (observed["provider_request_count"] != 4 or observed["session_count"] != 1 or
            not 0 < observed["session_ttl_seconds"] <= fixture["session_ttl_seconds"] or
            not 0 <= observed["cleanup_elapsed_seconds"] <= fixture["cleanup_seconds"] or
            not 0 <= observed["cost_usd"] <= fixture["max_cost_usd"]):
        return "fail", "provider calls, session, cleanup or cost exceeded bounds", result
    result["cleanup"] = {"status": "confirmed", "provider_termination": "stopped"}
    return "pass", "independent provider requests and cleanup confirmed", result


def release_ac01(fixture):
    """Test release selection against an isolated independent oracle, never a live claim."""
    if not isinstance(fixture, dict):
        return "blocked", "isolated release fixture unavailable", {}
    source = fixture.get("source_revision")
    run_id = fixture.get("run_id")
    attempt = fixture.get("run_attempt")
    if not (isinstance(source, str) and REVISION.fullmatch(source)
            and type(run_id) is int and run_id > 0 and type(attempt) is int and attempt > 0
            and isinstance(fixture.get("paths"), list) and isinstance(fixture.get("expected_steps"), list)
            and fixture.get("provider_request_count") == 0):
        return "blocked", "source, run, attempt or independent provider counter unavailable", {}
    steps = operator_sequence(fixture["paths"])
    observations = {"source_revision": source, "run_id": run_id, "run_attempt": attempt,
                    "provider_request_count": 0, "steps": steps, "evidence_type": "isolated-fixture",
                    "cleanup": {"status": "not-required", "provider_termination": "not-started"}}
    if fixture.get("mode") != "plan" or fixture.get("claimed_runtime") is True:
        return "fail", "a plan or unresolved dispatch cannot prove deployed runtime", observations
    if steps != fixture["expected_steps"]:
        return "fail", "component or workflow selection differs from independent oracle", observations
    if any(step["component"] == "shared Lambda and Browser" and step["trigger"] != "dispatch apply"
           for step in steps):
        return "fail", "shared provider must use explicit protected apply", observations
    return "pass", "selected reviewed workflows; runtime was not claimed", observations


def release_ac02(fixture):
    """Reconcile isolated run and receipt snapshots without dispatching a workflow."""
    if not isinstance(fixture, dict) or fixture.get("provider_request_count") != 0:
        return "blocked", "independent provider counter or release fixture unavailable", {}
    try:
        ancestors = set(tuple(pair) for pair in fixture["ancestry"])
        result = reconcile(operator_sequence(fixture["paths"]), fixture["source_revision"],
                           fixture["main_revision"], fixture["manifest"], fixture["runs"],
                           fixture["receipts"], lambda older, newer: older == newer or (older, newer) in ancestors,
                           environment=fixture["environment"], account=fixture["account"])
        decisions = [{key: decision.get(key) for key in ("component", "action", "source_revision",
                                                         "run_id", "run_attempt")}
                     for decision in result["decisions"]]
    except (KeyError, TypeError, ValueError):
        return "blocked", "observed run, receipt or main ancestry unavailable", {}
    observations = {"source_revision": fixture["source_revision"],
                    "main_revision": fixture["main_revision"], "decisions": decisions,
                    "provider_request_count": 0, "evidence_type": "isolated-fixture",
                    "cleanup": {"status": "not-required", "provider_termination": "not-started"}}
    if decisions != fixture.get("expected_decisions") or any(
            decision["action"] != "reuse" for decision in decisions):
        return "fail", "unverified, duplicate or newer incompatible release was not safely reconciled", observations
    return "pass", "compatible observed release receipts reused without dispatch", observations


def release_ac03(fixture):
    """Inspect an isolated saved attempt and independently matched resume receipt."""
    if not isinstance(fixture, dict) or fixture.get("provider_request_count") != 0:
        return "blocked", "isolated journal and independent provider counter unavailable", {}
    try:
        prerequisites(fixture["selected"], fixture["bindings"])
        journal = load_journal(fixture["journal_path"])
        stage = fixture["resume_stage"]
        attempt = journal["stages"][stage]
        if (journal["source"] != fixture["source_revision"]
                or attempt != fixture["expected_attempt"]
                or fixture["next_stage"] in journal["stages"]):
            return "fail", "saved attempt or untouched next stage differs from independent oracle", {}
        action = journal_decision(fixture["journal_path"], stage, bindings=fixture["bindings"],
                                  resume=True, receipts_dir=fixture["receipts_dir"])
        next_action = journal_decision(fixture["journal_path"], fixture["next_stage"],
                                       bindings=fixture["bindings"], resume=True)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        return "blocked", str(exc), {}
    observations = {"source_revision": journal["source"], "run_id": attempt["run_id"],
                    "run_attempt": attempt["run_attempt"], "resume_action": action,
                    "next_action": next_action, "evidence_type": "isolated-fixture",
                    "provider_request_count": 0,
                    "cleanup": {"status": "not-required", "provider_termination": "not-started"}}
    if action != "skip" or next_action != "run":
        return "fail", "resume skipped an unverified stage or repeated a verified one", observations
    return "pass", "only independently receipted stages can resume", observations



def release_ac04(fixture, *, readback=None, source, account, gateway_image, facade_image, live=False):
    if live and (not isinstance(fixture, dict) or readback is None):
        return "blocked", "Coordinator: supply the approved private component manifest and authorized independent runtime observer", {}
    if not live:
        if not isinstance(fixture, dict) or fixture.get("provider_request_count") != 0:
            return "blocked", "isolated component readbacks and zero-provider-call counter unavailable", {}
        readback = lambda phase: fixture["readbacks"][phase]
    try:
        observations = verify_window(fixture, readback, source=source, account=account,
                                     gateway_image=gateway_image, facade_image=facade_image)
    except (KeyError, TypeError, ValueError) as exc:
        return "fail", str(exc), {}
    observations["evidence_type"] = "independent-runtime" if live else "isolated-fixture"
    observations["provider_request_count"] = 0 if not live else None
    return "pass", "selected runtime images remained pinned through evaluation handoff", observations


def verify_gateway(url):
    if not url.startswith("https://"):
        raise ValueError("HTTPS gateway required")
    with urlopen(url.rstrip("/") + "/api/health", timeout=15) as response:
        if json.load(response).get("status") != "healthy":
            raise ValueError("deployed gateway is not healthy")


def write_results(directory, report):
    destination = Path(directory)
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "evidence.json").write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    suite = ElementTree.Element("testsuite", name="tools-live-evaluation",
                                 tests=str(len(report["scenarios"])),
                                 failures=str(sum(row["status"] != "pass" for row in report["scenarios"])))
    if report.get("error") and not report["scenarios"]:
        ElementTree.SubElement(ElementTree.SubElement(suite, "testcase", name="scenario-selection"),
                               "failure", message=report["error"])
        suite.set("tests", "1")
        suite.set("failures", "1")
    for row in report["scenarios"]:
        entry = ElementTree.SubElement(suite, "testcase", name=row["scenario_id"] + "[" + row["cell_id"] + "]",
                                       classname=",".join(row["tags"]))
        if row["status"] != "pass":
            ElementTree.SubElement(entry, "failure", message=row["status"]).text = row.get("reason", "")
    ElementTree.ElementTree(suite).write(destination / "junit.xml", encoding="unicode", xml_declaration=True)


def evaluate(pattern, output, gateway_url, gateway_revision, gateway_image, facade_image, *, command,
             scenarios=SCENARIOS, client_factory=MCPClient, fault_driver_factory=None,
             provider_observer=None, access_driver_factory=None, access_observer=None,
             integration_driver_factory=None, integration_observer=None,
             cleanup_driver_factory=None, cleanup_observer=None, live=False,
             contract_fixture=None, pinned_client_factory=None, release_manifest=None, release_observer=None,
             release_source_revision=None, release_account=None):
    if not IMAGE.fullmatch(facade_image) or not IMAGE.fullmatch(gateway_image) or not REVISION.fullmatch(gateway_revision):
        raise ValueError("verified gateway and façade images and expected revision required")
    report = {"evidence_schema": "workflow-evaluation/v1", "schema_version": 1,
              "live_attestation": live, "scenario_filter": pattern,
              "github_run_id": os.environ.get("GITHUB_RUN_ID"),
              "github_run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
              "deployed_revisions": {"gateway": gateway_revision, "gateway_image": gateway_image, "facade_image": facade_image},
              "started_at": datetime.now(UTC).isoformat(), "scenarios": [],
              "harness_revision": os.environ.get("GITHUB_SHA")}
    try:
        validate_scenarios(scenarios)
        try:
            selected = select_scenarios(pattern, scenarios)
            report["selected_scenario_ids"] = [case.identifier for case in selected]
            if live and any(case.action in {"release_ac01", "release_ac02", "release_ac03"} for case in selected):
                report["live_attestation"] = False
            if live and any(case.action == "access_live" for case in selected) and len(selected) != 1:
                raise ValueError("SCN-8065-04 must run alone to preserve the $20 test-run bound; "
                                 "qualification must enumerate every repair case and run it separately")
        except ValueError as exc:
            report["selection_error"] = str(exc)
            raise
        selected_cells = [(case, client_name, tool) for case in selected for client_name, tool in
                          ([(client_name, "contract") for client_name in CLIENTS] if case.action == "contract_ac04"
                           else [("cli", "contract")] if case.action in {"contract_ac01", "contract_ac02", "contract_ac03"}
                           else [("cli", tool) for tool in ("search", "interpreter", "browser")]
                                if case.action in {"cleanup_ac01", "cleanup_ac02"}
                           else [("cli", "search")]
                                if case.action in {"cleanup_ac03", "cleanup_ac04"}
                           else [("cli", "gateway")] if case.action == "access_live"
                           else [("operator", "release")] if case.action in {"release_ac01", "release_ac02", "release_ac03", "release_ac04"}
                           else matrix_cells(case.identifier))]
        for case, client_name, tool in selected_cells:
            report["scenarios"].append({"scenario_id": case.identifier,
                                        "cell_id": client_name + ":" + tool,
                                        "tags": ["@scenario " + case.identifier] +
                                        [("@acceptance " if story.startswith("AC-") else "@story ") + story
                                         for story in case.stories],
                                        "client": client_name, "tool": tool,
                                        "client_version": None, "status": "not-run"})
            if match := REPAIR_SCENARIO.fullmatch(case.identifier):
                row = report["scenarios"][-1]
                row.update({"issue_number": int(match[1]), "local_scenario_id": "SCN-" + match[2]})
                row["tags"].insert(1, "@story " + match[1])
        release_only = all(case.action in {"release_ac01", "release_ac02", "release_ac03", "release_ac04"} for case in selected)
        if not release_only:
            verify_gateway(gateway_url)
        reserved_cost_usd = 0
        with nullcontext(None) if release_only else client_factory(command) as client:
            for (case, client_name, tool), row in zip(selected_cells, report["scenarios"]):
                if client is not None and client_name == "cli" and case.action != "contract_ac04":
                    row["client_version"] = client.version
                try:
                    if case.action in {"release_ac01", "release_ac02", "release_ac03"}:
                        row["evidence_scope"] = "repository-integration"
                        row["cleanup"] = {"status": "not-required", "provider_termination": "not-started"}
                        if live:
                            row["status"] = "blocked"
                            row["reason"] = "isolated release fixture cannot establish deployed acceptance; run it without live mode"
                            continue
                        handler = {"release_ac01": release_ac01, "release_ac02": release_ac02,
                                   "release_ac03": release_ac03}[case.action]
                        row["status"], row["reason"], row["observations"] = handler(contract_fixture)
                        continue
                    if case.action == "release_ac04":
                        row["cleanup"] = {"status": "not-required", "provider_termination": "not-started"}
                        row["evidence_scope"] = "deployed-target" if live else "repository-integration"
                        selected_manifest = release_manifest if live else contract_fixture
                        row["status"], row["reason"], row["observations"] = release_ac04(
                            selected_manifest, readback=release_observer if live else None,
                            source=release_source_revision or gateway_revision,
                            account=release_account or (selected_manifest or {}).get("account", ""),
                            gateway_image=gateway_image, facade_image=facade_image, live=live)
                        if live:
                            if row["status"] != "pass":
                                report["live_attestation"] = False
                            else:
                                report["release_source_revision"] = release_manifest["source_revision"]
                                report["account"] = row["observations"]["account"]
                                report["environment"] = "dev"
                                report["github_run_id"] = int(os.environ.get("GITHUB_RUN_ID", "0"))
                                report["github_run_attempt"] = int(os.environ.get("GITHUB_RUN_ATTEMPT", "0"))
                        continue
                    if case.action in {"access_ac01", "access_ac02", "access_ac03"}:
                        row["cleanup"] = {"status": "not-run"}
                        row["evidence_scope"] = "repository-integration"
                        if live:
                            row["status"] = "blocked"
                            row["reason"] = "local integration scenario cannot establish deployed acceptance; run it without live mode"
                            continue
                        try:
                            driver = integration_driver_factory(case, client_name, tool) if integration_driver_factory else None
                            selector = {"access_ac01": access_ac01, "access_ac02": access_ac02,
                                        "access_ac03": access_ac03}[case.action]
                            row.update(selector(driver, integration_observer))
                        except FixtureUnavailable:
                            row["reason"] = "isolated access fixture and independent observer unavailable"
                        continue
                    if case.action in {"cleanup_ac01", "cleanup_ac02", "cleanup_ac03", "cleanup_ac04"}:
                        row["cleanup"] = {"status": "not-run"}
                        row["evidence_scope"] = "repository-integration"
                        if live:
                            row["status"] = "blocked"
                            row["reason"] = "isolated cleanup fixture cannot establish deployed acceptance"
                            continue
                        try:
                            driver = cleanup_driver_factory(case, client_name, tool) if cleanup_driver_factory else None
                            selector = {"cleanup_ac01": cleanup_ac01, "cleanup_ac02": cleanup_ac02,
                                        "cleanup_ac03": cleanup_ac03, "cleanup_ac04": cleanup_ac04}[case.action]
                            row.update(selector(driver, cleanup_observer, tool))
                        except FixtureUnavailable:
                            row["reason"] = "isolated cleanup fixture and independent observer unavailable"
                        continue
                    if case.action == "access_live":
                        row["fixture"] = {"scope": "run-owned-isolated", "max_sessions": 1,
                                          "ttl_seconds": 300, "cleanup_seconds": 600, "max_cost_usd": "20"}
                        row["cleanup"] = {"status": "not-run", "provider_termination": None}
                        if not live or client_name != "cli":
                            row["reason"] = "protected selected-tenant fixture unavailable"
                            continue
                        try:
                            driver = access_driver_factory(case, client_name, tool) if access_driver_factory else None
                            row.update(run_access_fixture(ACCESS_LIVE_FIXTURE, driver))
                            row["status"], row["reason"] = access_verdict(
                                ACCESS_LIVE_FIXTURE, row, observer=access_observer, live=live,
                            )
                        except FixtureUnavailable:
                            row["reason"] = "approved private fixture and independent observer unavailable"
                        continue
                    if case.action == "contract_ac04":
                        fixture = contract_fixture.get(client_name) if isinstance(contract_fixture, dict) else None
                        try:
                            validate_contract_ac04_fixture(fixture)
                        except FixtureUnavailable:
                            row["reason"] = "priced authorized per-client fixture unavailable"
                            continue
                        if reserved_cost_usd + fixture["max_cost_usd"] > 20:
                            row["reason"] = "run-wide $20 cost bound exceeded"
                            continue
                        row["fixture_bounds"] = {key: fixture[key] for key in
                                                 ("max_seconds", "session_ttl_seconds", "cleanup_seconds", "max_cost_usd")}
                        if pinned_client_factory is None or (live and provider_observer is None):
                            row["reason"] = "pinned client adapter or independent provider observer unavailable"
                            continue
                        try:
                            adapter = pinned_client_factory(client_name, fixture)
                        except FixtureUnavailable:
                            adapter = None
                        if adapter is None:
                            row["reason"] = "pinned client adapter unavailable"
                            continue
                        reserved_cost_usd += fixture["max_cost_usd"]
                        with adapter as pinned:
                            row["client_version"] = getattr(pinned, "version", None)
                            row["status"], row["reason"], row["observations"] = contract_ac04(
                                pinned, fixture, provider_observer, live=live)
                        continue
                    if case.action == "contract_ac01":
                        if contract_fixture is None:
                            row["reason"] = "isolated search and interpreter fixture unavailable"
                            continue
                        row["observations"] = contract_ac01(client, contract_fixture)
                        row["status"] = "blocked"
                        row["reason"] = "independent provider readback and cleanup unavailable"
                        continue
                    if case.action == "contract_ac02":
                        if contract_fixture is None:
                            row["reason"] = "isolated foreign-handle fixture unavailable"
                            continue
                        row["observations"] = contract_ac02(client, contract_fixture)
                        row["status"] = "blocked"
                        row["reason"] = "independent provider dispatch counter unavailable"
                        continue
                    if case.action == "contract_ac03":
                        if contract_fixture is None or fault_driver_factory is None:
                            row["reason"] = "isolated lost-reply fixture or fault driver unavailable"
                            continue
                        try:
                            driver = fault_driver_factory(case, client_name, tool)
                        except FixtureUnavailable:
                            driver = None
                        if driver is None:
                            row["reason"] = "isolated lost-reply fault driver unavailable"
                            continue
                        row["observations"] = contract_ac03(client, client_factory, command, driver, contract_fixture)
                        row["status"] = "blocked"
                        row["reason"] = "independent provider dispatch readback unavailable"
                        continue
                    if case.action == "lifecycle":
                        fixture = fixture_for_cell(FIXTURES[case.identifier], tool)
                        row["fixture"] = fixture_summary(fixture)
                        row.update({"execution_id": None, "run_id": None, "request_ids": [],
                                    "operation_ids": [], "provider_request_observations": [],
                                    "artifact_sha256": [],
                                    "cleanup": {"status": "not-run", "provider_termination": None}})
                        if client_name != "cli" or tool == "gateway":
                            row["reason"] = "real client or workload fixture unavailable"
                            continue
                        try:
                            driver = fault_driver_factory(case, client_name, tool) if fault_driver_factory else None
                            row.update(run_fixture(fixture, driver))
                            row["status"], row["reason"] = lifecycle_verdict(
                                fixture, row, observer=provider_observer, live=live
                            )
                        except FixtureUnavailable:
                            row["reason"] = "isolated authorized fault driver and provider observer unavailable"
                        continue
                    if case.action != "list_tools" or client_name != "cli":
                        row["reason"] = "real client or workload fixture unavailable"
                        continue
                    listing = client.request("tools/list")
                    names = [tool["name"] for tool in listing["tools"]]
                    if not any(name.startswith("websearch___") for name in names):
                        raise ValueError("deployed gateway did not expose an entitled search tool")
                    row["status"] = "blocked" if case.identifier == "SCN-TLS-0017" else "pass"
                    if row["status"] == "blocked":
                        row["reason"] = "artifact upload and gate consumption not yet verified"
                    row["observations"] = {"tools_list_sha256": hashlib.sha256(
                        json.dumps(sorted(names), separators=(",", ":")).encode()).hexdigest()}
                except (ValueError, KeyError, TimeoutError, OSError) as exc:
                    row["status"], row["reason"] = "fail", type(exc).__name__
    except (ValueError, KeyError, TimeoutError, OSError) as exc:
        report["error"] = type(exc).__name__
    finally:
        report["completed_at"] = datetime.now(UTC).isoformat()
        write_results(output, report)
    return not report.get("error") and bool(report["scenarios"]) and all(
        row["status"] == "pass" for row in report["scenarios"])


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--lint", action="store_true")
    parser.add_argument("--scenario-filter", default="SCN-TLS-00*")
    parser.add_argument("--output")
    parser.add_argument("--gateway-url")
    parser.add_argument("--gateway-revision")
    parser.add_argument("--gateway-image")
    parser.add_argument("--facade-image")
    args = parser.parse_args(argv)
    if args.lint:
        try:
            validate_scenarios(SCENARIOS)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        return 0
    if not all((args.output, args.gateway_url, args.gateway_revision, args.gateway_image, args.facade_image)):
        parser.error("output, gateway URL, revision and image digests are required for a live run")
    live = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" and os.environ.get("GITHUB_REF") == "refs/heads/main"
    access_driver_factory, access_observer = private_access_bindings() if live else (None, None)
    release_manifest, release_observer = private_release_bindings() if live else (None, None)
    passed = evaluate(args.scenario_filter, args.output, args.gateway_url, args.gateway_revision,
                      args.gateway_image, args.facade_image, command=["modules/gateway/cli/adp", "mcp"],
                      access_driver_factory=access_driver_factory, access_observer=access_observer, live=live,
                      release_manifest=release_manifest, release_observer=release_observer,
                      release_source_revision=os.environ.get("SOURCE_REVISION"),
                      release_account=os.environ.get("EXPECTED_ACCOUNT"))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
