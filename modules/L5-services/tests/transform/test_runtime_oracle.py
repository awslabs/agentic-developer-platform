"""Synthetic Node engine upgrade evidence; no native provider claims."""

import copy
import json
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest

from l5_services.adapters.transform.baseline import verify_pre_submit_baseline
from l5_services.adapters.transform.runtime_oracle import (
    compare_runtime_upgrade,
    compare_upgrade,
    runtime_policy,
    validate_runtime_source,
)
from l5_services.adapters.transform.verification import _check_policy


def runtime_case(path="demos/example/package.json"):
    baseline = json.dumps(
        {
            "name": "example",
            "private": True,
            "type": "module",
            "scripts": {"test": "node --test test.mjs"},
            "engines": {"node": ">=22"},
        }
    ).encode()
    base = {path: baseline}
    candidate = {path: baseline.replace(b">=22", b">=24")}
    source = {
        "tenant_id": "tenant-a",
        "project_id": "project-a",
        "source_connection_id": "repo-a",
        "record_type": "repository_commit",
        "record_id": "123456789",
        "record_revision": "a" * 40,
    }
    policy = {
        "image_digest": "sha256:" + "b" * 64,
        "bundle_sha256": "c" * 64,
        "lock_sha256": "d" * 64,
        "oracle_version": "node-check-v1",
        "test_policy_ref": {"record_id": "checks-a"},
        "commands": [
            {
                "argv": ["node", "--test", "test.mjs"],
                "cwd": path.rsplit("/", 1)[0] if "/" in path else ".",
                "environment": {},
                "timeout_seconds": 30,
                "minimum_test_count": 2,
            }
        ],
        "runtime_upgrade": {
            "schema": "node-engine-upgrade/v1",
            "repository": "example/repository",
            "source_revision": source["record_revision"],
            "source_ref": dict(source),
            "package_path": path,
            "baseline_package_sha256": sha256(baseline).hexdigest(),
            "baseline_engine": ">=22",
            "target_engine": ">=24",
            "runtime_version": "24.22.2",
            "runtime_image": "docker.io/library/node@sha256:" + "e" * 64,
            "runtime_binary_sha256": "f" * 64,
        },
    }
    return (
        base,
        candidate,
        {"kind": "runtime", "name": "node", "version": "24"},
        policy,
        [source],
    )


def test_exact_runtime_upgrade_retains_source_and_check_artifact_identity():
    base, candidate, target, policy, sources = runtime_case()
    result = compare_upgrade(
        base, candidate, target, {"transform_test_policy": policy}, sources
    )
    assert (
        result["target"] == target
        and result["base_version"] == ">=22"
        and result["candidate_version"] == ">=24"
    )
    assert result["source_revision"] == sources[0]["record_revision"]
    assert result["source_ref"] == sources[0]
    assert result["repository"] != result["source_ref"]["record_id"]
    assert result["check_image_digest"] == policy["image_digest"]
    assert result["runtime_image"] == policy["runtime_upgrade"]["runtime_image"]
    assert (
        result["candidate_package_sha256"]
        == sha256(next(iter(candidate.values()))).hexdigest()
    )
    _check_policy(policy)


@pytest.mark.parametrize(
    "mutation",
    [
        "noop",
        "downgrade",
        "wrong_major",
        "semver_range",
        "dependencies",
        "scripts",
        "other_engine",
        "package_added",
        "lock_added",
        "lock_changed",
        "lock_removed",
        "duplicate_keys",
        "nan",
        "missing_package",
        "boolean",
    ],
)
def test_unrelated_or_ambiguous_runtime_candidate_is_rejected(mutation):
    base, candidate, target, policy, sources = runtime_case()
    path = policy["runtime_upgrade"]["package_path"]
    document = json.loads(candidate[path])
    if mutation in {"noop", "downgrade", "wrong_major", "semver_range"}:
        document["engines"]["node"] = {
            "noop": ">=22",
            "downgrade": ">=20",
            "wrong_major": ">=26",
            "semver_range": ">=24 || >=22",
        }[mutation]
    elif mutation == "dependencies":
        document["dependencies"] = {"new-package": "1.0.0"}
    elif mutation == "scripts":
        document["scripts"]["test"] = "true"
    elif mutation == "other_engine":
        document["engines"]["npm"] = ">=99"
    elif mutation == "boolean":
        document["private"] = 1
    candidate[path] = json.dumps(document).encode()
    if mutation.startswith("lock_"):
        lock = "demos/example/package-lock.json"
        if mutation != "lock_added":
            base[lock] = b"original lock"
        if mutation != "lock_removed":
            candidate[lock] = b"different lock"
    elif mutation == "package_added":
        candidate["other/package.json"] = b"{}"
    elif mutation == "duplicate_keys":
        candidate[path] = candidate[path].replace(
            b'"node": ">=24"', b'"node": ">=22", "node": ">=24"'
        )
    elif mutation == "nan":
        candidate[path] = candidate[path].replace(b'"private": true', b'"private": NaN')
    elif mutation == "missing_package":
        candidate.pop(path)
    with pytest.raises(ValueError):
        compare_runtime_upgrade(base, candidate, target, policy, sources)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source_revision", "b" * 40),
        ("repository", "malformed"),
        ("baseline_package_sha256", "0" * 64),
        ("baseline_engine", ">=20"),
        ("target_engine", ">=22"),
        ("target_engine", ">=26"),
        ("target_engine", ">=24.0.0"),
        ("runtime_version", "22.22.2"),
        ("runtime_image", "node:24"),
        ("runtime_binary_sha256", None),
        ("package_path", "../package.json"),
        ("package_path", "/package.json"),
        ("package_path", "other/package.json"),
        ("schema", "unsupported"),
    ],
)
def test_untrusted_runtime_pins_fail_closed(field, value):
    base, _, target, policy, sources = runtime_case()
    policy["runtime_upgrade"][field] = value
    with pytest.raises(ValueError):
        validate_runtime_source(base, target, policy, sources)


@pytest.mark.parametrize(
    "mutation",
    ["missing", "unknown_field", "target", "sources", "baseline", "check_image", "cwd"],
)
def test_runtime_evidence_cannot_be_rebound(mutation):
    base, candidate, target, policy, sources = runtime_case()
    if mutation == "missing":
        policy.pop("runtime_upgrade")
    elif mutation == "unknown_field":
        policy["runtime_upgrade"]["provider_claim"] = "passed"
    elif mutation == "target":
        target["name"] = "python"
    elif mutation == "sources":
        sources.append(sources[0])
    elif mutation == "baseline":
        base[next(iter(base))] += b"\n"
    elif mutation == "check_image":
        policy["image_digest"] = "registry/check:latest"
    elif mutation == "cwd":
        policy["commands"][0]["cwd"] = "."
    with pytest.raises(ValueError):
        compare_runtime_upgrade(base, candidate, target, policy, sources)


@pytest.mark.asyncio
async def test_runtime_source_is_checked_before_any_pre_submit_check():
    base, _, target, policy, sources = runtime_case()
    goal = {"kind": "dependency_upgrade", "summary": "Upgrade Node", "target": target}
    run = SimpleNamespace(
        run_id="run-a",
        input={"sources": sources, "transform_input": {"goal": goal}},
        admission={
            "transform_settings": {"test_policy_ref": policy["test_policy_ref"]},
            "transform_test_policy": policy,
            "source_snapshots": [{"snapshot_id": "seal-a"}],
        },
        manifest={
            "run_id": "run-a",
            "sources": sources,
            "source_snapshot_ids": ["seal-a"],
            "files": [
                {"path": path, "sha256": sha256(value).hexdigest(), "bytes": len(value)}
                for path, value in base.items()
            ],
        },
    )
    policy["runtime_upgrade"]["source_revision"] = "b" * 40

    class Bridge:
        async def read_sealed_source(self, **kwargs):
            return base

    class Checks:
        async def run_check(self, **kwargs):
            pytest.fail("unsupported source must fail before baseline/native execution")

    with pytest.raises(ValueError, match="runtime source reference"):
        await verify_pre_submit_baseline(
            run, Bridge(), Checks(), object(), clock=lambda: datetime.now(UTC)
        )


def test_retained_runtime_verification_recomputes_the_manifest_and_pins():
    from l5_services.adapters.transform.provenance import compare_source_trees
    from l5_services.adapters.transform.qualification_readback import (
        verify_candidate_semantics,
    )

    base, candidate, target, policy, sources = runtime_case()
    path = next(iter(base))
    run = SimpleNamespace(
        input={
            "sources": sources,
            "transform_input": {
                "goal": {"kind": "dependency_upgrade", "target": target}
            },
        },
        admission={
            "transform_test_policy": policy,
            "transform_settings": {"write_paths": [path], "excluded_paths": []},
        },
        manifest={"files": [{"path": path, "mode": "100644"}]},
    )
    result = {
        "scope_status": "passed",
        "source_trees": compare_source_trees(base, candidate),
        "dependency_comparison": {
            "status": "passed",
            **compare_runtime_upgrade(base, candidate, target, policy, sources),
        },
    }
    verify_candidate_semantics(run, result, base, candidate, {path: "100644"})
    for field in (
        "runtime_binary_sha256",
        "runtime_image",
        "candidate_package_sha256",
        "check_image_digest",
    ):
        tampered = copy.deepcopy(result)
        tampered["dependency_comparison"][field] = "substituted"
        with pytest.raises(ValueError, match="independent source comparison"):
            verify_candidate_semantics(run, tampered, base, candidate, {path: "100644"})


def test_pinned_policy_rejects_unrecognized_runtime_metadata():
    *_, policy, _ = runtime_case()
    policy["runtime_upgrade"]["runtime_image"] = "node:24"
    with pytest.raises(ValueError, match="runtime artifact pin"):
        _check_policy(policy)
    policy.pop("runtime_upgrade")
    with pytest.raises(ValueError, match="runtime artifact pin"):
        runtime_policy(policy)


@pytest.mark.parametrize(
    "field",
    [
        "tenant_id",
        "project_id",
        "source_connection_id",
        "record_type",
        "record_id",
        "record_revision",
    ],
)
def test_every_product_source_reference_field_is_preserved(field):
    base, candidate, target, policy, sources = runtime_case()
    sources[0][field] = "substituted"
    with pytest.raises(ValueError, match="pinned source"):
        compare_runtime_upgrade(base, candidate, target, policy, sources)


@pytest.mark.parametrize(
    "mutation", ["missing", "extra", "mutable", "wrong_type", "different_commit"]
)
def test_protected_runtime_source_reference_must_be_exact_and_immutable(mutation):
    _, _, _, policy, _ = runtime_case()
    source = policy["runtime_upgrade"]["source_ref"]
    if mutation == "missing":
        source.pop("source_connection_id")
    elif mutation == "extra":
        source["provider_claim"] = "verified"
    elif mutation == "mutable":
        source["record_revision"] = "HEAD"
    elif mutation == "wrong_type":
        source["record_type"] = "repository"
    else:
        source["record_revision"] = "b" * 40
    with pytest.raises(ValueError):
        runtime_policy(policy)


@pytest.mark.asyncio
async def test_normal_collection_verifies_runtime_target_without_python_artifact_pins(
    tmp_path,
):
    from l5_services.adapters.transform.execution import TransformAdapter
    from test_tf03_adapter import FakeExecutor, SESSION, pinned
    from test_tf04 import _git_diff

    base, candidate, target, policy, sources = runtime_case()
    run, manifest, attempt = pinned()
    run.input = {
        "sources": sources,
        "transform_input": {
            "goal": {
                "kind": "dependency_upgrade",
                "summary": "Upgrade Node",
                "target": target,
            }
        },
    }
    run.admission = copy.deepcopy(run.admission)
    run.admission["transform_settings"]["write_paths"] = list(base)
    run.admission["transform_test_policy"] = policy
    run.manifest = {
        **manifest,
        "sources": sources,
        "files": [
            {"path": path, "sha256": sha256(value).hexdigest(), "bytes": len(value)}
            for path, value in base.items()
        ],
    }

    class Bridge(FakeExecutor):
        def __init__(self):
            super().__init__()
            self.candidate = candidate
            self.patch = _git_diff(tmp_path / "upgrade", base, candidate)

        async def collect_provider(self, **kwargs):
            return {
                "state": "completed",
                "native_job_ref": self.native_ref,
                "artifacts": {
                    "original_patch": {
                        "tenant_id": run.tenant_id,
                        "project_id": run.project_id,
                        "artifact_id": "original-upgrade",
                        "version": "1",
                        "media_type": "text/x-diff",
                        "sha256": sha256(self.patch).hexdigest(),
                        "bytes": len(self.patch),
                    }
                },
            }

        async def read_original_patch(self, **kwargs):
            return self.patch

        async def read_verified_trees(self, **kwargs):
            return {
                "base_files": base,
                "candidate_files": self.candidate,
                "base_modes": {path: "100644" for path in base},
                "candidate_modes": {path: "100644" for path in candidate},
            }

    bridge = Bridge()
    adapter = TransformAdapter(bridge)
    intent = adapter._intent(run, attempt)
    bridge.native_ref = {
        **{
            key: intent[key]
            for key in (
                "tenant_id",
                "project_id",
                "executor_name",
                "attempt_token",
                "input_hash",
            )
        },
        "native_id": "session-a",
        "executor_uid": "pod-a",
    }
    result = (await adapter.collect(run, bridge.native_ref, attempt, SESSION)).result
    assert result["dependency_comparison"]["status"] == "passed"
    assert result["dependency_comparison"]["target"] == target
    assert (
        result["verification_status"] == "partial"
    )  # No detached check results in this fixture.
    policy["runtime_upgrade"]["source_revision"] = "b" * 40
    result = (await adapter.collect(run, bridge.native_ref, attempt, SESSION)).result
    assert (
        result["dependency_comparison"] == {"status": "failed"}
        and result["tests_after"] == []
    )


@pytest.mark.asyncio
async def test_native_result_probe_rechecks_node_upgrade_from_original_patch(
    monkeypatch, tmp_path
):
    import test_tf07_native as native
    from l5_services.adapters.transform.provenance import compare_source_trees
    from test_tf04 import _git_diff

    base, candidate, target, policy, sources = runtime_case()
    policy["commands"][0]["minimum_test_count"] = 1
    patch = _git_diff(tmp_path / "native-upgrade", base, candidate)
    for key, value in {
        "BASE": base,
        "CANDIDATE": candidate,
        "MODES": {path: "100644" for path in base},
        "PATCH": patch,
        "SOURCE": sources[0],
        "POLICY": policy,
        "COMMAND": policy["commands"][0],
        "TREES": compare_source_trees(base, candidate),
    }.items():
        monkeypatch.setattr(native, key, value)
    driver = native.FakeDriver()
    driver.run["input"]["transform_input"]["goal"] = {
        "kind": "dependency_upgrade",
        "target": target,
    }
    driver.result["dependency_comparison"] = {
        "status": "passed",
        **compare_runtime_upgrade(base, candidate, target, policy, sources),
    }
    evidence = await native.probe_native_result(
        driver,
        run_id="run-a",
        scope=native.SCOPE,
        source_revision=native.SOURCE_REVISION,
        capability="dependency_upgrade",
    )
    assert evidence["live_qualified"] is False and driver.detached_runner.stages == [
        "before",
        "after",
    ]
    driver.result["dependency_comparison"]["runtime_version"] = "26.0.0"
    with pytest.raises(ValueError, match="independent source comparison"):
        await native.probe_native_result(
            driver,
            run_id="run-a",
            scope=native.SCOPE,
            source_revision=native.SOURCE_REVISION,
            capability="dependency_upgrade",
        )
