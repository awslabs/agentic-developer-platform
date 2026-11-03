"""Private fixture bundle is immutable, scoped, and never a substitute for live readback."""

import argparse
import hashlib
import io
import importlib.util
import json
import tarfile
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[1] / "qualification_bundle.py"
SPEC = importlib.util.spec_from_file_location("qualification_bundle", MODULE)
bundle = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bundle)


def inputs(tmp_path, *, extra=None):
    source = "a" * 40
    run_id = "00000000-0000-4000-8000-000000000001"
    account = "123456789012"
    role = f"arn:aws:iam::{account}:role/adp-example-trusted-deployment"
    settings = {"region": "us-east-1", "expected_role_arn": role, "gitlab_url": "https://gitlab.example",
                "admin_secret_arn": "arn:aws:secretsmanager:us-east-1:123456789012:secret:example",
                "cluster": "example", "manager_deployment": "gitlab-runner"}
    files = {"fixtures.json": json.dumps({"run_id": run_id, "source_revision": source, "account_id": account}),
             "evidence.json": "{}", "settings.json": json.dumps(settings), "ca.pem": "example-ca",
             "kubeconfig": "example-kubeconfig", "release-lock.json": "{}",
             "host-history/cold.json": "{}"}
    files.update(extra or {})
    archive = tmp_path / "bundle.tar.gz"
    with tarfile.open(archive, "w:gz") as output:
        for name, value in files.items():
            data = value.encode()
            item = tarfile.TarInfo(name)
            item.size = len(data)
            output.addfile(item, io.BytesIO(data))
    archive.chmod(0o600)
    directory = tmp_path / "records"
    directory.mkdir(mode=0o700)
    args = argparse.Namespace(bundle_sha256=hashlib.sha256(archive.read_bytes()).hexdigest(),
                              release_lock_sha256=hashlib.sha256(b"{}").hexdigest(), run_id=run_id,
                              source_revision=source, account_id=account, region="us-east-1",
                              expected_role=role, workflow_run_id=456)
    return archive, directory, args


def test_private_bundle_binds_scope_and_refuses_unapproved_bytes(tmp_path):
    archive, directory, args = inputs(tmp_path)
    bundle.prepare(archive, directory, args)
    assert bundle.private(directory / "fixtures.json")
    args.bundle_sha256 = "f" * 64
    with pytest.raises(ValueError):
        bundle.prepare(archive, directory, args)


@pytest.mark.parametrize("invalid", ["traversal", "missing", "wrong_source", "wrong_role", "unsafe_archive"])
def test_private_bundle_refuses_missing_or_unowned_material(tmp_path, invalid):
    extras = {}
    if invalid == "traversal":
        extras["../outside.json"] = "private"
    if invalid == "missing":
        extras["release-lock.json"] = ""
    if invalid == "wrong_source":
        extras["fixtures.json"] = json.dumps({"run_id": "different", "source_revision": "b" * 40,
                                               "account_id": "123456789012"})
    if invalid == "wrong_role":
        extras["settings.json"] = json.dumps({"region": "us-east-1", "expected_role_arn": "wrong"})
    archive, directory, args = inputs(tmp_path, extra=extras)
    if invalid == "unsafe_archive":
        archive.chmod(0o644)
    with pytest.raises((ValueError, OSError)):
        bundle.prepare(archive, directory, args)
    assert not (tmp_path / "outside.json").exists()


@pytest.mark.parametrize("verdict,readback,accepted", [("pass", "passed", True),
                                                     ("incomplete", "passed", False),
                                                     ("pass", "missing", False)])
def test_final_verifier_receipt_requires_provider_readback(tmp_path, monkeypatch, verdict, readback, accepted):
    archive, directory, args = inputs(tmp_path)
    bundle.prepare(archive, directory, args)
    class Result:
        returncode = 0
        stdout = json.dumps({"verdict": verdict, "fresh_independent_api_readbacks": readback}).encode()

    def run(command, **kwargs):
        assert "--stage" in command and command[command.index("--stage") + 1] == "final"
        assert "--host-history" in command and "--aws-profile" not in command
        return Result()

    monkeypatch.setattr(bundle.subprocess, "run", run)
    if accepted:
        bundle.verify(directory, args)
        receipt = json.loads(bundle.private(directory / "final-verdict.json"))
        assert receipt["run_id"] == args.run_id and receipt["workflow_run_id"] == args.workflow_run_id
    else:
        with pytest.raises(ValueError):
            bundle.verify(directory, args)
        assert not (directory / "final-verdict.json").exists()
