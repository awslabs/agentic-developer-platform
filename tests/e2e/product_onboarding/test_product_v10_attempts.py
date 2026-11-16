"""Offline evidence faults; these synthetic records never establish live acceptance."""

import hashlib
import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from xml.etree.ElementTree import Element, SubElement, tostring

import pytest

from tests.e2e.product_onboarding import product_v10_attempts as attempts
from tests.e2e.product_onboarding.product_v02_record import private_json


def replace_json(path, transform):
    value = json.loads(path.read_text())
    transform(value)
    path.write_text(json.dumps(value))


@pytest.fixture
def evidence(tmp_path):
    root = tmp_path / "pass-1"
    root.mkdir(mode=0o700)
    environment = {
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "1",
        "PRODUCT_EXPECTED_REVISION": "a" * 40,
        "PRODUCT_V10_SOURCE_REVISION": "a" * 40,
        "PRODUCT_V10_REQUIREMENTS_REVISION": "b" * 40,
        "PRODUCT_SUITE_ID": attempts.suite_id(
            "pass-1", "AC-03", attempts.RELEASE_SELECTOR
        ),
    }
    identity = attempts.identity(environment)
    results, files = {}, {}
    for criterion, selector in attempts.SELECTORS.items():
        check_id = "issue-8267-" + criterion.lower()
        directory = root / check_id
        directory.mkdir(mode=0o700)
        digest = hashlib.sha256(selector.encode()).hexdigest()
        work = directory / ("selected-" + digest[:8])
        screenshots = work / "test-results/screenshots"
        screenshots.mkdir(parents=True, mode=0o700)
        report = directory / ("junit-" + digest[:20] + ".xml")
        xml = Element("testsuite", tests="1", failures="0", errors="0", skipped="0")
        SubElement(
            xml,
            "testcase",
            classname="tests.e2e.product_onboarding.test_v10",
            name=selector.split("::")[1],
        )
        report.write_bytes(tostring(xml))
        report.chmod(0o600)
        source_root = Path(__file__).resolve().parents[3]
        selected = (
            str(source_root / selector.split("::")[0]) + "::" + selector.split("::")[1]
        )
        command = [
            "/offline/python",
            "-m",
            "pytest",
            "-q",
            f"--rootdir={source_root}",
            f"--junitxml={report}",
            selected,
        ]
        execution = {
            "command": command,
            "returncode": 0,
            "timed_out": False,
            "outputs": {},
        }
        for stream in ("stdout", "stderr"):
            path = report.with_suffix("." + stream + ".txt")
            path.write_text("offline controlled output" if stream == "stdout" else "")
            path.chmod(0o600)
            execution["outputs"][stream] = {
                "path": path.name,
                "bytes": path.stat().st_size,
                "truncated": False,
            }
        execution_path = report.with_suffix(".execution.json")
        private_json(execution_path, execution)
        suite = attempts.suite_id(root.name, criterion, selector)
        member = {
            "id": "owner",
            "org_id": "tenant",
            "kind": "member",
            "resource": {"membership_status": "active", "role": "member", "teams": []},
        }
        cleanup = {
            "run_id": identity["run_id"],
            "source_revision": identity["source_revision"],
            "suite_id": suite,
            "cases": {},
            "memberships": {
                "owner": {"baseline": member, "observed": deepcopy(member)}
            },
            "ownership_lock": {"released": True, "version": "offline-observed-version"},
        }
        points = (
            ("idea", "existing_assets", "running_product")
            if criterion == "AC-01"
            else ("idea",)
        )
        client_files, images = [], []
        for point in points:
            scope = {
                "product_id": check_id + "-product-" + point,
                "project_id": check_id + "-project-" + point,
            }
            retirement = {
                "run_id": identity["run_id"],
                **scope,
                "fixture_removed": True,
                "owned_absent": True,
                "shared_unchanged": True,
            }
            cleanup["cases"]["cli_" + point] = retirement
            image = screenshots / (identity["run_id"] + "-cli_" + point + ".png")
            image.write_bytes(b"offline image stand-in")
            image.chmod(0o600)
            images.append(image)
            clients = {
                **identity,
                **scope,
                "suite_id": suite,
                "starting_point": point,
                "cli_events": [
                    {"command": ["adp", "onboard", "resume"], "exit_code": 0}
                ],
                "api_readbacks": [{"status": 200, "body": {"fixture": "offline"}}],
                "viewports": [{"screenshot": str(image)}],
                "cleanup": retirement,
            }
            path = screenshots / (
                identity["run_id"] + "-cli_" + point + "-clients.json"
            )
            private_json(path, clients)
            client_files.append(path)
        cleanup_path = work / "test-results/product-suite-cleanup.json"
        private_json(cleanup_path, cleanup)
        peers_path = screenshots / (identity["run_id"] + "-peer-observations.json")
        operation_path = screenshots / (identity["run_id"] + "-peer-operations-1.json")
        peer_image = screenshots / (identity["run_id"] + "-peer-availability.png")
        if criterion == "AC-02":
            private_json(operation_path, [{"id": "offline-operation"}])
            peer_image.write_bytes(b"offline peer image stand-in")
            peer_image.chmod(0o600)
            private_json(
                peers_path,
                {
                    **identity,
                    "suite_id": suite,
                    "operations": [
                        {
                            "operations": [{"id": "offline-operation"}],
                            "observation_ref": str(operation_path),
                        }
                    ],
                    "browser": [{"screenshot": str(peer_image)}],
                    **{
                        key: [{"controlled": True}]
                        for key in ("membership", "attempts")
                    },
                },
            )
        results[check_id] = [
            {
                "selector": selector,
                "status": "passed",
                "tests": 1,
                "report_path": str(report),
                "report_sha256": hashlib.sha256(report.read_bytes()).hexdigest(),
                "command": command,
                "suite_id": suite,
                "cleanup_path": str(cleanup_path),
            }
        ]
        files[criterion] = SimpleNamespace(
            report=report,
            execution=execution_path,
            cleanup=cleanup_path,
            clients=client_files,
            images=images,
            peers=peers_path,
            operation=operation_path,
            peer_image=peer_image,
        )
    return SimpleNamespace(
        root=root, results=results, environment=environment, files=files
    )


def test_release_loads_distinct_completed_attempts_and_real_file_references(evidence):
    path = attempts.retain_prior_attempts(
        evidence.root, evidence.results, evidence.environment
    )
    loaded = attempts.load_prior_attempts(path, evidence.environment)
    assert set(loaded) == {"AC-01", "AC-02"}
    assert {item["attempt_history"][0]["attempt_id"] for item in loaded.values()} == {
        "pass-1-v10-ac-01",
        "pass-1-v10-ac-02",
    }
    for criterion, item in loaded.items():
        assert item["artifact_ref"] != item["readback_ref"]
        assert item["selector"] == attempts.SELECTORS[criterion]
        ref = evidence.root.parent / item["readback_ref"].removeprefix("evidence/")
        files = json.loads(ref.read_text())["files"]
        assert any(file["ref"].endswith(".png") for file in files)
        assert any(file["ref"].endswith("product-suite-cleanup.json") for file in files)
        if criterion == "AC-02":
            assert any(
                file["ref"].endswith("-peer-observations.json") for file in files
            )
    with pytest.raises(FileExistsError):
        attempts.retain_prior_attempts(
            evidence.root, evidence.results, evidence.environment
        )


@pytest.mark.parametrize(
    "fault",
    [
        "missing_selector",
        "failed_selector",
        "zero_tests",
        "changed_report",
        "skipped_junit",
        "failed_teardown",
        "different_command",
        "timed_out",
        "missing_diagnostic",
        "unreleased_lock",
        "revoked_membership",
        "wrong_source",
        "wrong_requirements",
        "different_suite",
        "missing_clients",
        "failed_cli",
        "missing_api",
        "missing_screenshot",
        "foreign_screenshot",
        "missing_peer_observations",
        "extra_cleanup_scope",
        "missing_operation",
        "missing_peer_screenshot",
    ],
)
def test_release_never_links_incomplete_or_foreign_prior_evidence(evidence, fault):
    first = evidence.results["issue-8267-ac-01"][0]
    files = evidence.files["AC-01"]
    if fault == "missing_selector":
        evidence.results.pop("issue-8267-ac-02")
    elif fault == "failed_selector":
        first["status"] = "failed"
    elif fault == "zero_tests":
        first["tests"] = 0
    elif fault in ("changed_report", "skipped_junit", "failed_teardown"):
        xml = Element("testsuite", tests="1", failures="0", errors="0", skipped="0")
        case = SubElement(
            xml,
            "testcase",
            classname="tests.e2e.product_onboarding.test_v10",
            name="live_cli_full_journeys",
        )
        SubElement(case, "skipped" if fault == "skipped_junit" else "error")
        files.report.write_bytes(tostring(xml))
        if fault != "changed_report":
            first["report_sha256"] = hashlib.sha256(
                files.report.read_bytes()
            ).hexdigest()
    elif fault == "different_command":
        replace_json(
            files.execution, lambda value: value["command"].append("--collect-only")
        )
    elif fault == "timed_out":
        replace_json(files.execution, lambda value: value.update(timed_out=True))
    elif fault == "missing_diagnostic":
        files.report.with_suffix(".stderr.txt").unlink()
    elif fault == "unreleased_lock":
        replace_json(
            files.cleanup, lambda value: value["ownership_lock"].update(released=False)
        )
    elif fault == "revoked_membership":
        replace_json(
            files.cleanup,
            lambda value: value["memberships"]["owner"]["observed"]["resource"].update(
                membership_status="revoked"
            ),
        )
    elif fault in ("wrong_source", "wrong_requirements", "different_suite"):
        key, value = {
            "wrong_source": ("source_revision", "c" * 40),
            "wrong_requirements": ("requirements_revision", "c" * 40),
            "different_suite": ("suite_id", "pass-2-issue-8267-ac-01"),
        }[fault]
        replace_json(files.clients[0], lambda item: item.update({key: value}))
    elif fault == "missing_clients":
        files.clients[0].unlink()
    elif fault == "failed_cli":
        replace_json(
            files.clients[0], lambda value: value["cli_events"][0].update(exit_code=1)
        )
    elif fault == "missing_api":
        replace_json(files.clients[0], lambda value: value.update(api_readbacks=[]))
    elif fault == "missing_screenshot":
        files.images[0].unlink()
    elif fault == "foreign_screenshot":
        replace_json(
            files.clients[0],
            lambda value: value["viewports"][0].update(
                screenshot=str(evidence.files["AC-02"].images[0])
            ),
        )
    elif fault == "missing_peer_observations":
        evidence.files["AC-02"].peers.unlink()
    elif fault == "missing_operation":
        evidence.files["AC-02"].operation.unlink()
    elif fault == "missing_peer_screenshot":
        evidence.files["AC-02"].peer_image.unlink()
    else:
        replace_json(
            files.cleanup,
            lambda value: value["cases"].update(
                extra=deepcopy(value["cases"]["cli_idea"])
            ),
        )
    with pytest.raises(ValueError):
        attempts.retain_prior_attempts(
            evidence.root, evidence.results, evidence.environment
        )
    assert not (evidence.root / "v10-prior-attempts.json").exists()


@pytest.mark.parametrize(
    "fault",
    [
        "changed_clients",
        "changed_screenshot",
        "changed_history",
        "other_pass",
        "other_workflow",
        "other_requirements",
        "missing_wrapper",
    ],
)
def test_release_rereads_proofs_and_refuses_stale_handoff(evidence, fault):
    path = Path(
        attempts.retain_prior_attempts(
            evidence.root, evidence.results, evidence.environment
        )
    )
    environment = dict(evidence.environment)
    if fault == "changed_clients":
        replace_json(
            evidence.files["AC-01"].clients[0],
            lambda value: value.update(unrelated="changed after capture"),
        )
    elif fault == "changed_screenshot":
        evidence.files["AC-01"].images[0].write_bytes(b"different offline image")
    elif fault == "changed_history":
        replace_json(
            path,
            lambda value: value["attempts"]["AC-01"]["attempt_history"].append(
                {"result": "fail"}
            ),
        )
    elif fault == "other_pass":
        environment["PRODUCT_SUITE_ID"] = environment["PRODUCT_SUITE_ID"].replace(
            "pass-1", "pass-2"
        )
    elif fault == "other_workflow":
        environment["GITHUB_RUN_ATTEMPT"] = "2"
    elif fault == "other_requirements":
        environment["PRODUCT_V10_REQUIREMENTS_REVISION"] = "c" * 40
    else:
        (evidence.root / "issue-8267-ac-01/v10-observations.json").unlink()
    with pytest.raises(ValueError):
        attempts.load_prior_attempts(path, environment)


@pytest.mark.parametrize("fault", ["symlink", "parent_symlink", "public", "traversal"])
def test_handoff_rejects_unowned_file_paths(evidence, fault, tmp_path):
    files = evidence.files["AC-01"]
    path = files.clients[0]
    if fault in ("symlink", "parent_symlink"):
        if fault == "parent_symlink":
            path = path.parent
        target = path.with_name(path.name + "-moved")
        path.rename(target)
        path.symlink_to(target)
    elif fault == "public":
        path.chmod(0o644)
    else:
        outside = tmp_path / "outside.json"
        private_json(outside, {})
        with pytest.raises(ValueError, match="outside this pass"):
            attempts.owned_bytes(evidence.root, evidence.root / ".." / "outside.json")
        return
    with pytest.raises(ValueError):
        attempts.retain_prior_attempts(
            evidence.root, evidence.results, evidence.environment
        )
