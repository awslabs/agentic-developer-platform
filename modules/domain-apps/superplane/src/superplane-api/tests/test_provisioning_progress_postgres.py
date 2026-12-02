"""Current-claim selection executes against disposable PostgreSQL, not mocks."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
import hashlib
import json
from types import SimpleNamespace

import asyncpg
import pytest

from app.services.provisioning_progress import read_progress


async def test_read_progress_scopes_journals_and_matches_only_current_claim(tmp_path):
    pgserver = pytest.importorskip("pgserver")
    server = pgserver.get_server(tmp_path / "progress-postgres")
    connection = await asyncpg.connect(server.get_uri())
    try:
        await connection.execute("""
            CREATE TEMP TABLE workspace_lifecycle_artifacts (org_id text, workspace_id text, artifact_metadata_json text, created_at timestamptz);
            CREATE TEMP TABLE workspace_bootstrap_authority (org_id text, workspace_id text, operation_id text, claim text, observation_json text);
            CREATE TEMP TABLE workspace_bootstrap_reservations (workspace_id text, state text, identity_json text, attempt_token text);
            CREATE TEMP TABLE harness_operations (org_id text, workspace_id text, operation_id text, state text);
            CREATE TEMP TABLE harness_operation_leases (operation_id text, expires_at timestamptz, closed_at timestamptz);
        """)
        now = datetime.now(UTC)
        await connection.execute(
            "INSERT INTO harness_operations VALUES ('org', 'workspace', 'operation', 'running')"
        )
        await connection.execute(
            "INSERT INTO harness_operation_leases (operation_id, expires_at) VALUES ('operation', $1)",
            now + timedelta(minutes=5),
        )
        await connection.execute(
            "INSERT INTO workspace_lifecycle_artifacts VALUES ('org', 'workspace', $1, $2)",
            '{"next_phase":"bootstrap-workspace"}',
            now,
        )
        await connection.execute(
            "INSERT INTO workspace_bootstrap_reservations VALUES ('workspace', 'reserved', $1, 'current-synthetic-claim')",
            '{"org_id":"org"}',
        )
        claim = hashlib.sha256(
            b"superplane-workspace-bootstrap-claim:v1:current-synthetic-claim"
        ).hexdigest()
        for org, workspace, digest, done, offset in (
            ("org", "workspace", claim, 3, 0),
            ("org", "workspace", "old-claim", 29, 3600),
            ("other-org", "workspace", claim, 29, 7200),
            ("org", "other-workspace", claim, 29, 7200),
        ):
            document = {
                "version": 1,
                "started_at": (now + timedelta(seconds=offset)).isoformat(),
                "updated_at": now.isoformat(),
                "current_stage": "3.2",
                "steps": {
                    "3.1": {"state": "completed", "started_at": now.isoformat()},
                    "3.2": {
                        "state": "running",
                        "started_at": now.isoformat(),
                        "completed_items": done,
                        "total_items": 29,
                    },
                },
            }
            await connection.execute(
                "INSERT INTO workspace_bootstrap_authority VALUES ($1,$2,'operation',$3,$4)",
                org,
                workspace,
                digest,
                json.dumps(document),
            )

        @asynccontextmanager
        async def connect():
            yield connection

        composition = SimpleNamespace(domain_connect=connect, operation_connect=connect)
        workspace = SimpleNamespace(
            org_id="org",
            id="workspace",
            status="Provisioning",
            cluster_id=None,
            provisioning_operation_id="operation",
        )
        value = await read_progress(composition, workspace)
        assert value["bootstrap_attempt"] == "current"
        assert value["current_substep"] == "3.2"
        assert value["steps"][3]["substeps"][1]["completed_items"] == 3
        assert "current-synthetic-claim" not in json.dumps(value)

        await connection.execute(
            "UPDATE harness_operations SET state='unknown' WHERE operation_id='operation'"
        )
        await connection.execute(
            "UPDATE harness_operation_leases SET expires_at=NULL, closed_at=$1 "
            "WHERE operation_id='operation'",
            now,
        )
        recovered = await read_progress(composition, workspace)
        assert recovered["completed"] == 3
        assert recovered["steps"][3]["state"] == "paused"
        assert recovered["steps"][3]["substeps"][1]["state"] == "paused"
        assert recovered["execution_expires_at"] is None
        assert recovered["message"] == (
            "Deployment is paused for recovery. Completed steps are retained."
        )
    finally:
        await connection.close()
        server.cleanup()
