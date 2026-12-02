"""Pricing-only evidence cannot excuse another failed release prerequisite."""

from copy import deepcopy
import io
import json
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
import zipfile

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
r = runpy.run_path(str(ROOT / "modules/gateway/scripts/gateway-pricing-recovery.py"))


def fixtures():
    gateway = {
        "run_id": 200,
        "attempt": 1,
        "source_revision": "a" * 40,
        "image": "image@sha256:digest",
    }
    ref = {"run_id": 300, "attempt": 1, "workflow_revision": "b" * 40}
    jobs = [{"id": 9, "name": "Verify and activate daily pricing", "conclusion": "failure"}] + [
        {"id": i, "name": name, "conclusion": "success"}
        for i, name in enumerate(
            [
                "Build and Deploy Backend",
                "Run Pending Migrations / migrate",
                "Post-deploy Smoke Test / Post-deploy smoke (real token)",
            ]
        )
    ]
    api = {
        "actions/runs/200": {
            "path": ".github/workflows/gateway-deploy.yml",
            "head_branch": "main",
            "head_sha": "a" * 40,
            "status": "completed",
            "conclusion": "failure",
            "run_attempt": 1,
        },
        "actions/runs/200/attempts/1/jobs?per_page=100": {"jobs": jobs, "total_count": len(jobs)},
        "actions/runs/300": {
            "path": r["WORKFLOW"],
            "head_branch": "main",
            "head_sha": "b" * 40,
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
        },
    }
    proof = {
        "schema_version": "gateway-pricing-recovery/v1",
        "status": "verified",
        "account_id": "account",
        "run_id": 300,
        "run_attempt": 1,
        "workflow_revision": "b" * 40,
        "original": {"run_id": 200, "attempt": 1, "failed_job_id": 9},
        "source_revision": "a" * 40,
        "image": gateway["image"],
        "schedule_enabled": True,
        "allow_partial_refresh": True,
        "refresh": {
            "status": "published",
            "partial": True,
            "fresh_variants": 1807,
            "retained_variants": 99,
            "failed_sources": [],
        },
    }
    return gateway, ref, api, proof


def test_recovery_retains_partial_status_and_original_failed_attempt():
    g, ref, api, proof = fixtures()
    before = deepcopy((api, proof))
    r["verify_recovery"](api.__getitem__, g, ref, proof, "account")
    assert (api, proof) == before


@pytest.mark.parametrize(
    "fault",
    [
        "other_failure",
        "skipped_build",
        "missing_jobs",
        "pending_original",
        "rerun_original",
        "wrong_source",
        "wrong_workflow",
        "failed_recovery",
        "rerun_recovery",
        "wrong_recovery_source",
    ],
)
def test_unfinished_or_different_releases_are_rejected(fault):
    g, ref, api, proof = fixtures()
    original, recovery = api["actions/runs/200"], api["actions/runs/300"]
    jobs = api["actions/runs/200/attempts/1/jobs?per_page=100"]
    if fault == "other_failure":
        jobs["jobs"][1]["conclusion"] = "failure"
    if fault == "skipped_build":
        jobs["jobs"][1]["conclusion"] = "skipped"
    if fault == "missing_jobs":
        jobs["total_count"] += 1
    if fault == "pending_original":
        original["status"] = "in_progress"
    if fault == "rerun_original":
        original["run_attempt"] = 2
    if fault == "wrong_source":
        original["head_sha"] = "c" * 40
    if fault == "wrong_workflow":
        recovery["path"] = ".github/workflows/other.yml"
    if fault == "failed_recovery":
        recovery["conclusion"] = "failure"
    if fault == "rerun_recovery":
        recovery["run_attempt"] = 2
    if fault == "wrong_recovery_source":
        recovery["head_sha"] = "c" * 40
    with pytest.raises(ValueError):
        r["verify_recovery"](api.__getitem__, g, ref, proof, "account")


@pytest.mark.parametrize(
    "field,value",
    [
        ("account_id", "other"),
        ("image", "other"),
        ("schedule_enabled", False),
        ("allow_partial_refresh", False),
        ("source_revision", "c" * 40),
        ("status", "failed"),
    ],
)
def test_receipt_must_prove_this_release(field, value):
    g, ref, api, proof = fixtures()
    proof[field] = value
    with pytest.raises(ValueError):
        r["verify_recovery"](api.__getitem__, g, ref, proof, "account")


@pytest.mark.parametrize(
    "field,value", [("status", "failed"), ("fresh_variants", 0), ("failed_sources", ["source"])]
)
def test_partial_recovery_preserves_freshness_and_transport_gates(field, value):
    g, ref, api, proof = fixtures()
    proof["refresh"][field] = value
    with pytest.raises(ValueError):
        r["verify_recovery"](api.__getitem__, g, ref, proof, "account")


@pytest.mark.parametrize(
    "name", ["pricing-recovery.json", "../pricing-recovery.json", "unexpected.json"]
)
def test_signed_archive_member_is_bounded_and_never_extracted(name):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as packed:
        packed.writestr(name, json.dumps({"status": "verified"}))
    if name == "pricing-recovery.json":
        assert r["decode_receipt"](data.getvalue()) == {"status": "verified"}
    else:
        with pytest.raises(ValueError):
            r["decode_receipt"](data.getvalue())


def test_workflow_keeps_default_strict_and_uses_canonical_finalization_only():
    workflow = yaml.safe_load((ROOT / r["WORKFLOW"]).read_text())
    trigger = workflow.get("on", workflow.get(True))
    assert trigger["workflow_dispatch"]["inputs"]["allow_partial_refresh"]["default"] is False
    job = workflow["jobs"]["recover"]
    assert "github.run_attempt == 1" in job["if"]
    assert workflow["concurrency"]["group"] == "gateway-release-${{ inputs.environment }}"
    assert job["environment"] == "adp-gateway-deploy-${{ inputs.environment }}"
    assert not any("deploy-all" in s.get("run", "") for s in job["steps"])
    source = (ROOT / "modules/gateway/scripts/gateway-pricing-recovery.py").read_text()
    assert '"--allow-partial-refresh"' in source and '"finalize"' in source
    assert '"--allow-known-claude-gap"' not in source


@pytest.mark.parametrize("partial,failed", [(False, False), (True, False), (True, True)])
def test_real_entrypoint_runs_canonical_verifier_once_and_only_attests_success(
    monkeypatch, tmp_path, partial, failed
):
    import boto3

    monkeypatch.syspath_prepend(str(ROOT / "modules/gateway"))
    from deployment_evidence.store import EvidenceStore

    g, ref, api, _ = fixtures()
    env = {
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_REPOSITORY": "example/repo",
        "AWS_REGION": "us-east-1",
        "ACCOUNT_ID": "account",
        "ENVIRONMENT": "dev",
        "GITHUB_REPOSITORY_ID": "12",
        "GITHUB_RUN_ID": "300",
        "ADP_WORKFLOW_REVISION": "b" * 40,
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    proof = tmp_path / "pricing-recovery.json"
    argv = [
        "recover",
        "--release-run",
        "200",
        "--release-source",
        g["source_revision"],
        "--release-directory",
        str(tmp_path),
        "--review-reference",
        "review",
        "--proof",
        str(proof),
    ]
    if partial:
        argv.append("--allow-partial-refresh")
    monkeypatch.setattr(sys, "argv", argv)
    calls = []

    def client(name):
        if name == "sts":
            return SimpleNamespace(get_caller_identity=lambda: {"Account": "account"})
        if name == "events":
            return SimpleNamespace(describe_rule=lambda **kw: {"State": "ENABLED"})
        return object()

    monkeypatch.setattr(boto3, "Session", lambda **kw: SimpleNamespace(client=client))
    monkeypatch.setattr(
        EvidenceStore,
        "read",
        lambda self, **kw: (
            json.dumps(
                {"source_revision": g["source_revision"], "image_digest": "sha256:" + "d" * 64}
            ).encode(),
            "signed-hash",
            "s3://receipt",
        ),
    )

    def output(args, **kwargs):
        if args[0] == "git":
            return g["source_revision"] + "\n"
        return json.dumps(api[args[-1].removeprefix("repos/example/repo/")])

    monkeypatch.setattr(r["subprocess"], "check_output", output)

    def execute(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(
            returncode=int(failed),
            stderr="",
            stdout=json.dumps(
                {
                    "immediate_refresh": {
                        "status": "published",
                        "partial": partial,
                        "fresh_variants": 100,
                        "failed_sources": [],
                    }
                }
            )
            + "\n",
        )

    monkeypatch.setattr(r["subprocess"], "run", execute)
    if failed:
        with pytest.raises(ValueError, match="Canonical pricing finalization failed"):
            r["main"]()
        assert not proof.exists()
    else:
        r["main"]()
        receipt = json.loads(proof.read_text())
        assert (
            receipt["allow_partial_refresh"] is partial and receipt["refresh"]["partial"] is partial
        )
        r["verify_recovery"](
            api.__getitem__, {**g, "image": receipt["image"]}, ref, receipt, "account"
        )
    assert proof.with_suffix(".log").exists()
    assert len(calls) == 1 and calls[0][2] == "finalize"
    assert calls[0][1] == str(tmp_path / "modules/gateway/scripts/pricing-rollout.py")
    assert ("--allow-partial-refresh" in calls[0]) is partial
    assert "--allow-known-claude-gap" not in calls[0]
