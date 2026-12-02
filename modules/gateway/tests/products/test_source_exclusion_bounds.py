"""Exact snapshot exclusions stay bounded across capture and public contracts."""

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from src.products.source_capture_metadata import selected_repository_metadata
from src.products.source_snapshots import CapturedSource, SourceSnapshotRequest


@pytest.mark.parametrize("count", [512, 513])
def test_exact_exclusion_boundary_across_snapshot_models_and_metadata(count):
    exclusions = [f"unrelated/path-{index}" for index in range(count)]
    reference = dict(
        tenant_id="tenant",
        project_id="project",
        source_connection_id="connection",
        record_type="repository_commit",
        record_id="1",
        record_revision="a" * 40,
    )
    artifact = dict(artifact_id="artifact", version="1", sha256="b" * 64, media_type="application/json", bytes=1)
    values = [
        (
            SourceSnapshotRequest,
            dict(
                delegation_id="grant",
                delegation_revision=1,
                source_ref=reference,
                exclusions=exclusions,
                max_bytes=10,
                max_files=1,
                retain_until="2030-01-01T00:00:00Z",
            ),
        ),
        (
            CapturedSource,
            dict(
                source_ref=reference, exclusions=exclusions, content=artifact, file_manifest=artifact, file_count=1, expires_at="2030-01-01T00:00:00Z"
            ),
        ),
    ]
    tree = {
        "sha": "a" * 40,
        "truncated": False,
        "tree": [
            {"path": "selected.py", "mode": "100644", "type": "blob", "sha": "b" * 40, "size": 1},
            {"path": "unrelated/path-511/secret.py", "mode": "100644", "type": "blob", "sha": "c" * 40, "size": 1},
        ],
    }
    for model, value in values:
        if count == 512:
            assert model.model_validate(value).exclusions == exclusions
        else:
            with pytest.raises(ValidationError):
                model.model_validate(value)
    if count == 512:
        selected, removed = selected_repository_metadata(tree, "a" * 40, exclusions)
        assert [entry["path"] for entry in selected] == ["selected.py"] and removed == 1
    else:
        with pytest.raises(ValueError, match="invalid_exclusions"):
            selected_repository_metadata(tree, "a" * 40, exclusions)


def test_all_shared_snapshot_exclusion_contracts_agree():
    root = Path(__file__).resolve().parents[4]
    definitions = json.loads((root / "docs/l5-services/contracts/v1/schemas.json").read_text())["$defs"]
    fields = [
        (name, "exclusions")
        for name in ("ConfigurationInput", "Admission", "SourceSnapshotRequest", "SourceSnapshot", "SourceFileManifest", "Manifest")
    ]
    fields += [
        ("ContinuumRemediationReplanInput", "rescan_exclusions"),
        ("ContinuumRemediationScopeCoverage", "exclusions"),
        ("ContinuumRemediationScopeCoverage", "original_exclusions"),
    ]

    def properties(schema, field):
        if "$ref" in schema:
            return properties(definitions[schema["$ref"].rsplit("/", 1)[1]], field)
        found = [schema["properties"][field]] if field in schema.get("properties", {}) else []
        for option in schema.get("oneOf", []):
            found.extend(properties(option, field))
        return found

    for name, field in fields:
        schemas = properties(definitions[name], field)
        assert schemas, (name, field)
        for schema in schemas:
            validator = Draft202012Validator(schema)
            assert validator.is_valid([f"excluded-{index}" for index in range(512)]), (name, field)
            assert not validator.is_valid([f"excluded-{index}" for index in range(513)]), (name, field)
