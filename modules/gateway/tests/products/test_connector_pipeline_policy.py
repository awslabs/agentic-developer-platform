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
