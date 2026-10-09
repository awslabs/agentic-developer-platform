"""Keep independently deployed components' evidence requirements isolated."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from src.orchestration.deployment_runtime_contract import ReleaseArtifact, RuntimeComponent

DIGEST = "sha256:" + "b" * 64
COMPONENT_EVIDENCE = {
    "gateway-backend": {"image_digest": DIGEST, "pod_uids": ["pod"], "migration_head": "schema-head", "tick_digest": DIGEST},
    "gateway-frontend": {"asset_count": 1},
    "gateway-migrations": {"image_digest": DIGEST, "pod_uids": ["pod"], "migration_head": "schema-head"},
    "tools-facade": {"image_digest": DIGEST, "pod_uids": ["pod"]},
    "insights": {"image_digest": DIGEST, "pod_uids": ["pod"], "asset_count": 1},
}


def runtime_fields(component):
    return {
        "component": component,
        "actual_revision": "a" * 40,
        "artifact_hash": "c" * 64,
        "healthy": True,
        "evidence_ref": "github/actions/runs/2/artifacts/3",
        "observed_at": datetime.now(UTC),
        **COMPONENT_EVIDENCE[component],
    }


@pytest.mark.parametrize("component", COMPONENT_EVIDENCE)
def test_runtime_accepts_each_components_own_evidence(component):
    runtime = RuntimeComponent(**runtime_fields(component))
    assert runtime.component == component
    assert runtime.healthy


@pytest.mark.parametrize(
    ("component", "missing_evidence"),
    [
        ("insights", {"image_digest": None}),
        ("insights", {"pod_uids": []}),
        ("insights", {"asset_count": 0}),
        ("insights", {"migration_head": "schema-head"}),
        ("tools-facade", {"image_digest": None}),
        ("tools-facade", {"pod_uids": []}),
        ("gateway-backend", {"migration_head": None}),
        ("gateway-backend", {"tick_digest": "sha256:" + "d" * 64}),
        ("gateway-migrations", {"migration_head": None}),
        ("gateway-frontend", {"asset_count": 0}),
    ],
)
def test_runtime_rejects_incomplete_or_cross_component_evidence(component, missing_evidence):
    with pytest.raises(ValidationError):
        RuntimeComponent(**(runtime_fields(component) | missing_evidence))


@pytest.mark.parametrize(
    ("component", "evidence", "valid"),
    [
        ("insights", {"assets": {"platform/evidence.tf": "c" * 64}}, True),
        ("insights", {"image_digest": DIGEST}, False),
        ("tools-facade", {"image_digest": DIGEST}, True),
        ("tools-facade", {"assets": {"platform/evidence.tf": "c" * 64}}, False),
    ],
)
def test_release_preserves_insights_and_tools_artifact_contracts(component, evidence, valid):
    fields = {
        "schema_version": 1,
        "repository_id": 1,
        "run_id": 2,
        "run_attempt": 1,
        "source_revision": "a" * 40,
        "workflow_revision": "b" * 40,
        "workflow_path": ".github/workflows/component-deploy.yml",
        "account_id": "000000000000",
        "region": "us-east-1",
        "resource_id": "cluster/component",
        "component": component,
        "produced_at": datetime.now(UTC),
        **evidence,
    }
    if valid:
        assert ReleaseArtifact(**fields).component == component
    else:
        with pytest.raises(ValidationError):
            ReleaseArtifact(**fields)
