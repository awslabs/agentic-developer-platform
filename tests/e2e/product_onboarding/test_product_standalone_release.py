"""Standalone source and signed-release boundaries; no live acceptance claims."""

import hashlib
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock
import zipfile

import pytest
import yaml
from pathlib import Path

from tests.e2e.product_onboarding import product_standalone_release as standalone
from tests.e2e.product_onboarding.product_completion_manifest import download
from tests.e2e.product_onboarding.test_product_completion_release import attempt  # noqa: F401


def environment():
    return {
        "GITHUB_REPOSITORY": "aws-e/adp", "GITHUB_REPOSITORY_ID": "123",
        "GITHUB_REF": "refs/heads/main", "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_WORKFLOW_REF": "aws-e/adp/" + standalone.WORKFLOW + "@refs/heads/main",
        "GITHUB_SHA": "a" * 40, "GITHUB_WORKFLOW_SHA": "a" * 40,
        "EXPECTED_SOURCE_REVISION": "a" * 40, "ENVIRONMENT": "dev",
        "GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "2",
    }


@pytest.mark.parametrize("key,value", [
    ("GITHUB_REPOSITORY", "other/repo"), ("GITHUB_REF", "refs/heads/unreviewed"),
    ("GITHUB_EVENT_NAME", "pull_request"), ("GITHUB_WORKFLOW_SHA", "b" * 40),
    ("EXPECTED_SOURCE_REVISION", "b" * 40), ("GITHUB_RUN_ATTEMPT", "0"),
    ("ADP_CORRELATION", "orch:an-engine-run"), ("ADP_SOURCE_REVISION", "a" * 40),
    ("ENVIRONMENT", "prod"),
])
def test_standalone_refuses_changed_source_or_engine_claims(key, value):
    with pytest.raises(ValueError):
        standalone.identity({**environment(), key: value})


def test_source_preflight_checks_checkout_and_reviewed_history():
    run = Mock(return_value=SimpleNamespace(returncode=0))
    output = Mock(return_value="a" * 40 + "\n")
    selected = standalone.preflight(environment(), run=run, output=output)
    assert selected["origin"] == "standalone" and "correlation" not in selected
    run.assert_called_once_with(["git", "merge-base", "--is-ancestor", "a" * 40,
                                 "refs/remotes/origin/main"], check=False, capture_output=True, timeout=30)
    with pytest.raises(ValueError):
        standalone.preflight(environment(), run=run, output=Mock(return_value="b" * 40))
    with pytest.raises(ValueError):
        standalone.preflight(environment(), run=Mock(return_value=SimpleNamespace(returncode=1)), output=output)


@pytest.mark.parametrize("fault", [None, "digest", "fingerprint", "missing", "unverified"])
def test_standalone_publishes_only_matching_observed_components(attempt, monkeypatch, fault):  # noqa: F811
    root, receipt_path, receipts, _, write = attempt
    desired = json.loads((root / "desired.json").read_text())
    current = {}
    for name, row in receipts.items():
        row["action"] = "reused"
        current[name] = {"sha256": row["desired_sha256"], "fingerprint": row["source_fingerprint"],
                         "source_revision": row["observed_source_revision"], "verified": True,
                         "evidence_ref": row["evidence_ref"]}
    if fault == "digest":
        current["gateway-backend"]["sha256"] = "0" * 64
    elif fault == "fingerprint":
        current["gateway-backend"]["fingerprint"] = "0" * 64
    elif fault == "missing":
        current.pop("schema")
    elif fault == "unverified":
        receipts["gateway-backend"]["verified"] = False
    (root / "current.json").write_text(json.dumps(current))
    write()
    monkeypatch.setattr(standalone, "preflight", lambda env: standalone.identity(env))
    observer = Mock()
    if fault:
        with pytest.raises(ValueError):
            standalone.publish(root, environment(), observer=observer)
        assert not (root / "manifest.json").exists()
    else:
        release_id, digest = standalone.publish(root, environment(), observer=observer)
        assert release_id == "product-42-2"
        manifest = json.loads((root / "manifest.json").read_text())
        assert digest == hashlib.sha256((root / "manifest.json").read_bytes()).hexdigest()
        assert manifest["origin"] == "standalone" and "contract_digest" not in manifest
        assert manifest["components"]["gateway-frontend"]["observed_source_revision"] == "0" * 40
        assert set(manifest["components"]) == set(desired)
    observer.assert_called_once_with(root, {**environment(), "ADP_SOURCE_REVISION": "a" * 40})


@pytest.mark.parametrize("fault", [None, "event", "workflow", "source", "correlation", "digest", "attempt"])
def test_download_authenticates_standalone_archive_without_engine_context(tmp_path, fault):
    env = {**environment(), "PRODUCT_RELEASE_ID": "product-42-2", "ACCOUNT_ID": "123456789012",
           "PRODUCT_TARGET_REGION": "us-east-1"}
    manifest = {"schema_version": 1, **standalone.identity(env),
                "components": dict.fromkeys(("gateway-backend", "gateway-frontend", "schema", "installed-cli"), {"verified": True})}
    run = dict(id=42, run_attempt=2, status="completed", conclusion="success", event="workflow_dispatch",
               repository={"id": 123}, head_branch="main", head_sha="a" * 40, path=standalone.WORKFLOW)
    if fault == "event":
        run["event"] = "pull_request"
    elif fault == "workflow":
        run["path"] = ".github/workflows/unreviewed.yml"
    elif fault == "source":
        manifest["source_revision"] = "b" * 40
    elif fault == "correlation":
        manifest["correlation"] = "fake-engine"
    elif fault == "attempt":
        manifest["run_attempt"] = 1
    payload = json.dumps(manifest).encode()
    env["PRODUCT_RELEASE_MANIFEST_SHA256"] = "0" * 64 if fault == "digest" else hashlib.sha256(payload).hexdigest()
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as file:
        file.writestr("manifest.json", payload)
    store = SimpleNamespace(read=Mock(side_effect=AssertionError("No engine context for standalone")),
                            read_archive=Mock(return_value=(archive.getvalue(), "digest", "verified-reference")))
    destination = tmp_path / "manifest.json"
    if fault:
        with pytest.raises(ValueError):
            download(env, destination, store=store, github=Mock(return_value=run))
        assert not destination.exists()
    else:
        assert download(env, destination, store=store, github=Mock(return_value=run)) == manifest
        assert store.read_archive.call_args.kwargs["workflow_path"] == standalone.WORKFLOW
        assert store.read_archive.call_args.kwargs["source_revision"] == "a" * 40


def test_new_workflow_serializes_with_gateway_changes_and_verifies_before_credentials():
    root = Path(__file__).resolve().parents[3]
    workflow = yaml.safe_load((root / standalone.WORKFLOW).read_text())
    assert workflow["concurrency"]["group"] == "gateway-release-dev"
    assert workflow["concurrency"]["cancel-in-progress"] is False
    job = workflow["jobs"]["observe"]
    assert job["environment"] == "adp-gateway-deploy-dev"
    steps = job["steps"]
    preflight = next(i for i, step in enumerate(steps) if "product_standalone_release preflight" in step.get("run", ""))
    credentials = next(i for i, step in enumerate(steps) if step.get("uses") == "./.github/actions/trusted-deployment")
    assert preflight < credentials
    assert steps[0]["with"]["ref"] == "${{ github.sha }}"
    assert job["env"]["EXPECTED_SOURCE_REVISION"] == "${{ github.sha }}"


def test_engine_cannot_use_a_standalone_release_manifest(tmp_path, monkeypatch):
    from tests.e2e.product_onboarding import product_completion_regression as regression

    output = tmp_path / "selected.json"
    monkeypatch.setattr("sys.argv", ["select", "engine", "--authorization", str(tmp_path / "authorization"),
                                    "--manifest", str(tmp_path / "manifest"), "--release-id", "product-42-2",
                                    "--manifest-sha256", "a" * 64, "--output", str(output)])
    monkeypatch.setattr(regression, "guard_engine", lambda *_: None)
    monkeypatch.setattr(regression, "select_manifest", lambda *_, **__: {"origin": "standalone"})
    with pytest.raises(ValueError, match="cannot replace an engine release"):
        regression.main()
    assert not output.exists()
