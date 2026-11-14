"""Catalog evidence cannot certify the broader Product onboarding inventory."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tests.e2e.product_onboarding import product_catalog_standalone as catalog
from tests.e2e.product_onboarding import product_completion_attempt as attempt_module
from tests.e2e.product_onboarding.product_completion_regression import required_checks
from tests.e2e.product_onboarding.test_product_completion_attempt import attempt as attempt_fixture

attempt = attempt_fixture


@pytest.fixture
def catalog_attempt(attempt, monkeypatch):
    attempt["cases"].clear()
    attempt["cases"].update(catalog.cases())
    environment = attempt["environment"]
    environment.update({
        "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_WORKFLOW_REF": f"aws-e/adp/.github/workflows/{catalog.WORKFLOW}.yml@refs/heads/main",
        "GITHUB_SHA": "b" * 40, "GITHUB_WORKFLOW_SHA": "b" * 40, "EXPECTED_SOURCE_REVISION": "b" * 40,
    })
    path = attempt["root"] / "required-checks.json"
    selection = json.loads(path.read_text())
    path.write_text(json.dumps({**selection, "mode": "standalone", "scope": catalog.SCOPE,
                               "required_checks": catalog.CHECK_IDS}))

    def run(selected, *, evidence_root, execute, namespace_prefix):
        assert selected == attempt["cases"] and execute is None
        return attempt_module.run_inventory(evidence_root, namespace_prefix=namespace_prefix)

    monkeypatch.setattr(catalog, "run_catalog_suite", run)
    return attempt


def test_catalog_retains_all_original_selectors_and_full_inventory_is_separate():
    selected = catalog.cases()
    assert tuple(selected) == catalog.CASE_IDS
    assert sum(len(spec.producers) for spec in selected.values()) == 4
    assert any("test_product_catalog.py::test_catalog_membership" in selector
               for spec in selected.values() for selector in spec.producers)
    assert set(catalog.CHECK_IDS) < set(required_checks())


def test_full_product_publisher_rejects_catalog_checks(catalog_attempt, monkeypatch):
    monkeypatch.setattr(attempt_module, "execute_attempt", lambda *_: [{"id": key} for key in catalog.CHECK_IDS])
    environment = {**catalog_attempt["environment"],
                   "GITHUB_WORKFLOW_REF": "aws-e/adp/.github/workflows/product-profile-regression-standalone.yml@refs/heads/main"}
    with pytest.raises(ValueError, match="missing or unexpected checks"):
        attempt_module.publish_standalone(catalog_attempt["root"], environment)
    assert not (catalog_attempt["root"] / "standalone-results.json").exists()


def test_selection_retains_manifest_digest_and_only_catalog_acceptance(catalog_attempt):
    root = catalog_attempt["root"]
    path = root / "required-checks.json"
    prior = json.loads(path.read_text())
    path.unlink()
    environment = {**catalog_attempt["environment"], "PRODUCT_RELEASE_ID": prior["release_id"],
                   "PRODUCT_RELEASE_MANIFEST_SHA256": prior["manifest_sha256"]}
    selected = json.loads(Path(catalog.select(root, environment)).read_text())
    assert selected["required_checks"] == list(catalog.CHECK_IDS)
    assert selected["scope"] == catalog.SCOPE and selected["mode"] == "standalone"
    assert selected["manifest_sha256"] == prior["manifest_sha256"]


@pytest.mark.parametrize("changed", [{"scope": "product-profile"}, {"mode": "engine"},
                                    {"required_checks": list(catalog.CHECK_IDS[:-1])}])
def test_catalog_rejects_a_different_selection_before_fixtures(catalog_attempt, changed):
    path = catalog_attempt["root"] / "required-checks.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **changed}))
    with pytest.raises(ValueError, match="scoped check selection"):
        catalog.publish(catalog_attempt["root"], catalog_attempt["environment"])
    assert catalog_attempt["calls"] == []


def test_catalog_runs_two_fresh_passes_and_labels_every_receipt(catalog_attempt):
    root = catalog_attempt["root"]
    result = json.loads(Path(catalog.publish(root, catalog_attempt["environment"])).read_text())
    assert result["scope"] == catalog.SCOPE and result["issue_numbers"] == [8273]
    assert result["broader_product_profile_complete"] is False
    assert {item["id"] for item in result["checks"]} == set(catalog.CHECK_IDS)
    assert catalog_attempt["calls"] == ["pass-1", "pass-2"]
    assert not (root / "standalone-results.json").exists()
    for path in [root / "pass-1/result.json", root / "pass-2/result.json", root / "evidence-index.json"]:
        assert json.loads(path.read_text())["scope"] == catalog.SCOPE
    repeat = json.loads((root / "repeatability.json").read_text())
    first, second = repeat["actual"]["fresh_fixtures"]
    assert set(first["products"]).isdisjoint(second["products"])
    assert set(first["projects"]).isdisjoint(second["projects"])


@pytest.mark.parametrize("fault", ["skipped", "missing_case", "wrong_attempt", "cleanup_failure", "reused_fixture"])
def test_catalog_never_publishes_incomplete_acceptance(catalog_attempt, fault):
    def corrupt(root, results):
        first = next(iter(results.values()))[0]
        if fault == "skipped":
            first["status"] = "skipped"
        elif fault == "missing_case":
            results.pop(next(iter(results)))
        else:
            path = Path(first["cleanup_path"])
            receipt = json.loads(path.read_text())
            if fault == "wrong_attempt":
                receipt["run_id"] = "product-42-2"
            elif fault == "cleanup_failure":
                receipt["ownership_lock"]["released"] = False
            elif root.name == "pass-2":
                for item in receipt["cases"].values():
                    item["product_id"] = item["product_id"].replace("pass-2", "pass-1")
            path.write_text(json.dumps(receipt))
    catalog_attempt["fault"] = corrupt
    with pytest.raises(ValueError):
        catalog.publish(catalog_attempt["root"], catalog_attempt["environment"])
    assert not (catalog_attempt["root"] / "catalog-results.json").exists()


@pytest.mark.parametrize("changed", [
    {"GITHUB_EVENT_NAME": "pull_request"}, {"GITHUB_REF": "refs/heads/topic"},
    {"GITHUB_WORKFLOW_SHA": "c" * 40}, {"GITHUB_SHA": "c" * 40},
    {"GITHUB_WORKFLOW_REF": "aws-e/adp/.github/workflows/product-profile-regression-standalone.yml@refs/heads/main"},
    {"ADP_CORRELATION": "engine"}, {"ADP_SOURCE_REVISION": "a" * 40},
    {"ADP_DEFINITION_REVISION": "a" * 40}, {"ADP_CONTRACT_DIGEST": "a" * 64},
])
def test_catalog_refuses_wrong_authority_before_any_fixture(catalog_attempt, changed):
    with pytest.raises(ValueError):
        catalog.publish(catalog_attempt["root"], {**catalog_attempt["environment"], **changed})
    assert catalog_attempt["calls"] == []


@pytest.mark.parametrize("head,ancestor", [("c" * 40, 0), ("b" * 40, 1)])
def test_preflight_rejects_checkout_outside_reviewed_main(catalog_attempt, head, ancestor):
    with pytest.raises(ValueError):
        catalog.preflight(catalog_attempt["environment"], output=lambda *_a, **_kw: head,
                          run=lambda *_a, **_kw: SimpleNamespace(returncode=ancestor))


def test_workflow_uses_existing_release_lock_and_separate_catalog_artifact():
    path = Path(__file__).resolve().parents[3] / ".github/workflows/product-catalog-regression-standalone.yml"
    workflow = yaml.safe_load(path.read_text())
    assert set(workflow.get("on", workflow.get(True))) == {"workflow_dispatch"}
    assert workflow["concurrency"]["group"] == "gateway-release-dev"
    job = workflow["jobs"]["regression"]
    assert job["environment"] == "adp-gateway-deploy-dev"
    assert job["concurrency"]["group"] == "cli-live-eval-dev"
    assert job["env"]["ADP_RUNTIME_PROOF_INVOKE_URL"] == "${{ vars.PRODUCT_PROFILE_RUNTIME_PROOF_URL }}"
    steps = job["steps"]
    assert steps[0]["id"] == "live-browser-policy"
    preflight = next(i for i, step in enumerate(steps) if "product_catalog_standalone preflight" in step.get("run", ""))
    credentials = next(i for i, step in enumerate(steps) if step.get("uses") == "./.github/actions/trusted-deployment")
    assert preflight < credentials
    assert "product_completion_manifest" in path.read_text() and "product_completion_setup" in path.read_text()
    assert "workflow-artifact product-catalog-regression" in path.read_text()
    assert "workflow-artifact product-regression " not in path.read_text()
