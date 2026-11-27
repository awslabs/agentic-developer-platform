import base64
import hashlib
import json

import pytest

from src.internal.connector_pipeline_policy import pipeline_identities


def test_github_attempt_and_job_keep_distinct_native_byte_revisions():
    source = {
        "tenant_id": "tenant",
        "project_id": "project",
        "source_connection_id": "installation",
        "record_type": "repository",
        "record_id": "42",
        "record_revision": "repository-revision",
    }
    run = {"id": 91, "run_attempt": 2, "repository": {"id": 42}, "name": "CI", "status": "completed"}
    job = {"id": 73, "run_id": 91, "run_attempt": 2, "name": "Tests", "status": "completed"}
    listing = {"workflow_runs": [{"id": 91, "attempts": [{"run": run, "jobs": [job]}]}]}
    payload = json.dumps(listing, separators=(",", ":")).encode()
    candidates = pipeline_identities(
        {"provider": "github", "source_selections": [source]}, "workflow_run", {"payload": base64.b64encode(payload).decode()}, 1, None
    )
    assert len(candidates) == 3
    run_ref, run_parents = candidates[1]
    job_ref, job_parents = candidates[2]
    assert (run_ref["record_type"], run_ref["record_id"]) == ("workflow_run", "91:2")
    assert (job_ref["record_type"], job_ref["record_id"]) == ("workflow_job", "91:2:73")
    assert (
        run_ref["record_revision"] == hashlib.sha256(b'{"id":91,"run_attempt":2,"repository":{"id":42},"name":"CI","status":"completed"}').hexdigest()
    )
    assert job_ref["record_revision"] == hashlib.sha256(b'{"id":73,"run_id":91,"run_attempt":2,"name":"Tests","status":"completed"}').hexdigest()
    assert run_parents == [source] and job_parents == [source, run_ref]
    run["repository"]["id"] = 43
    payload = json.dumps(listing, separators=(",", ":")).encode()
    with pytest.raises(ValueError, match="foreign pipeline"):
        pipeline_identities(
            {"provider": "github", "source_selections": [source]}, "workflow_run", {"payload": base64.b64encode(payload).decode()}, 1, None
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind,label,native_kind,identifier",
    [
        ("cicd_pipelines", "GithubRun", "workflow_run", "91:2"),
        ("cicd_tasks", "GithubJob", "workflow_job", "91:2:73"),
    ],
)
async def test_github_projection_requires_exact_native_policy(monkeypatch, kind, label, native_kind, identifier):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from src.internal.connector_pipeline_policy import register_pipeline_projection
    from src.products.connector_policy import descriptor_digest

    source = dict(
        tenant_id="tenant",
        project_id="project",
        source_connection_id="installation",
        record_type="repository",
        record_id="42",
        record_revision="source-revision",
    )
    current = dict(provider="github", source_selections=[source], tenant_id="tenant", project_id="project", cell_id="cell")
    root = {**source, "record_type": kind, "record_id": f"github:{label}:installation:42:{identifier}", "record_revision": "native-hash"}
    native = {**root, "record_type": native_kind, "record_id": identifier}
    dependency = SimpleNamespace(state="active", depends_on=[source])
    lookup = AsyncMock(return_value={descriptor_digest(native): dependency})
    monkeypatch.setattr("src.internal.connector_context_routes._latest_dependencies", lookup)
    db = MagicMock()
    db.flush = AsyncMock()
    result = await register_pipeline_projection(db, current, root, {})
    assert result[descriptor_digest(root)].depends_on == [native]
    assert lookup.call_args.args[-1] == [native]
    for identifier_change in ("other-installation:42:", "installation:43:"):
        lookup.reset_mock()
        foreign = {**root, "record_id": f"github:{label}:{identifier_change}{identifier}"}
        assert await register_pipeline_projection(db, current, foreign, {}) == {}
        lookup.assert_not_called()
    lookup.return_value = {}
    assert await register_pipeline_projection(db, current, root, {}) == {}
    lookup.return_value = {descriptor_digest(native): dependency}
    dependency.state = "revoked"
    assert await register_pipeline_projection(db, current, root, {}) == {}
    dependency.state = "active"
    dependency.depends_on = [{**source, "record_revision": "other-revision"}]
    assert await register_pipeline_projection(db, current, root, {}) == {}


def test_repository_snapshot_policy_retains_verified_native_revision():
    source = dict(
        tenant_id="tenant",
        project_id="project",
        source_connection_id="installation",
        record_type="repository",
        record_id="42",
        record_revision="binding-revision",
    )
    row = {"id": 42, "updated_at": "2026-11-27T12:16:42Z"}

    def identities():
        return pipeline_identities(
            {"provider": "github", "source_selections": [source]},
            "repository",
            {"payload": base64.b64encode(json.dumps(row).encode()).decode()},
            1,
            None,
        )

    assert identities() == [(source, []), ({**source, "record_revision": row["updated_at"]}, [source])]
    row["id"] = 43
    with pytest.raises(ValueError, match="foreign repository"):
        identities()
