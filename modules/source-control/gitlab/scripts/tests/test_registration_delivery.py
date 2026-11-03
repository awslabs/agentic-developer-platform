"""Synthetic receipt tests: never evidence of a real registration or CA probe."""
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("gitlab_delivery", ROOT / "delivery_evidence.py")
delivery = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(delivery)
from registration_delivery import EXPECTED, LIVE_CHECKS, verify


def sample(tmp_path):
    from test_delivery_evidence import inputs
    env, contract, identity, checkout = inputs()
    checks = sorted(set(contract.required_checks) | LIVE_CHECKS)
    contract = contract.model_copy(update={"required_checks": checks})
    env["ADP_DELIVERY_CONTRACT_JSON"] = contract.model_dump_json()
    env["ADP_CONTRACT_DIGEST"] = contract.digest
    receipt = {
        "schema_version": 1, "source_revision": checkout,
        "workflow_run_id": int(env["GITHUB_RUN_ID"]), "run_attempt": int(env["GITHUB_RUN_ATTEMPT"]),
        "account_id": identity["Account"], "region": env["AWS_REGION"],
        "correlation": env["ADP_CORRELATION"],
        "checks": {name: {"verdict": "pass", "observed": fields.copy(),
                          "evidence_ref": f"s3://private-evidence/runs/{env['GITHUB_RUN_ID']}/{name}?versionId=synthetic-{name}"}
                   for name, fields in EXPECTED.items()},
    }
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(receipt))
    path.chmod(0o600)
    env["ADP_REGISTRATION_RECEIPT"] = str(path)
    return env, contract, identity, checkout, receipt, path


def test_semantic_checks_use_private_versioned_refs_not_action_step_success(tmp_path):
    env, contract, identity, checkout, receipt, _ = sample(tmp_path)
    result = delivery.produce(env, identity, checkout)
    assert {check.id for check in result.checks} == set(contract.required_checks)
    assert {check.evidence_ref for check in result.checks if check.id in LIVE_CHECKS} == {
        item["evidence_ref"] for item in receipt["checks"].values()}


@pytest.mark.parametrize("change", ["missing", "unsafe", "different_run", "wrong_account", "missing_check",
                                    "failed", "setup_only", "fake_url", "stale_rotation", "wrong_group",
                                    "denial_not_observed", "duplicate_ref"])
def test_refuses_missing_stale_or_nonsemantic_live_evidence(tmp_path, change):
    env, contract, identity, checkout, receipt, path = sample(tmp_path)
    if change == "missing":
        path.unlink()
    elif change == "unsafe":
        path.chmod(0o644)
    elif change == "different_run":
        receipt["workflow_run_id"] += 1
    elif change == "wrong_account":
        receipt["account_id"] = "999999999999"
    elif change == "missing_check":
        del receipt["checks"]["revocation"]
    elif change == "failed":
        receipt["checks"]["ca_trust"]["verdict"] = "failed"
    elif change == "setup_only":
        receipt["checks"]["ca_trust"]["observed"] = {"terraform_apply": "success"}
    elif change == "fake_url":
        receipt["checks"]["ca_trust"]["evidence_ref"] = "https://github.com/example/actions/runs/456#apply"
    elif change == "stale_rotation":
        receipt["checks"]["rotation"]["observed"]["old_token_after"] = "accepted"
    elif change == "wrong_group":
        receipt["checks"]["tenant_scope"]["observed"]["tenant_parent"] = 106
    elif change == "denial_not_observed":
        receipt["checks"]["token_scope"]["observed"]["manager_other_token_read"] = "not_checked"
    else:
        receipt["checks"]["rotation"]["evidence_ref"] = receipt["checks"]["revocation"]["evidence_ref"]
    if path.exists():
        path.write_text(json.dumps(receipt))
    with pytest.raises((ValueError, FileNotFoundError)):
        delivery.produce(env, identity, checkout)


def test_refuses_successful_setup_relabelled_as_six_live_checks(tmp_path):
    env, contract, identity, checkout, _, path = sample(tmp_path)
    path.unlink()
    env["ADP_DELIVERY_STEP_OUTCOMES"] = json.dumps(dict.fromkeys(contract.required_checks, "success"))
    with pytest.raises(ValueError):
        delivery.produce(env, identity, checkout)


def test_live_checks_must_be_complete_in_contract(tmp_path):
    env, contract, identity, checkout, _, _ = sample(tmp_path)
    reduced = contract.model_copy(update={"required_checks": [key for key in contract.required_checks if key != "revocation"]})
    env.update(ADP_DELIVERY_CONTRACT_JSON=reduced.model_dump_json(), ADP_CONTRACT_DIGEST=reduced.digest)
    with pytest.raises(ValueError):
        delivery.produce(env, identity, checkout)
