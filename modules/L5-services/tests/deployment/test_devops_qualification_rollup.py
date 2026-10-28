"""Offline checks for the DA19 delivery-evidence/v2 rollup; not live acceptance."""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[4]
SCRIPT = ROOT / "modules/L5-services/scripts/qualification_devops.py"
ENTRYPOINT = SCRIPT.with_name("qualification-rollup.py")
PLAN = ROOT / "docs/l5-services/devopsagnent/delivery-plan.json"
RUN_ID = "da19-qualification-run-0001"
DEPLOYMENT = "l5-devops-deployment-0001"
SOURCE_SHA = "a" * 40
DEPLOYED_AT = "2026-10-28T00:00:00+00:00"
OBSERVED_AT = "2026-10-28T01:00:00+00:00"


def rollup():
    specification = importlib.util.spec_from_file_location("qualification_rollup", SCRIPT)
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def module():
    return rollup()


@pytest.fixture(scope="module")
def contract(module):
    return module.accepted_contract()


def artifacts():
    return {name: hashlib.sha256(name.encode()).hexdigest() for name in
            ("api", "ui", "cli", "mcp", "worker")}


def release():
    return {"source_sha": SOURCE_SHA, "deployment_id": DEPLOYMENT,
            "deployed_at": DEPLOYED_AT, "artifacts": artifacts()}


def common(name):
    return {"selector": name, "status": "passed", "run_id": RUN_ID,
            "evidence_ref": f"devops-{RUN_ID}-{name}.json",
            "evidence_sha256": hashlib.sha256(name.encode()).hexdigest(),
            "observed_at": OBSERVED_AT, "readback_refs": [f"{name}-readback-1"],
            "artifacts": artifacts(), "deployment_id": DEPLOYMENT}


def native(name, count=2):
    return [{"capability": f"{name}-capability-{index}", "status": "completed",
             "native_id": f"{name}-native-{index}",
             "readback_ref": f"{name}-native-readback-{index}"} for index in range(count)]


CLEANUP = {"status": "confirmed", "owned_absent": True, "retained_unchanged": True}


def summaries(pairs, epic):
    journeys = common("journeys") | {"native_results": native("journeys", 4)}
    recovery = common("recovery") | {
        "users": ["operator-one-session", "operator-two-session"],
        "denied_provider_calls": 6, "cleanup": CLEANUP}
    context = common("context") | {
        "native_results": native("context", 1),
        "reuse": {"result_ref": "later-result", "publication_ref": "later-publication",
                  "source_ref": "later-source", "later_decision_ref": "later-decision",
                  "denial_ref": "later-denial"}}
    portability = common("portability") | {
        "native_results": native("portability", 2),
        "cross_account_role": "arn:aws:iam::222222222222:role/selected-cross-account",
        "retained_unchanged": True,
        "projects": [
            {"product": "product-alpha", "project": "project-alpha",
             "repository": "repository-alpha", "team": "team-alpha", "policy": "policy-alpha",
             "environment": "environment-alpha", "source_sha": "b" * 40, "workload": "lambda",
             "account": "222222222222"},
            {"product": "product-beta", "project": "project-beta",
             "repository": "repository-beta", "team": "team-beta", "policy": "policy-beta",
             "environment": "environment-beta", "source_sha": "c" * 40, "workload": "eks",
             "account": "333333333333"},
        ]}
    acceptance = common("acceptance") | {
        "epic_criteria": list(epic),
        "cleanup": CLEANUP,
        "live_checks": {
            name: {"status": "passed", "readback_ref": f"{name}-readback",
                   "source_sha": SOURCE_SHA, "deployment_id": DEPLOYMENT,
                   "observed_at": OBSERVED_AT}
            for name in ("sso-gateway-only-ingress", "sso-denial-before-federation")},
        "cases": [
            {"story": story, "acceptance": acceptance_id, "scenario": scenario,
             "status": "passed", "native_id": f"native-{index}",
             "scope": f"scope-{index}", "readback_ref": f"case-readback-{index}",
             "readback_sha256": hashlib.sha256(f"case-{index}".encode()).hexdigest()}
            for index, (story, acceptance_id, scenario) in enumerate(pairs)],
    }
    return {"journeys": journeys, "recovery": recovery, "context": context,
            "portability": portability, "acceptance": acceptance}


def write(tmp_path, documents, release_document=None):
    evidence = tmp_path / "private-evidence"
    evidence.mkdir(exist_ok=True)
    for name, document in documents.items():
        (evidence / f"{name}.json").write_text(json.dumps(document))
    identity = tmp_path / "release.json"
    identity.write_text(json.dumps(release() if release_document is None else release_document))
    return identity, evidence


def run(module, tmp_path, documents, release_document=None, report_only=True):
    identity, evidence = write(tmp_path, documents, release_document)
    output = tmp_path / "qualification.json"
    arguments = ["--release", str(identity), "--evidence", str(evidence), "--output", str(output)]
    if report_only:
        arguments.append("--report-only")
    code = module.main(arguments)
    return code, json.loads(output.read_text())


def test_accepted_contract_is_the_exact_published_r3_set(module, contract):
    pairs, epic = contract
    plan = json.loads(PLAN.read_text())
    assert plan["requirements_revision"] == module.REVISION
    assert len(pairs) == 63
    assert len(epic) == 10
    assert len(set(pairs)) == len(pairs)


@pytest.mark.parametrize("selection", [[], ["--service", "devops"]])
def test_shared_entrypoint_preserves_devops_contract(contract, tmp_path, selection):
    identity, evidence = write(tmp_path, summaries(*contract))
    output = tmp_path / "qualification.json"
    environment = {key: value for key, value in os.environ.items() if key != "L5_SERVICE"}
    result = subprocess.run(
        [sys.executable, str(ENTRYPOINT), *selection, "--release", str(identity),
         "--evidence", str(evidence), "--output", str(output)],
        env=environment, text=True, capture_output=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    document = json.loads(output.read_text())
    assert document["qualified"] is True
    assert document["evidence"] == "l5-devops-qualification"
    assert document["criteria"]["case_count"] == 63


def test_complete_private_readbacks_qualify_with_published_revisions(module, contract, tmp_path,
                                                                     monkeypatch):
    pairs, epic = contract
    monkeypatch.setenv("GITHUB_RUN_ID", "40700000001")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setenv("GITHUB_WORKFLOW", "L5 Security Artifact Release")
    monkeypatch.setenv("DEFINITION_SHA", "d" * 40)
    monkeypatch.setenv("TARGET_ENVIRONMENT", "adp-deploy-dev")
    code, document = run(module, tmp_path, summaries(pairs, epic), report_only=False)
    assert code == 0, document["blockers"]
    assert document["qualified"] is True and document["blockers"] == []
    assert document["schema"] == "delivery-evidence/v2"
    assert document["evidence"] == "l5-devops-qualification"
    assert document["run"]["job"] == "L5 release and live qualification"
    assert document["run"]["run_id"] == "40700000001"
    assert document["run"]["run_attempt"] == "1"
    assert document["revisions"] == {
        "source": SOURCE_SHA, "definition": "d" * 40,
        "runtime": {"deployment_id": DEPLOYMENT, "deployed_at": DEPLOYED_AT,
                    "artifacts": artifacts()}}
    assert document["criteria"]["cases"] == [list(pair) for pair in pairs]
    assert document["criteria"]["missing_cases"] == []
    assert len(document["criteria"]["case_evidence"]) == 63
    assert document["criteria"]["epic"] == list(epic)
    assert set(document["live_checks"]) == {"sso-gateway-only-ingress",
                                            "sso-denial-before-federation"}
    assert document["recovery"]["users"] == 2
    assert document["scope"]["project_count"] == 2
    assert document["scope"]["non_eks_workloads"] == 1
    assert len(document["native_results"]) == 7
    assert len(document["context_reuse"]) == 5
    assert document["cleanup"] == CLEANUP
    assert set(document["selectors"]) == set(module.SELECTORS)


def test_public_record_keeps_no_private_identity_or_address(module, contract, tmp_path):
    pairs, epic = contract
    _, document = run(module, tmp_path, summaries(pairs, epic))
    rendered = json.dumps(document)
    for secret in ("product-alpha", "project-beta", "team-alpha", "repository-beta",
                   "operator-one-session", "arn:aws:iam::222222222222:role/selected-cross-account",
                   "journeys-native-0", "case-readback-7", RUN_ID):
        assert secret not in rendered
    assert document["scope"]["cross_account_role"].startswith("sha256:")
    assert document["run"]["qualification_run_id"].startswith("sha256:")


def test_missing_selector_blocks_and_still_writes_the_record(module, contract, tmp_path):
    pairs, epic = contract
    documents = summaries(pairs, epic)
    del documents["portability"]
    code, document = run(module, tmp_path, documents, report_only=False)
    assert code == 1
    assert document["qualified"] is False
    assert "portability selector produced no run-bound summary" in document["blockers"]


@pytest.mark.parametrize("mutate,expected", [
    (lambda documents: documents["journeys"].update(status="passed", artifacts={}),
     "journeys selector observed different artifact digests than the release"),
    (lambda documents: documents["journeys"].update(deployment_id="other-deployment"),
     "journeys selector observed another deployment"),
    (lambda documents: documents["journeys"].update(readback_refs=[]),
     "journeys selector cites no independent readback"),
    (lambda documents: documents["journeys"].update(evidence_sha256="not-a-digest"),
     "journeys selector summary lacks a private evidence digest reference"),
    (lambda documents: documents["journeys"].update(observed_at="2026-10-27T00:00:00+00:00"),
     "journeys selector observation is missing, naive or older than the release"),
    (lambda documents: documents["journeys"].update(native_results=[]),
     "journeys selector reported no completed native provider results"),
    (lambda documents: documents["recovery"].update(users=["only-one-session"]),
     "two real authorized users are required for recovery qualification"),
    (lambda documents: documents["recovery"].update(denied_provider_calls=0),
     "denied launches before provider federation were not observed"),
    (lambda documents: documents["recovery"].update(cleanup={"status": "assumed"}),
     "recovery cleanup of owned POC routes was not independently confirmed"),
    (lambda documents: documents["context"].update(reuse={"result_ref": "later-result"}),
     "later Context reuse needs independent result, publication, source, "
     "later-decision and denial readbacks"),
    (lambda documents: documents["portability"].update(
        projects=documents["portability"]["projects"][:1]),
     "exactly two selected non-ADP projects are required"),
    (lambda documents: documents["portability"].update(cross_account_role=""),
     "the selected cross-account resource role is missing"),
    (lambda documents: documents["portability"].update(retained_unchanged=False),
     "retained assets were not confirmed unchanged"),
    (lambda documents: documents["acceptance"].update(live_checks={}),
     "both R3 gateway-only SSO live checks are required"),
    (lambda documents: documents["acceptance"].update(cleanup=None),
     "owned cleanup was not independently confirmed"),
    (lambda documents: documents["acceptance"].update(epic_criteria=["EC-01"]),
     "the ten epic criteria need independent current observations"),
])
def test_success_booleans_alone_cannot_qualify(module, contract, tmp_path, mutate, expected):
    pairs, epic = contract
    documents = summaries(pairs, epic)
    mutate(documents)
    code, document = run(module, tmp_path, documents, report_only=False)
    assert code == 1 and document["qualified"] is False
    assert expected in document["blockers"]


def test_both_selected_projects_must_be_distinct_and_not_adp(module, contract, tmp_path):
    pairs, epic = contract
    documents = summaries(pairs, epic)
    documents["portability"]["projects"][1]["product"] = "adp"
    documents["portability"]["projects"][1]["team"] = "team-alpha"
    _, document = run(module, tmp_path, documents)
    assert "the two selected projects need distinct non-ADP product values" in document["blockers"]
    assert "the two selected projects need distinct non-ADP team values" in document["blockers"]


def test_incomplete_cases_report_the_exact_missing_pairs(module, contract, tmp_path):
    pairs, epic = contract
    documents = summaries(pairs, epic)
    documents["acceptance"]["cases"] = documents["acceptance"]["cases"][:60]
    _, document = run(module, tmp_path, documents)
    assert "3 of 63 AC/SCN pairs have no passing native evidence" in document["blockers"]
    assert document["criteria"]["missing_cases"] == [list(pair) for pair in pairs[60:]]


def test_duplicated_case_readback_digests_are_rejected(module, contract, tmp_path):
    pairs, epic = contract
    documents = summaries(pairs, epic)
    shared = documents["acceptance"]["cases"][0]["readback_sha256"]
    for case in documents["acceptance"]["cases"]:
        case["readback_sha256"] = shared
    _, document = run(module, tmp_path, documents)
    assert "AC/SCN evidence reuses the same readback digest" in document["blockers"]


def test_release_identity_must_pin_every_artifact_digest(module, contract, tmp_path):
    pairs, epic = contract
    incomplete = release()
    incomplete["artifacts"].pop("ui")
    _, document = run(module, tmp_path, summaries(pairs, epic), release_document=incomplete)
    assert any("all five artifact digests" in blocker for blocker in document["blockers"])


def test_private_selector_file_names_are_accepted(module, contract, tmp_path):
    pairs, epic = contract
    documents = summaries(pairs, epic)
    identity, evidence = write(tmp_path, documents)
    for name in module.SELECTORS:
        source = evidence / f"{name}.json"
        source.rename(evidence / f"devops-{RUN_ID}-{name}.json")
    output = tmp_path / "named.json"
    code = module.main(["--release", str(identity), "--evidence", str(evidence),
                        "--output", str(output)])
    assert code == 0
    assert json.loads(output.read_text())["qualified"] is True
