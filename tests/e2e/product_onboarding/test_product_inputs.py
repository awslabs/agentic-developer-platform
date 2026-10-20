"""Check the protected workflow handoff without treating fixture reports as live evidence."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from tests.e2e.product_onboarding import product_inputs
from tests.e2e.product_onboarding.product_evidence import SCENARIOS
from tests.e2e.product_onboarding.product_publish import publish
from tests.e2e.product_onboarding.test_product_evidence import complete_evidence


@pytest.fixture
def reports(tmp_path):
    evidence = complete_evidence()
    selection = list(SCENARIOS)
    dispatch = {
        "selected_cases": selection,
        "expected_revision": evidence["identities"]["source_revision"],
        "observed_revision": evidence["identities"]["source_revision"],
        "workflow_revision": evidence["identities"]["workflow_revision"],
        "run_id": evidence["run_id"],
        "status": "pass",
        "cleanup_verified": True,
        "observation_ref": evidence["deployment"]["observation_ref"],
    }
    api = {
        "run_id": evidence["run_id"],
        "source_revision": dispatch["expected_revision"],
        "workflow_revision": dispatch["workflow_revision"],
        "observation_ref": dispatch["observation_ref"],
        "inventory": {
            "source_revision": dispatch["expected_revision"],
            "digest": evidence["identities"]["api_image_digest"],
            "pods": [
                {
                    "uid": "private:pod-1",
                    "digest": evidence["identities"]["api_image_digest"],
                }
            ],
        },
        "native": {
            "source_revision": dispatch["expected_revision"],
            "observation_ref": dispatch["observation_ref"],
            "tick_verified": True,
            "tick_digest": evidence["identities"]["api_image_digest"],
            "pod_uids": ["private:pod-1"],
            "database_heads": ["schema-01"],
            "image_heads": ["schema-01"],
        },
        "product": {
            "run_id": evidence["run_id"],
            "source_revision": dispatch["expected_revision"],
            "cleanup": {"fixture_removed": True},
            "results": {
                name: {
                    "product_id": "owned-product",
                    **(
                        {
                            "attempts": [{"state": "response_unknown"}],
                            "cleanup_verified": True,
                        }
                        if name == "api_recovery_cleanup"
                        else {}
                    ),
                }
                for name in selection
            },
        },
    }
    release = {
        "plan_revision": evidence["plan_revision"],
        "identities": deepcopy(evidence["identities"]),
        "deployment": deepcopy(evidence["deployment"]),
    }
    cli = {
        "schema_version": 1,
        "surface": "installed-cli",
        "status": "passed",
        "failures": [],
        "cleanup": "complete",
        "cleanup_outstanding": [],
        "workflow_run_id": evidence["run_id"],
        "evaluation_id": "adp-e2e-20261020-113000-abcdef",
        "artifact_ref": "private:product-v03/test-run-0001/adp-e2e-20261020-113000-abcdef/report.json",
        "attempt_id": "attempt-1",
        "source_revision": dispatch["expected_revision"],
        "workflow_revision": dispatch["workflow_revision"],
        "api_image_digest": evidence["identities"]["api_image_digest"],
        "cli_manifest_sha256": evidence["identities"]["cli_checksum"],
        "cases": [
            {"case_id": case_id, "status": "passed"}
            for case_id in ("PR03-C01", "PR03-C02", "PR03-C03")
        ],
        "attempts": [
            {
                "case_id": case_id,
                "status": "passed",
                **(
                    {
                        "cli_events": [
                            {
                                "argv": ["adp", "product", "show", "--json"],
                                "exit_code": 0,
                                "output": {"status": "ok"},
                            }
                        ]
                    }
                    if case_id == "PR03-C01"
                    else {}
                ),
            }
            for case_id in ("PR03-C01", "PR03-C02", "PR03-C03")
        ],
    }
    paths = {
        key: tmp_path / (key + ".json") for key in ("dispatch", "api", "release", "cli")
    }
    return paths, {"dispatch": dispatch, "api": api, "release": release, "cli": cli}


def produce_and_publish(tmp_path, reports):
    paths, documents = reports
    for key, path in paths.items():
        if documents[key] is not None:
            path.write_text(json.dumps(documents[key]))
    inputs_path, packet_path = (
        tmp_path / "product-b01-inputs.json",
        tmp_path / "product-b01.json",
    )
    inputs = product_inputs.assemble(
        paths["dispatch"],
        paths["api"],
        paths["release"],
        paths["cli"],
        inputs_path,
        packet_path,
    )
    dispatch = documents["dispatch"]
    packet = publish(
        inputs_path,
        paths["dispatch"],
        packet_path,
        selection=",".join(SCENARIOS),
        source_revision=dispatch["expected_revision"],
        workflow_revision=dispatch["workflow_revision"],
    )
    return inputs, packet


def test_controlled_reports_flow_into_exact_dispatch_packet(tmp_path, reports):
    inputs, packet = produce_and_publish(tmp_path, reports)
    assert packet["status"] == "pass"
    assert packet["report_artifact"] == str(tmp_path / "product-b01.json")
    assert packet["dispatch"]["run_id"] == inputs["run_id"]
    assert (
        packet["dispatch"]["observation_ref"] == inputs["deployment"]["observation_ref"]
    )
    assert (
        packet["cases"]["api_recovery_cleanup"]["attempts"][0]["result"]
        == "interrupted"
    )
    assert packet["surfaces"]["api"]["artifact_ref"] == str(reports[0]["api"])
    assert (
        packet["surfaces"]["cli"]["cli_checksum"]
        == inputs["identities"]["cli_checksum"]
    )
    assert json.loads((tmp_path / "product-b01.json").read_text()) == packet


def test_v03_writer_with_controlled_private_retention_feeds_packet(tmp_path, reports):
    from tests.e2e.cli_uplift import report
    from tests.e2e.cli_uplift import product_cli_handoff, statestore
    from tests.e2e.cli_uplift import cases
    from tests.unit.test_cli_uplift import FakeS3
    from tests.e2e.cli_uplift.cases import PASSED
    from tests.unit.test_product_profile_cli import product_report_fixture

    document, _, attempts = product_report_fixture()
    run_id = "product-12345-1"
    reports[1]["dispatch"]["run_id"] = run_id
    reports[1]["api"]["run_id"] = run_id
    reports[1]["api"]["product"]["run_id"] = run_id
    document["product_run_id"] = run_id
    document["cases"].extend(
        [
            {
                "id": case_id, "status": PASSED, "owner": cases.BY_ID[case_id].owner,
                "suite": cases.BY_ID[case_id].suite,
                "summary": cases.BY_ID[case_id].summary,
                "tags": report.cli_tags(case_id), "detail": {},
            }
            for case_id in ("PR03-C02", "PR03-C03")
        ]
    )
    attempts[0]["cli_events"] *= 6
    denial = {
        **attempts[0],
        "case_id": "PR03-C02",
        "denials": [{"exit_code": 4}] * 3,
        "retry": {"replay_exit_code": 0},
    }
    recovery = {
        "case_id": "PR03-C03",
        "status": "passed",
        "absence_verified": True,
        "owned_product": {"product_id": "owned-product", "project_id": "owned-project"},
        "cleanup_results": [{"kind": "product_fixture", "status": "deleted"}],
    }
    private = report.product_cli_report(document, [*attempts, denial, recovery])
    assert private["status"] == "passed"
    document.pop("product_run_id")
    _, matrix, _ = product_report_fixture()
    paths = report.write(
        tmp_path / "v03", document, matrix, document["evaluation_id"],
        product_cli_attempts=[*attempts, denial, recovery], product_run_id=run_id,
    )
    store = statestore.S3StateStore(FakeS3(), "private-evaluator-state")
    private_path = paths["product_cli_private"]
    product_cli_handoff.retain(
        store, run_id, private_path, private["source_revision"], private["workflow_revision"]
    )
    dispatch_path = tmp_path / "dispatch-v03.json"
    dispatch_path.write_text(json.dumps(reports[1]["dispatch"]))
    loaded_path = tmp_path / "loaded-private.json"
    product_cli_handoff.load(store, dispatch_path, loaded_path)
    private = json.loads(loaded_path.read_text())
    digest = private["api_image_digest"]
    checksum = private["cli_manifest_sha256"]
    reports[1]["api"]["inventory"]["digest"] = digest
    reports[1]["api"]["inventory"]["pods"][0]["digest"] = digest
    reports[1]["api"]["native"]["tick_digest"] = digest
    reports[1]["release"]["identities"].update(
        api_image_digest=digest, cli_checksum=checksum
    )
    observed = reports[1]["release"]["deployment"]["observed"]
    observed.update(api_image_digest=digest, cli_checksum=checksum)
    observed["serving_pods"][0]["api_image_digest"] = digest
    reports[1]["cli"] = private
    inputs, packet = produce_and_publish(tmp_path, reports)
    assert packet["status"] == "pass"
    assert inputs["surfaces"]["cli"]["artifact_ref"] == private["artifact_ref"]
    assert inputs["surfaces"]["cli"]["stdout_ref"].startswith(private["artifact_ref"])
    assert "private-fixture-id" not in str(packet)


@pytest.mark.parametrize(
    "source,field,value",
    [
        ("dispatch", "status", "incomplete"),
        ("api", "run_id", "other-run"),
        ("api", "source_revision", "f" * 40),
        ("api", "observation_ref", "other-observation"),
        ("release", "plan_revision", None),
        ("cli", "workflow_run_id", "other-run"),
        ("cli", "status", "incomplete"),
    ],
)
def test_mismatched_or_incomplete_inputs_refuse(
    tmp_path, reports, source, field, value
):
    reports[1][source][field] = value
    _, packet = produce_and_publish(tmp_path, reports)
    assert packet["status"] == "incomplete" and packet["issues"]


@pytest.mark.parametrize(
    "change",
    [
        lambda cli: cli.update(workflow_run_id="other-run"),
        lambda cli: cli.pop("artifact_ref"),
        lambda cli: cli.update(artifact_ref="/tmp/unretained-cli-report.json"),
        lambda cli: cli.update(cli_manifest_sha256="f" * 64),
        lambda cli: cli.update(api_image_digest="sha256:" + "f" * 64),
        lambda cli: cli.update(cleanup="failed"),
        lambda cli: cli["cases"].pop(),
        lambda cli: cli["attempts"].pop(),
        lambda cli: cli["attempts"].append({"case_id": "PR03-C01", "status": "failed"}),
        lambda cli: cli["attempts"][0]["cli_events"][0].update(exit_code=1),
        lambda cli: cli["attempts"][0]["cli_events"][0].update(
            argv=["adp", "product", "create"]
        ),
        lambda cli: cli.update(surface={"status": "pass"}, status="incomplete"),
    ],
)
def test_private_v03_proof_is_required_before_cli_surface_passes(
    tmp_path, reports, change
):
    change(reports[1]["cli"])
    inputs, packet = produce_and_publish(tmp_path, reports)
    assert "cli" not in inputs["surfaces"]
    assert packet["status"] == "incomplete"
    assert any("installed CLI report" in issue for issue in inputs["producer_issues"])


@pytest.mark.parametrize(
    "tamper",
    [
        lambda reports: reports["api"]["native"].update(tick_verified=False),
        lambda reports: reports["api"]["inventory"]["pods"][0].update(
            uid="replaced-pod"
        ),
        lambda reports: reports["release"]["identities"].update(
            schema_head="stale-head"
        ),
        lambda reports: reports["release"]["deployment"]["observed"]["serving_pods"][
            0
        ].update(pod_ref="other-pod"),
        lambda reports: reports["cli"].update(cli_manifest_sha256="f" * 64),
    ],
)
def test_stale_native_deployment_or_installed_cli_is_incomplete(
    tmp_path, reports, tamper
):
    tamper(reports[1])
    _, packet = produce_and_publish(tmp_path, reports)
    assert packet["status"] == "incomplete" and packet["issues"]


def test_nested_reports_do_not_publish_unrelated_private_fields(tmp_path, reports):
    reports[1]["release"]["identities"]["actor_token"] = "private-actor-secret"
    reports[1]["release"]["deployment"]["observed"]["actor_token"] = (
        "private-actor-secret"
    )
    reports[1]["cli"]["attempts"][0]["cli_events"][0]["output"]["actor_token"] = (
        "private-actor-secret"
    )
    reports[1]["api"]["product"]["actor_token"] = "private-actor-secret"
    inputs, packet = produce_and_publish(tmp_path, reports)
    assert packet["status"] == "pass"
    assert "private-actor-secret" not in str(inputs)
    assert "private-actor-secret" not in str(packet)


def test_malformed_native_proof_is_incomplete_not_a_producer_crash(tmp_path, reports):
    reports[1]["api"]["native"]["database_heads"] = [{"not": "a-head"}]
    _, packet = produce_and_publish(tmp_path, reports)
    assert packet["status"] == "incomplete"


def test_cli_entrypoint_writes_inputs_for_publisher(tmp_path, reports):
    paths, documents = reports
    for key, path in paths.items():
        path.write_text(json.dumps(documents[key]))
    inputs = tmp_path / "product-b01-inputs.json"
    packet = tmp_path / "product-b01.json"
    assert (
        product_inputs.main(
            [
                "--dispatch-report",
                str(paths["dispatch"]),
                "--api-evidence",
                str(paths["api"]),
                "--release-report",
                str(paths["release"]),
                "--cli-report",
                str(paths["cli"]),
                "--output",
                str(inputs),
                "--packet-path",
                str(packet),
            ]
        )
        == 0
    )
    assert json.loads(inputs.read_text())["report_artifact"] == str(packet)
    assert (
        publish(
            inputs,
            paths["dispatch"],
            packet,
            selection=",".join(SCENARIOS),
            source_revision=documents["dispatch"]["expected_revision"],
            workflow_revision=documents["dispatch"]["workflow_revision"],
        )["status"]
        == "pass"
    )


def test_absent_independent_release_or_cli_never_passes(tmp_path, reports):
    reports[1]["release"] = None
    reports[1]["cli"] = None
    inputs, packet = produce_and_publish(tmp_path, reports)
    assert inputs["deployment"] == {} and "cli" not in inputs["surfaces"]
    assert packet["status"] == "incomplete"
    assert (
        "independent deployment receipt is missing or unreadable"
        in inputs["producer_issues"]
    )
    assert "installed CLI report is missing or unreadable" in inputs["producer_issues"]


def test_packet_shaped_cli_claim_does_not_replace_private_v03_receipt(
    tmp_path, reports
):
    reports[1]["cli"] = {
        "run_id": reports[1]["dispatch"]["run_id"],
        "source_revision": reports[1]["dispatch"]["expected_revision"],
        "surface": {
            "status": "pass",
            "cli_checksum": reports[1]["release"]["identities"]["cli_checksum"],
        },
    }
    inputs, packet = produce_and_publish(tmp_path, reports)
    assert "cli" not in inputs["surfaces"]
    assert packet["status"] == "incomplete"


def test_workflow_produces_inputs_from_same_api_report_and_uploads_packet():
    workflow = Path(".github/workflows/gateway-live-tests.yml").read_text()
    assert "--api-evidence test-results/product-v01-evidence.json" in workflow
    assert '--cli-report "$RUNNER_TEMP/product-profile-cli.private.json"' in workflow
    assert "python -m tests.e2e.product_onboarding.product_inputs" in workflow
    assert "--packet-path test-results/product-b01.json" in workflow
    assert workflow.index("Assemble selected B01 Product inputs") < workflow.index(
        "Publish selected B01 Product packet"
    )
