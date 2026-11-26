"""A partial deployment can continue only from its exact retained authority."""

from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import runpy
import subprocess
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
r = runpy.run_path(
    str(ROOT / "modules/agent-context/scripts/product-context-declaration-recovery.py")
)


def test_change_manifest_binds_content_modes_deletions_and_raw_paths(tmp_path, monkeypatch):
    fn = r["gateway_change_manifest"]
    monkeypatch.setitem(fn.__globals__, "ROOT", tmp_path)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path).decode().strip()

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.invalid")
    (tmp_path / "text").write_text("before\n")
    (tmp_path / "removed").write_text("remove me\n")
    (tmp_path / "binary").write_bytes(bytes(range(256)))
    git("add", ".")
    git("commit", "-qm", "before")
    old = git("rev-parse", "HEAD")
    (tmp_path / "text").write_text("after\n")
    (tmp_path / "text").chmod(0o755)
    (tmp_path / "removed").unlink()
    (tmp_path / "binary").rename(tmp_path / "renamed\t\nfile")
    (tmp_path / "link").symlink_to("text")
    git("add", ".")
    git("update-index", "--add", "--cacheinfo", "160000," + old + ",submodule")
    git("commit", "-qm", "after")
    new = git("rev-parse", "HEAD")
    manifest = fn(old, new)
    rows = {bytes.fromhex(row["path_hex"]): row for row in json.loads(manifest)["changes"]}
    assert set(rows) == {b"text", b"removed", b"binary", b"renamed\t\nfile", b"link", b"submodule"}
    assert rows[b"text"]["before"][0] == "100644"
    assert rows[b"text"]["after"][0] == "100755"
    assert rows[b"text"]["before"][2] != rows[b"text"]["after"][2]
    assert rows[b"removed"]["after"] is None
    assert rows[b"renamed\t\nfile"]["after"] == rows[b"binary"]["before"]
    assert rows[b"link"]["after"][0] == "120000"
    assert rows[b"submodule"]["after"] == ["160000", "commit", old]
    patch_before = git("diff", "--binary", "--no-ext-diff", old, new)
    # Rendering configuration and an uncommitted attribute file must not alter
    # the reviewed source identity; neither is part of either immutable tree.
    git("config", "diff.noprefix", "true")
    git("config", "diff.renames", "copies")
    git("config", "diff.algorithm", "histogram")
    git("config", "core.quotePath", "false")
    (tmp_path / ".gitattributes").write_text("* -diff\n")
    assert git("diff", "--binary", "--no-ext-diff", old, new) != patch_before
    assert fn(old, new) == manifest
    (tmp_path / "text").write_text("different\n")
    git("add", "text")
    git("commit", "-qm", "different")
    assert fn(old, git("rev-parse", "HEAD")) != manifest


@pytest.mark.parametrize("format", ["git-patch/v1", "git-tree-changes/v1", "unknown"])
def test_compatibility_format_is_explicit_and_validated(format):
    original, continuation = fixtures()
    continuation["compatibility"]["gateway_diff_format"] = format
    if format == "unknown":
        with pytest.raises(ValueError, match="compatibility review"):
            r["validate_contract"](continuation, original)
    else:
        r["validate_contract"](continuation, original)


def fixtures():
    original = {
        "baseline_revision": "a" * 40,
        "build_revision": "b" * 40,
        "components": {
            name: {
                "source_revision": "b" * 40,
                "digest": "sha256:" + "c" * 64,
                "image": "123.dkr.ecr.us-east-1.amazonaws.com/test@sha256:" + "c" * 64,
            }
            for name in ("gateway", "door", "ingestion", "task-runtime", "cli", "frontend")
        },
        "schema_heads": {"gateway": ["206_previous"], "context": ["021_context"]},
    }
    contract = {
        "schema_version": "product-context-declaration-recovery/v1",
        "baseline_revision": "a" * 40,
        "build_revision": "d" * 40,
        "original": {"run_id": 100, "attempt": 1, "receipt_sha256": "e" * 64},
        "gateway": {
            "run_id": 200,
            "attempt": 1,
            "workflow_revision": "f" * 40,
            "source_revision": "f" * 40,
            "image": "123.dkr.ecr.us-east-1.amazonaws.com/test@sha256:" + "1" * 64,
            "schema_heads": ["207_current"],
        },
        "compatibility": {
            "gateway_diff_sha256": "2" * 64,
            "review_reference": "reviewed PR",
            "rationale": "Additive unrelated schema; Context interfaces preserved",
        },
        "reservation_run": 300,
        "engines": "search-v1,markdown-v1,scip-v1",
        "parser": {"uri": "s3://bucket/product-context/parser/proof.json", "sha256": "3" * 64},
    }
    return original, contract


def test_continuation_preserves_service_builds_and_original_receipt():
    original, contract = fixtures()
    before = deepcopy(original)
    result = r["validate_contract"](contract, original)
    assert original == before
    for name in ("door", "ingestion", "task-runtime", "cli", "frontend"):
        assert result["components"][name] == original["components"][name]
    assert result["schema_heads"]["context"] == original["schema_heads"]["context"]
    assert result["schema_heads"]["gateway"] == ["207_current"]
    assert result["build_revision"] == original["build_revision"]


@pytest.mark.parametrize("fault", [None, "attempt", "run_id", "workflow_revision", "extra"])
def test_pricing_recovery_is_an_explicit_immutable_reference(fault):
    original, contract = fixtures()
    reference = {"run_id": 400, "attempt": 1, "workflow_revision": "9" * 40}
    if fault == "attempt":
        reference[fault] = 2
    if fault == "run_id":
        reference[fault] = True
    if fault == "workflow_revision":
        reference[fault] = "main"
    if fault == "extra":
        reference[fault] = True
    contract["gateway"]["pricing_recovery"] = reference
    if fault:
        with pytest.raises(ValueError):
            r["validate_contract"](contract, original)
    else:
        r["validate_contract"](contract, original)


@pytest.mark.parametrize(
    "field,value",
    [
        ("baseline_revision", "9" * 40),
        ("build_revision", "main"),
        ("engines", "scip-v1"),
        ("reservation_run", 0),
        ("compatibility", {}),
        ("parser", {}),
    ],
)
def test_unscoped_contract_rejected(field, value):
    original, contract = fixtures()
    contract[field] = value
    with pytest.raises((ValueError, KeyError)):
        r["validate_contract"](contract, original)


@pytest.mark.parametrize("digest", ["f" * 64, "", "../receipt", "f" * 63])
def test_optional_renewal_digest_is_explicit_and_bounded(digest):
    original, contract = fixtures()
    contract["parser"]["renewal_sha256"] = digest
    if digest == "f" * 64:
        r["validate_contract"](contract, original)
    else:
        with pytest.raises(ValueError):
            r["validate_contract"](contract, original)


@pytest.mark.parametrize(
    "fault", [None, "image", "source_revision", "cluster_arn", "status", "same_time", "older"]
)
def test_renewal_preserves_protected_identity_and_original_evidence(fault):
    original = {
        "schema_version": "product-parser-qualification/v1",
        "status": "qualified",
        "image": "registry/image@sha256:" + "a" * 64,
        "source_revision": "b" * 40,
        "cluster_arn": "original-cluster",
        "finished_at": 1000,
    }
    before = deepcopy(original)
    renewed = {**original, "finished_at": 2000}
    if fault in ("image", "source_revision", "cluster_arn", "status"):
        renewed[fault] = "changed"
    elif fault == "same_time":
        renewed["finished_at"] = 1000
    elif fault == "older":
        renewed["finished_at"] = 999
    if fault:
        with pytest.raises(ValueError, match="Parser renewal"):
            r["qualification_renewal"](original, renewed)
    else:
        assert r["qualification_renewal"](original, renewed) == renewed
    assert original == before


@pytest.mark.parametrize("fault", [None, "expired", "future", "cleanup", "policy"])
def test_renewal_still_requires_live_freshness_isolation_and_cleanup(fault):
    tests = runpy.run_path(
        str(ROOT / "modules/agent-context/tests/test_product_parser_qualification.py")
    )
    release, renewed, live, read = tests["fixture"]()
    original = {**deepcopy(renewed), "finished_at": -100000}
    if fault == "expired":
        renewed["finished_at"] = -90000
    elif fault == "future":
        renewed["finished_at"] = 2000
    elif fault == "cleanup":
        renewed["tests"][0]["deletion_observed"] = False
    elif fault == "policy":
        live["policy"]["spec"]["egress"] = [{}]
    selected = r["qualification_renewal"](original, renewed)
    if fault:
        with pytest.raises(ValueError, match="Parser qualification:"):
            tests["qualification"]["verify"](release, selected, read, now=1001)
    else:
        assert (
            tests["qualification"]["verify"](release, selected, read, now=1001) == original["image"]
        )


def api_fixture():
    return {
        "actions/runs/300": {
            "path": ".github/workflows/gateway-release-reservation.yml",
            "head_branch": "main",
            "event": "workflow_dispatch",
            "status": "in_progress",
            "run_attempt": 1,
        },
        "actions/runs/300/jobs?per_page=100": {
            "jobs": [
                {
                    "steps": [
                        {
                            "name": "Reserve release lane for guarded external maintenance",
                            "status": "in_progress",
                        }
                    ]
                }
            ]
        },
        "actions/runs/100": {
            "path": ".github/workflows/agent-context-deploy.yml",
            "head_branch": "main",
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "failure",
            "run_attempt": 1,
        },
        "actions/runs/100/attempts/1/jobs?per_page=100": {
            "total_count": 2,
            "jobs": [
                {"name": "Deploy Services", "conclusion": "success"},
                {
                    "name": "Declare verified Product engines through Gateway authority",
                    "conclusion": "failure",
                },
            ],
        },
    }


def test_successful_services_and_only_failed_declaration_required():
    _, contract = fixtures()
    r["original_and_lane"](contract, api_fixture().__getitem__)


@pytest.mark.parametrize(
    "fault",
    [
        "services_failed",
        "completed_declaration",
        "other_failure",
        "truncated_jobs",
        "rerun",
        "lane_queued",
        "lane_step_waiting",
    ],
)
def test_replay_and_missing_lane_refused(fault):
    _, contract = fixtures()
    api = api_fixture()
    jobs = api["actions/runs/100/attempts/1/jobs?per_page=100"]
    if fault == "services_failed":
        jobs["jobs"][0]["conclusion"] = "failure"
    if fault == "completed_declaration":
        jobs["jobs"][1]["conclusion"] = "success"
    if fault == "other_failure":
        jobs["jobs"][1]["name"] = "Migrations"
    if fault == "truncated_jobs":
        jobs["total_count"] = 3
    if fault == "rerun":
        api["actions/runs/100"]["run_attempt"] = 2
    if fault == "lane_queued":
        api["actions/runs/300"]["status"] = "queued"
    if fault == "lane_step_waiting":
        api["actions/runs/300/jobs?per_page=100"]["jobs"][0]["steps"][0]["status"] = "queued"
    with pytest.raises(ValueError):
        r["original_and_lane"](contract, api.__getitem__)


def test_actual_s3_read_records_version_and_request_id():
    raw = b'{"proof": true}'

    class S3:
        def get_object(self, **kwargs):
            assert kwargs == {"Bucket": "bucket", "Key": "product-context/parser/proof.json"}
            return {
                "Body": io.BytesIO(raw),
                "VersionId": "version",
                "ServerSideEncryption": "AES256",
                "ResponseMetadata": {"RequestId": "real-request"},
            }

    proof = []
    r["private_document"](
        S3(),
        "s3://bucket/product-context/parser/proof.json",
        hashlib.sha256(raw).hexdigest(),
        "bucket",
        "product-context/parser/",
        proof,
    )
    assert proof[0]["request_id"] == "real-request"
    with pytest.raises(ValueError):
        r["private_document"](
            S3(),
            "s3://bucket/other/proof.json",
            hashlib.sha256(raw).hexdigest(),
            "bucket",
            "product-context/parser/",
            [],
        )


@pytest.mark.parametrize("digest", ["", "main", "../other", "a" * 63, "A" * 64])
def test_continuation_rejects_untrusted_selectors(digest):
    with pytest.raises(ValueError, match="exact document digest"):
        r["continuation_uri"]("deployment-bucket", digest)


@pytest.mark.parametrize("phase", ["verify", "reserve", "declare"])
@pytest.mark.parametrize("override", [None, "s3://other-bucket/attacker.json"])
def test_every_phase_reads_s3_without_github_pointer_and_refuses_changed_bytes(
    monkeypatch, tmp_path, phase, override
):
    import boto3

    digest = "a" * 64
    account = "123456789012"
    bucket = f"adp-dev-deployment-evidence-{account}"
    key = f"product-context/release/continuations/{digest}.json"
    calls = []

    class S3:
        def get_object(self, **kwargs):
            calls.append(kwargs)
            return {
                "Body": io.BytesIO(b'{"changed": true}'),
                "VersionId": "version",
                "ServerSideEncryption": "AES256",
                "ResponseMetadata": {"RequestId": "request"},
            }

    def client(name):
        if name == "sts":
            return SimpleNamespace(
                get_caller_identity=lambda: {"Account": account, "Arn": "protected-role"}
            )
        assert name == "s3"
        return S3()

    monkeypatch.setattr(boto3, "Session", lambda: SimpleNamespace(client=client))
    monkeypatch.setenv("ACCOUNT_ID", account)
    monkeypatch.setenv("ENVIRONMENT", "dev")
    if override is None:
        monkeypatch.delenv("ADP_CONTEXT_DECLARATION_RECOVERY_URI", raising=False)
    else:
        monkeypatch.setenv("ADP_CONTEXT_DECLARATION_RECOVERY_URI", override)
    proof_path = tmp_path / "proof.json"
    monkeypatch.setattr(
        r["main"].__globals__["sys"],
        "argv",
        ["recovery", phase, "--sha256", digest, "--proof", str(proof_path)],
    )
    with pytest.raises(ValueError, match="Evidence bytes differ"):
        r["main"]()
    assert calls == [{"Bucket": bucket, "Key": key}]
    proof = json.loads(proof_path.read_text())
    assert proof["status"] == "failed"
    assert proof["recovery_uri"] == f"s3://{bucket}/{key}"
    assert proof["reads"] == []
    assert "activation_count" not in proof


def test_recovery_workflow_uses_existing_identity_and_never_deploys_services():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/agent-context-declaration-recovery.yml").read_text()
    )
    assert workflow["concurrency"]["group"] == "agent-context-deploy"
    assert set(workflow["jobs"]) == {"verify", "reserve", "declare"}
    jobs = workflow["jobs"]
    assert jobs["reserve"]["needs"] == "verify"
    assert jobs["declare"]["needs"] == "reserve"
    for phase, job in jobs.items():
        assert all(
            "ADP_CONTEXT_DECLARATION_RECOVERY_URI" not in step.get("env", {})
            for step in job["steps"]
        )
        assert "github.run_attempt == 1" in job["if"]
        assert ("context" if phase == "reserve" else "gateway") in job["environment"]
        assert not any(
            "alembic upgrade" in step.get("run", "") or "rerun" in step.get("run", "")
            for step in job["steps"]
        )


@pytest.mark.parametrize("fault", [None, "diff", "edited_migration", "schema", "checkout"])
@pytest.mark.parametrize("format", [None, "git-tree-changes/v1"])
def test_compatibility_checks_exact_diff_and_additive_released_schema(monkeypatch, fault, format):
    original, c = fixtures()
    c["compatibility"]["gateway_diff_sha256"] = hashlib.sha256(b"reviewed diff").hexdigest()
    if format:
        c["compatibility"]["gateway_diff_format"] = format
    function = r["source_compatibility"]
    namespace = function.__globals__

    def read(args):
        if args[1] == "rev-parse":
            return "wrong" if fault == "checkout" else c["build_revision"]
        if args[1] == "diff":
            return (
                "M" if fault == "edited_migration" else "A"
            ) + "\tmodules/gateway/alembic/versions/207.py"
        if args[1] == "ls-tree":
            return "modules/gateway/alembic/versions/207.py"
        if args[1] == "show":
            return 'revision = "207_current"\ndown_revision = "206_previous"\n'
        raise AssertionError(args)

    monkeypatch.setitem(namespace, "read", read)
    monkeypatch.setitem(
        namespace,
        "gateway_change_manifest",
        lambda *args: b"changed" if fault == "diff" else b"reviewed diff",
    )
    monkeypatch.setattr(namespace["subprocess"], "run", lambda *a, **kw: None)
    monkeypatch.setattr(
        namespace["subprocess"],
        "check_output",
        lambda *a, **kw: b"changed" if fault == "diff" else b"reviewed diff",
    )
    monkeypatch.setattr(
        namespace["runpy"],
        "run_path",
        lambda *a: {
            "migration_heads": lambda path: ["wrong"] if fault == "schema" else ["207_current"]
        },
    )
    if fault:
        with pytest.raises(ValueError):
            function(c, original)
    else:
        function(c, original)
