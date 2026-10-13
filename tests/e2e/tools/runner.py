"""Protected tools evaluation via the installed stdio MCP client."""

import argparse
import fnmatch
import hashlib
import json
import os
import re
import select
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.request import urlopen
from xml.etree import ElementTree

from tests.e2e.tools.scenarios import (
    BASE_STORIES,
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


@dataclass(frozen=True)
class Scenario:
    identifier: str
    stories: tuple[str, ...]
    action: str


SCENARIOS = tuple(
    Scenario("SCN-TLS-" + number, stories, "list_tools" if number == "0017" else "unavailable")
    for number, stories in BASE_STORIES.items()
) + tuple(Scenario(fixture.identifier, fixture.stories, "lifecycle") for fixture in LIFECYCLE_FIXTURES)
FIXTURES = {fixture.identifier: fixture for fixture in LIFECYCLE_FIXTURES}


def validate_scenarios(scenarios):
    identifiers = set()
    for case in scenarios:
        if not re.fullmatch(r"SCN-TLS-[0-9]{4}", case.identifier) or case.identifier in identifiers:
            raise ValueError("scenario IDs must be unique SCN-TLS-nnnn values")
        if not case.stories or len(set(case.stories)) != len(case.stories) or any(
            not re.fullmatch(r"TLS-(?:S|C|D)[0-9]{2}", story) for story in case.stories
        ):
            raise ValueError(f"{case.identifier}: at least one valid, unique story tag is required")
        identifiers.add(case.identifier)
    if not identifiers:
        raise ValueError("scenario registry is empty")


def select_scenarios(pattern, scenarios=SCENARIOS):
    selected = [case for case in scenarios if pattern in {"full", "l5"} or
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

    def request(self, method, params=None):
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
        if decoded.get("id") != self.sequence or decoded.get("jsonrpc") != "2.0" or "error" in decoded:
            raise ValueError("MCP request failed or returned an unexpected response")
        return decoded["result"]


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
             provider_observer=None, live=False):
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
        selected = select_scenarios(pattern, scenarios)
        selected_cells = [(case, client_name, tool) for case in selected
                          for client_name, tool in matrix_cells(case.identifier)]
        for case, client_name, tool in selected_cells:
            report["scenarios"].append({"scenario_id": case.identifier,
                                        "cell_id": client_name + ":" + tool,
                                        "tags": ["@scenario " + case.identifier] +
                                        ["@story " + story for story in case.stories],
                                        "client": client_name, "tool": tool,
                                        "client_version": None, "status": "not-run"})
        verify_gateway(gateway_url)
        with client_factory(command) as client:
            for (case, client_name, tool), row in zip(selected_cells, report["scenarios"]):
                if client_name == "cli":
                    row["client_version"] = client.version
                try:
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
    passed = evaluate(args.scenario_filter, args.output, args.gateway_url, args.gateway_revision,
                      args.gateway_image, args.facade_image, command=["modules/gateway/cli/adp", "mcp"], live=live)
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
