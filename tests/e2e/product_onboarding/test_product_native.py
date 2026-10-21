"""Selected dispatch binds signed release bytes to the canonical runtime reader."""

import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.orchestration.deployment_runtime_contract import ReleaseArtifact
from tests.e2e.cli_uplift import live, ports, preflight, product_release
from tests.e2e.cli_uplift.ports import PortError
from tests.e2e.product_onboarding import (
    product_execution,
    product_inventory,
    product_native,
)


@pytest.mark.parametrize(
    "changes",
    [
        {"GITHUB_RUN_ID": "43"},
        {"GITHUB_RUN_ATTEMPT": "2"},
        {"GITHUB_REPOSITORY": ""},
        {
            "GITHUB_WORKFLOW_REF": "example/repo/.github/workflows/eval-cli-uplift.yml@refs/heads/main"
        },
        {
            "GITHUB_WORKFLOW_REF": "example/repo/.github/workflows/gateway-deploy.yml@refs/heads/topic"
        },
    ],
)
def test_cli_release_requires_selected_parent_before_reading_evidence(
    monkeypatch, changes
):
    for key, value in {
        "GITHUB_REPOSITORY": "example/repo",
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_WORKFLOW_REF": "example/repo/.github/workflows/gateway-deploy.yml@refs/heads/main",
        **changes,
    }.items():
        monkeypatch.setenv(key, value)
    inventory = Mock(side_effect=AssertionError("Must validate parent before I/O"))
    monkeypatch.setattr(product_inventory, "observe", inventory)
    with pytest.raises(PortError, match="selected parent Gateway run"):
        product_release.observe({"product_run_id": "product-42-1"}, object())
    inventory.assert_not_called()


@pytest.mark.parametrize(
    "failure",
    [
        None,
        "missing",
        "source",
        "account",
        "run",
        "flags",
        "pod",
        "tick",
        "unavailable",
    ],
)
def test_native_producer_checks_selected_release_and_actual_runtime(
    monkeypatch, failure
):
    source, digest, account = "a" * 40, "sha256:" + "b" * 64, "000000000000"
    for key, value in {
        "GITHUB_REPOSITORY": "example/repo",
        "GITHUB_REPOSITORY_ID": "17",
        "GITHUB_RUN_ID": "42",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_WORKFLOW_SHA": source,
        "GITHUB_WORKFLOW_REF": "example/repo/.github/workflows/gateway-deploy.yml@refs/heads/main",
    }.items():
        monkeypatch.setenv(key, value)
    cfg = {
        "platform_account": account,
        "region": "us-east-1",
        "expected_revision": source,
        "product_run_id": "product-42-1",
        "internal_invoke_url": "https://example.execute-api.us-east-1.amazonaws.com/dev",
    }
    inventory = {
        "source_revision": source,
        "digest": digest,
        "pods": [{"uid": "pod-uid"}],
    }
    release = ReleaseArtifact(
        schema_version=1,
        repository_id=17,
        run_id=42,
        run_attempt=1,
        source_revision=source,
        workflow_revision=source,
        workflow_path=".github/workflows/gateway-deploy.yml",
        account_id=account,
        region="us-east-1",
        resource_id="cluster/adp-gateway",
        component="gateway-backend",
        image_digest=digest,
        product_profile_enabled=True,
        product_onboarding_enabled=False,
        product_profile_schema_version="1.0",
        migration_head="head",
        cli_manifest_sha256="c" * 64,
        produced_at=datetime.now(UTC),
    )
    changes = {
        "source": {"source_revision": "d" * 40},
        "account": {"account_id": "000000000001"},
        "run": {"run_id": 43},
        "flags": {"product_onboarding_enabled": True},
    }
    release = release.model_copy(update=changes.get(failure, {}))
    payload = release.model_dump_json().encode()
    stored = Mock(
        return_value=None
        if failure == "missing"
        else (
            payload,
            hashlib.sha256(payload).hexdigest(),
            "s3://private/release?versionId=1",
        )
    )
    monkeypatch.setattr(
        product_native, "EvidenceStore", lambda **_: SimpleNamespace(read=stored)
    )
    monkeypatch.setattr(
        product_native.deployment_provenance,
        "binding",
        lambda _: {"cluster": "cluster", "namespace": "adp-gateway"},
    )
    kube = SimpleNamespace(
        gateway=Mock(
            return_value=(["different" if failure == "pod" else "pod-uid"], "head")
        ),
        close=Mock(),
    )
    constructor = Mock(return_value=kube)
    monkeypatch.setattr(product_native, "KubernetesRuntime", constructor)
    function = {
        "Configuration": {"State": "Active", "LastUpdateStatus": "Successful"},
        "Code": {
            "ResolvedImageUri": f"{account}.dkr.ecr.us-east-1.amazonaws.com/adp-gateway@{digest}"
        },
    }
    if failure == "tick":
        function["Code"]["ResolvedImageUri"] = "other-image"
    tick = Mock(return_value=function)
    if failure == "unavailable":
        tick.side_effect = RuntimeError("private provider details")
    scoped = SimpleNamespace(
        region_name="us-east-1",
        client=lambda *_, **__: SimpleNamespace(get_function=tick),
    )
    aws = SimpleNamespace(
        session=lambda: scoped,
        client=lambda _: object(),
        call=lambda *_args, **_kwargs: {
            "cluster": {
                "name": "cluster",
                "arn": f"arn:aws:eks:us-east-1:{account}:cluster/cluster",
            }
        },
    )
    monkeypatch.setattr(ports, "AwsPort", lambda *_args, **_kwargs: aws)
    monkeypatch.setattr(product_inventory, "observe", lambda *_: inventory)

    def cli_preflight():
        selected, artifact, observed = live.wire(cfg)[
            "product_release_evidence"
        ]()
        record = {"served_cli_hashes": {"command-manifest.json": "c" * 64}}
        preflight.check_product_release(cfg, selected, artifact, observed, record)
        return record

    if failure:
        with pytest.raises(PortError, match="unavailable or mismatched") as error:
            product_execution.native_observation(cfg, inventory, aws)
        assert "private provider" not in str(error.value)
        with pytest.raises(PortError, match="unavailable or mismatched"):
            cli_preflight()
    else:
        result = product_execution.native_observation(cfg, inventory, aws)
        assert result["database_heads"] == result["image_heads"] == ["head"]
        assert result["tick_verified"] and result["tick_digest"] == digest
        assert result["runtime_receipt"]["cli_manifest_sha256"] == "c" * 64
        assert result["release_ref"] == "s3://private/release?versionId=1"
        assert result["release_hash"] == hashlib.sha256(payload).hexdigest()
        assert result["target"]["account_id"] == account
        assert result["target"]["resource_id"] == "cluster/adp-gateway"
        assert constructor.call_args.kwargs == {
            "proof_invoke_url": cfg["internal_invoke_url"]
        }
        assert kube.gateway.call_args.kwargs["product"] == release
        assert (
            tick.call_args.kwargs["FunctionName"]
            == f"arn:aws:lambda:us-east-1:{account}:function:adp-dev-orchestration-tick"
        )
        recorded = cli_preflight()["product_release_check"]
        assert recorded["source_revision"] == source
        assert recorded["image_digest"] == digest
        assert recorded["run_attempt"] == 1

        monkeypatch.setattr(product_inventory, "observe", lambda *_: inventory)
        mutation = Mock(
            side_effect=AssertionError(
                "Recovery readiness must precede fixture provisioning"
            )
        )
        monkeypatch.setattr(product_execution.runner, "main", mutation)
        with pytest.raises(
            ValueError, match="cancellation recovery requires private durable state"
        ):
            product_execution.evaluate(cfg, inventory, "product-42-1", aws)
        assert constructor.call_count == 3
        mutation.assert_not_called()
    assert stored.call_args.kwargs["run_id"] == 42
    assert stored.call_args.kwargs["attempt"] == 1
