"""Branch repair scope is enforced by the real atomic Security admission path."""

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.admission import submit_and_dispatch

from src.agentauth.task_repository_policy import repositories, repository_digest
from src.auth.l5_delegation import issue_l5_work_delegation
from src.auth.l5_security_admission import require_current_security_admission
from src.products.models import ProductSourceSnapshot
from src.products.source_capture import MAX_RANGE_BYTES
from src.products.source_snapshots import ArtifactRef, CapturedSource, SourceSnapshotRequest, store_snapshot
from tests.agentauth.test_task_repository_policy import remediation_binding
from tests.products import test_continuum_branch_target as targets
from tests.products.test_l5_security_admission_fence import admission_counts

consent_fixture = targets.consent_fixture
l5_owner = targets.l5_owner
prepared_security = targets.prepared_security
branch_fixture = targets.branch_fixture


@pytest.mark.parametrize(
    "change",
    [
        None,
        "extra_path",
        "foreign_source",
        "empty_manifest",
        "policy_changed",
        "policy_disabled",
        "duplicate_path",
        "unsafe_path",
        "source_revision",
        "excluded_path",
        "file_count",
        "digest",
        "stored_product",
        "stored_delegation",
        "stored_revision",
        "request_hash",
        "retention",
        "binding_changed_after_read",
        "revoked_during_read",
        "large_manifest",
    ],
)
async def test_branch_scope_checked_before_execution_rows_commit(branch_fixture, db_session, db_session_factory, monkeypatch, change):
    fixture = branch_fixture
    repository = {"provider": "github", "connection_id": "installation:17", "repository_id": "27", "repository": "example/repository"}
    policy = {
        "status": "active",
        "allowed_personas": ["agent-task-gpt-developer"],
        "task_scopes": ["submit", "read", "artifacts"],
        "repositories": {
            "product-repo": {
                **remediation_binding(),
                **repository,
                "base_branch": fixture.selector["record_revision"],
                "continuum_branch_source": True,
                "path_prefixes": ["src"],
            }
        },
    }
    enrollment = {
        "repository_alias": "product-repo",
        "repository": repository,
        "base_branch": fixture.selector["record_revision"],
        "path_prefixes": ["src"],
        "auto_merge_allowed": False,
        "repository_policy_sha256": repository_digest({"alias": "product-repo", "binding": repositories(policy)["product-repo"]}),
    }
    monkeypatch.setattr("src.l5_continuum_task_source.ensure_continuum_branch_enrollment", AsyncMock(return_value=enrollment))
    monkeypatch.setattr("src.l5_security_remediation.ensure_continuum_branch_enrollment", AsyncMock(return_value=enrollment))
    monkeypatch.setattr("src.agentauth.task_service_policy.TaskServicePolicyStore", lambda: SimpleNamespace(get=lambda **kwargs: policy))
    limits = {
        "deadline_seconds": 600,
        "max_provider_attempts": 1,
        "max_polls": 10,
        "concurrency": 1,
        "max_cost": "1.00",
        "currency": "USD",
        "policy_ref": {**fixture.source, "record_type": "policy"},
    }
    fixture.version.settings = {**fixture.version.settings, "limits": limits}
    await db_session.commit()
    prepared = await targets.capture(fixture)
    target = await targets.resolve(fixture, prepared)
    await db_session.refresh(fixture.base.binding)
    await db_session.refresh(fixture.base.credential)
    grant = await issue_l5_work_delegation(
        db_session,
        fixture.owner,
        fixture.base.parent,
        fixture.base.credential,
        fixture.base.binding,
        fixture.base.run.admission["connection_ref"],
        [target["source_ref"]],
        "vulnerability_remediation",
        600,
        "submit",
        target["idempotency_key"],
        continuum_branch_occurrence=target,
    )
    await db_session.commit()
    source = target["source_ref"]
    connection = fixture.base.run.admission["connection_ref"]
    verified = {
        **fixture.base.run.admission,
        "service_id": "security",
        "actor_id": fixture.owner.user_id,
        "actor_type": "human",
        "configuration_id": fixture.configuration.configuration_id,
        "configuration_revision": 1,
        "configuration_hash": fixture.version.hash,
        "configuration_enabled": True,
        "binding_id": fixture.base.binding.binding_id,
        "binding_generation": fixture.base.binding.generation,
        "binding_state": "ready",
        "binding_connection_ref": connection,
        "delegation_id": grant.id,
        "delegation_version": grant.revision,
        "delegation_active": True,
        "continuum_target": target,
        "continuum": {},
        "limits": limits,
        "profile_ref": {**source, "record_type": "product"},
        "adapter_revision": "security-v1",
        "visibility": "only_me",
        "classification": "internal",
        "causal_origin": "manual",
        "exclusions": ["src/excluded"],
        "max_files": 100,
        "max_bytes": 10 * 1024 * 1024,
        "monitoring_policy": {"poll_interval_seconds": 60, "poll_grace_seconds": 60},
        "trigger": {
            "trigger_id": "manual",
            "kind": "manual",
            "enabled": True,
            "capability": "vulnerability_remediation",
            "binding_id": fixture.base.binding.binding_id,
            "source_refs": [source],
        },
        "native_space_ref": {**connection, "record_type": "security_space", "record_id": "space"},
        "provider_identity": {"account_id": "123456789012", "role_arn": "arn:aws:iam::123456789012:role/Source", "region": "us-east-1"},
        "source_registration": {"service_role": "arn:aws:iam::123456789012:role/Source", "bucket": "example-source"},
    }
    files = [{"path": "src/application.py", "source_ref": source, "source_revision": source["record_revision"], "bytes": 1, "sha256": "a" * 64}]
    if change == "extra_path":
        files.append({**files[0], "path": "private/key.pem"})
    elif change == "foreign_source":
        files[0]["source_ref"] = {**source, "record_revision": "e" * 40}
    elif change == "empty_manifest":
        files = []
    elif change == "duplicate_path":
        files.append(deepcopy(files[0]))
    elif change == "unsafe_path":
        files[0]["path"] = "src/../private/key.pem"
    elif change == "source_revision":
        files[0]["source_revision"] = "e" * 40
    elif change == "excluded_path":
        files[0]["path"] = "src/excluded/key.pem"
    elif change == "policy_changed":
        policy["repositories"]["product-repo"]["path_prefixes"] = ["src", "private"]
    elif change == "policy_disabled":
        policy["status"] = "disabled"
    inventory = {"files": files, "source_ref": source, "exclusions": verified["exclusions"]}
    # An inventory larger than the old small-object reader's 6 MiB limit.
    raw = json.dumps(inventory).encode() + (b" " * (7 * 1024 * 1024) if change == "large_manifest" else b"")
    artifact = ArtifactRef(
        artifact_id="products/source-snapshots/inventory",
        version="exact-version",
        sha256=hashlib.sha256(raw).hexdigest(),
        bytes=len(raw),
        media_type="application/json",
    )
    reads, rows = [], []

    def read_range(reference, start, end):
        assert reference == artifact and end - start + 1 <= MAX_RANGE_BYTES
        reads.append((start, end))
        return (raw[:-1] + b"x" if change == "digest" else raw)[start : end + 1]

    monkeypatch.setattr("src.products.continuum_admission_source.get_snapshot_objects", lambda: SimpleNamespace(read_range=read_range))

    class Capturer:
        async def pin_source(self, product_id, project_id, request, *, idempotency_key):
            body = SourceSnapshotRequest.model_validate(request)
            captured = CapturedSource(
                source_ref=source,
                content=artifact.model_copy(update={"media_type": "application/zip", "bytes": 100}),
                file_manifest=artifact,
                file_count=max(1, len(files)) + (1 if change == "file_count" else 0),
                exclusions=body.exclusions,
                expires_at=body.retain_until,
            )
            receipt, _ = await store_snapshot(db_session, grant, body, captured, idempotency_key)
            await db_session.commit()
            row = await db_session.get(ProductSourceSnapshot, (fixture.owner.org_id, receipt.snapshot_id))
            rows.append(row)
            if change and change.startswith("stored_"):
                field = {"stored_product": "product_id", "stored_delegation": "delegation_id", "stored_revision": "delegation_revision"}[change]
                setattr(row, field, 999 if change == "stored_revision" else "foreign")
            elif change == "request_hash":
                row.request_hash = "0" * 64
            elif change == "retention":
                row.retain_until = datetime.now(UTC)
            await db_session.commit()
            return receipt.model_dump(mode="json")

    if change in {"binding_changed_after_read", "revoked_during_read"}:
        from src.products import continuum_admission_source as inventory_source

        original = inventory_source.captured_repair_inventory

        async def change_during_read(db, run):
            entries = await original(db, run)
            if change == "binding_changed_after_read":
                rows[0].delegation_revision += 1
            else:
                grant.revoked_at = datetime.now(UTC)
            await db.commit()
            return entries

        monkeypatch.setattr(inventory_source, "captured_repair_inventory", change_during_read)

    observed = []

    async def admission_guard(db, run):
        # Real admit_run construction: no worker-materialized manifest exists yet.
        assert run.manifest is None
        observed.append(run)
        await require_current_security_admission(db, run)

    publish = AsyncMock()

    async def submit():
        return await submit_and_dispatch(
            db_session,
            db_session_factory,
            Capturer(),
            publish,
            prepared["input"],
            verified,
            target["idempotency_key"],
            admission_guard=admission_guard,
        )

    if change in {None, "large_manifest"}:
        run = await submit()
        assert run.manifest is None and len(observed) == 1
        assert await admission_counts(db_session_factory) == [1, 1, 1]
        publish.assert_awaited_once()
        assert reads == [(start, min(start + MAX_RANGE_BYTES, len(raw)) - 1) for start in range(0, len(raw), MAX_RANGE_BYTES)]
        # Response-loss replay returns the same admission without recapture/read.
        replay = await submit()
        assert replay.run_id == run.run_id and len(observed) == 1 and len(rows) == 1
    else:
        with pytest.raises(HTTPException) as rejected:
            await submit()
        assert rejected.value.status_code == 409, rejected.value.detail
        expected = (
            "remediation_branch_scope_changed"
            if change in {"extra_path", "policy_changed", "policy_disabled"}
            else "security_admission_authority_changed"
            if change == "revoked_during_read"
            else "source_integrity_mismatch"
        )
        assert rejected.value.detail["code"] == expected
        assert await admission_counts(db_session_factory) == [0, 0, 0]
        publish.assert_not_awaited()
