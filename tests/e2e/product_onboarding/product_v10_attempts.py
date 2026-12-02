"""Carry executed V10 AC-01/02 evidence into AC-03 within the same fresh pass.

This does not run or grade the scenarios. It requires their successful pytest
executions, retained client observations and independently verified cleanup.
The release fixture rereads those files instead of inventing prior pass records.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from xml.etree import ElementTree

from tests.e2e.new_ui.product_suite_cleanup import validate_cleanup
from tests.e2e.product_onboarding.product_v02_record import private_json

SELECTORS = {
    "AC-01": "tests/e2e/product_onboarding/test_v10.py::live_cli_full_journeys",
    "AC-02": "tests/e2e/product_onboarding/test_v10.py::live_cli_peer_unavailable",
}
RELEASE_SELECTOR = "tests/e2e/product_onboarding/test_v10.py::live_cli_release_evidence"


def identity(environment):
    run = f"product-{environment['GITHUB_RUN_ID']}-{environment['GITHUB_RUN_ATTEMPT']}"
    source = environment["PRODUCT_EXPECTED_REVISION"]
    requirements = environment["PRODUCT_V10_REQUIREMENTS_REVISION"]
    if (
        not re.fullmatch(r"product-[1-9][0-9]{0,19}-[1-9][0-9]{0,5}", run)
        or not all(
            isinstance(value, str) and re.fullmatch(r"[a-f0-9]{40}", value)
            for value in (source, requirements)
        )
        or environment.get("PRODUCT_V10_SOURCE_REVISION") != source
    ):
        raise ValueError(
            "V10 prior attempts need the selected workflow and release revisions"
        )
    return {
        "run_id": run,
        "source_revision": source,
        "requirements_revision": requirements,
    }


def owned_bytes(root, path, *, empty=False):
    root, path = Path(root), Path(path)
    if (
        not root.is_absolute()
        or not path.is_absolute()
        or ".." in path.parts
        or not path.is_relative_to(root)
    ):
        raise ValueError("V10 prior evidence is outside this pass")
    if any(item.is_symlink() for item in (path, *path.parents)):
        raise ValueError("V10 prior evidence cannot follow symlinks")
    if (
        not root.is_dir()
        or root.stat().st_uid != os.getuid()
        or root.stat().st_mode & 0o777 != 0o700
        or not path.is_file()
        or path.stat().st_uid != os.getuid()
        or path.stat().st_mode & 0o777 != 0o600
        or not (0 if empty else 1) <= path.stat().st_size <= 2 * 1024 * 1024
    ):
        raise ValueError("V10 prior evidence must be private, bounded and owned")
    return path.read_bytes()


def document(root, path):
    return json.loads(
        owned_bytes(root, path),
        parse_constant=lambda _: (_ for _ in ()).throw(
            ValueError("Non-finite V10 evidence")
        ),
    )


def file_reference(root, path):
    return "evidence/" + root.name + "/" + Path(path).relative_to(root).as_posix()


def suite_id(prefix, criterion, selector):
    return (
        prefix
        + "-issue-8267-"
        + criterion.lower()
        + "-"
        + hashlib.sha256(selector.encode()).hexdigest()[:8]
    )


def inspect_attempt(root, criterion, results, environment):
    """Validate original execution and observations, including teardown failures."""
    expected = identity(environment)
    selector = SELECTORS[criterion]
    if (
        not isinstance(results, list)
        or len(results) != 1
        or not isinstance(results[0], dict)
        or results[0].get("selector") != selector
        or results[0].get("status") != "passed"
        or type(results[0].get("tests")) is not int
        or results[0]["tests"] != 1
    ):
        raise ValueError("V10 prior selector did not execute successfully")
    result = results[0]
    selected_suite = suite_id(root.name, criterion, selector)
    case_root = root / ("issue-8267-" + criterion.lower())
    report = Path(result["report_path"])
    digest = hashlib.sha256(selector.encode()).hexdigest()[:8]
    work = case_root / ("selected-" + digest)
    cleanup_path = work / "test-results/product-suite-cleanup.json"
    if (
        report.parent != case_root
        or result.get("suite_id") != selected_suite
        or result.get("cleanup_path") != str(cleanup_path)
    ):
        raise ValueError("V10 prior selector belongs to another pass or suite")
    raw = owned_bytes(root, report)
    if hashlib.sha256(raw).hexdigest() != result.get("report_sha256"):
        raise ValueError("V10 prior report changed after execution")
    tree = ElementTree.fromstring(raw)
    suites = (
        [tree]
        if tree.tag == "testsuite"
        else list(tree)
        if tree.tag == "testsuites"
        else []
    )
    cases = [case for suite in suites for case in suite.findall("testcase")]
    if (
        not suites
        or any(suite.tag != "testsuite" for suite in suites)
        or sum(int(suite.get("tests", "0")) for suite in suites) != 1
        or any(
            int(suite.get(field, "0")) != 0
            for suite in suites
            for field in ("failures", "errors", "skipped")
        )
        or len(cases) != 1
        or cases[0].get("classname") != "tests.e2e.product_onboarding.test_v10"
        or cases[0].get("name") != selector.split("::")[1]
        or any(
            cases[0].find(field) is not None
            for field in ("failure", "error", "skipped")
        )
    ):
        raise ValueError(
            "V10 prior JUnit contains a missing, failed or skipped scenario"
        )
    execution_path = report.with_suffix(".execution.json")
    execution = document(root, execution_path)
    command = result.get("command")
    source_root = Path(__file__).resolve().parents[3]
    selected = (
        str(source_root / selector.split("::")[0]) + "::" + selector.split("::")[1]
    )
    if (
        not isinstance(command, list)
        or len(command) != 7
        or command[1:4] != ["-m", "pytest", "-q"]
        or command[4:] != [f"--rootdir={source_root}", f"--junitxml={report}", selected]
        or execution.get("command") != command
        or type(execution.get("returncode")) is not int
        or execution["returncode"] != 0
        or execution.get("timed_out") is not False
    ):
        raise ValueError("V10 prior execution has no successful selected command")
    files = [report, execution_path]
    for stream in ("stdout", "stderr"):
        path = report.with_suffix("." + stream + ".txt")
        output = owned_bytes(root, path, empty=True)
        recorded = execution.get("outputs", {}).get(stream, {})
        if (
            recorded.get("path") != path.name
            or recorded.get("bytes") != len(output)
            or type(recorded.get("truncated")) is not bool
        ):
            raise ValueError("V10 prior execution diagnostics are incomplete")
        files.append(path)
    cleanup = validate_cleanup(
        document(root, cleanup_path),
        {**environment, "PRODUCT_SUITE_ID": selected_suite},
    )
    points = (
        ("idea", "existing_assets", "running_product")
        if criterion == "AC-01"
        else ("idea",)
    )
    if set(cleanup["cases"]) != {"cli_" + point for point in points}:
        raise ValueError(
            "V10 prior cleanup does not cover the selected starting points"
        )
    observation_files = [cleanup_path]
    for point in points:
        path = (
            work
            / "test-results/screenshots"
            / (expected["run_id"] + "-cli_" + point + "-clients.json")
        )
        clients = document(root, path)
        if (
            any(clients.get(key) != value for key, value in expected.items())
            or clients.get("suite_id") != selected_suite
            or clients.get("starting_point") != point
            or any(
                clients.get(key) != cleanup["cases"]["cli_" + point][key]
                for key in ("product_id", "project_id")
            )
            or not isinstance(clients.get("cli_events"), list)
            or not clients["cli_events"]
            or any(
                event.get("exit_code") != 0 or not event.get("command")
                for event in clients["cli_events"]
            )
            or not isinstance(clients.get("api_readbacks"), list)
            or not clients["api_readbacks"]
            or not isinstance(clients.get("viewports"), list)
            or not clients["viewports"]
            or not isinstance(clients.get("cleanup"), dict)
            or any(
                clients["cleanup"].get(key) != cleanup["cases"]["cli_" + point][key]
                for key in ("run_id", "product_id", "project_id")
            )
            or any(
                clients["cleanup"].get(key) is not True
                for key in ("owned_absent", "shared_unchanged")
            )
        ):
            raise ValueError(
                "V10 prior client observations or owned cleanup are incomplete"
            )
        observation_files.append(path)
        for viewport in clients["viewports"]:
            screenshot = Path(viewport.get("screenshot", ""))
            if screenshot.parent != work / "test-results/screenshots":
                raise ValueError("V10 prior screenshot belongs to another suite")
            owned_bytes(root, screenshot)
            observation_files.append(screenshot)
    if criterion == "AC-02":
        path = (
            work
            / "test-results/screenshots"
            / (expected["run_id"] + "-peer-observations.json")
        )
        peers = document(root, path)
        if (
            any(peers.get(key) != value for key, value in expected.items())
            or peers.get("suite_id") != selected_suite
            or any(
                not isinstance(peers.get(key), list) or not peers[key]
                for key in ("operations", "membership", "browser", "attempts")
            )
        ):
            raise ValueError("V10 prior deferred-peer observations are incomplete")
        observation_files.append(path)
        for operation in peers["operations"]:
            observation = Path(operation.get("observation_ref", ""))
            if observation.parent != work / "test-results/screenshots" or document(
                root, observation
            ) != operation.get("operations"):
                raise ValueError(
                    "V10 prior operation readback differs from its retained observation"
                )
            observation_files.append(observation)
        screenshots = [
            Path(item["screenshot"])
            for item in peers["browser"]
            if "screenshot" in item
        ]
        if not screenshots:
            raise ValueError("V10 prior peer UI has no screenshot")
        for screenshot in screenshots:
            if screenshot.parent != work / "test-results/screenshots":
                raise ValueError("V10 prior peer UI belongs to another suite")
            owned_bytes(root, screenshot)
            observation_files.append(screenshot)

    def inventory(paths):
        return [
            {
                "ref": file_reference(root, path),
                "sha256": hashlib.sha256(
                    owned_bytes(root, path, empty=True)
                ).hexdigest(),
            }
            for path in paths
        ]

    return {"execution": inventory(files), "observations": inventory(observation_files)}


def retain_prior_attempts(root, results, environment):
    root = Path(root)
    if root.name not in ("pass-1", "pass-2"):
        raise ValueError("V10 prior attempts require a named fresh regression pass")
    selected = {
        criterion: results.get("issue-8267-" + criterion.lower())
        for criterion in SELECTORS
    }
    proofs = {
        criterion: inspect_attempt(root, criterion, entries, environment)
        for criterion, entries in selected.items()
    }
    attempts = {}
    for criterion, proof in proofs.items():
        refs = {}
        for kind, files in proof.items():
            path = (
                root / ("issue-8267-" + criterion.lower()) / ("v10-" + kind + ".json")
            )
            private_json(
                path, {**identity(environment), "criterion": criterion, "files": files}
            )
            refs["artifact_ref" if kind == "execution" else "readback_ref"] = (
                file_reference(root, path)
            )
        attempts[criterion] = {
            **identity(environment),
            **refs,
            "scenario_id": "SCN-" + criterion[-2:],
            "selector": SELECTORS[criterion],
            "result": "pass",
            "expected": "Selected live scenario and owned cleanup pass",
            "actual": "Pytest completed with retained CLI, browser and API observations and verified cleanup",
            "attempt_history": [
                {
                    "attempt_id": root.name + "-v10-" + criterion.lower(),
                    "run_id": identity(environment)["run_id"],
                    "result": "pass",
                    **refs,
                }
            ],
        }
    path = root / "v10-prior-attempts.json"
    private_json(
        path,
        {
            **identity(environment),
            "pass": root.name,
            "results": selected,
            "attempts": attempts,
        },
    )
    return str(path)


def load_prior_attempts(path, environment):
    path = Path(path)
    root = path.parent
    if (
        root.name not in ("pass-1", "pass-2")
        or path.name != "v10-prior-attempts.json"
        or environment.get("PRODUCT_SUITE_ID")
        != suite_id(root.name, "AC-03", RELEASE_SELECTOR)
    ):
        raise ValueError("V10 release must read prior attempts from its own pass")
    retained = document(root, path)
    if (
        any(retained.get(key) != value for key, value in identity(environment).items())
        or retained.get("pass") != root.name
        or set(retained.get("results", {})) != set(SELECTORS)
        or set(retained.get("attempts", {})) != set(SELECTORS)
    ):
        raise ValueError("V10 prior attempts have a different run, source or selection")
    for criterion in SELECTORS:
        proof = inspect_attempt(
            root, criterion, retained["results"][criterion], environment
        )
        entry = retained["attempts"][criterion]
        for kind, files in proof.items():
            evidence_path = (
                root / ("issue-8267-" + criterion.lower()) / ("v10-" + kind + ".json")
            )
            ref_key = "artifact_ref" if kind == "execution" else "readback_ref"
            if entry.get(ref_key) != file_reference(root, evidence_path) or document(
                root, evidence_path
            ) != {**identity(environment), "criterion": criterion, "files": files}:
                raise ValueError(
                    "V10 retained observations changed after the prior attempt"
                )
        if (
            any(entry.get(key) != value for key, value in identity(environment).items())
            or entry.get("result") != "pass"
            or entry.get("selector") != SELECTORS[criterion]
            or entry.get("scenario_id") != "SCN-" + criterion[-2:]
            or entry.get("attempt_history")
            != [
                {
                    "attempt_id": root.name + "-v10-" + criterion.lower(),
                    "run_id": identity(environment)["run_id"],
                    "result": "pass",
                    "artifact_ref": entry["artifact_ref"],
                    "readback_ref": entry["readback_ref"],
                }
            ]
        ):
            raise ValueError("V10 prior attempt history is incomplete or mismatched")
    return retained["attempts"]
