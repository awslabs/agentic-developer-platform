"""Mounted retained-source reads preserve current run visibility after work ends."""

import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from l5_services.models.base import Base as L5Base
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.run import Run
from l5_services.models.work import Work
from sqlalchemy import select

from src import l5_integration
from src.products.models import ProductProjectBinding, ProductSourceBinding, ProductSourceSnapshot
from src.products.source_capture import SnapshotObjects
from src.products.source_snapshots import store_snapshot
from tests.products.test_l5_snapshots import snapshot_fixture


@pytest.fixture
async def retained(test_client, db_session, test_engine, app, source_member, monkeypatch):
    async with test_engine.begin() as connection:
        await connection.run_sync(L5Base.metadata.create_all)
    grant, request, captured, _, _, _ = await snapshot_fixture(test_client, db_session, app, source_member, monkeypatch)
    captured = captured.model_copy(
        update={
            "content": captured.content.model_copy(update={"artifact_id": "products/source-snapshots/content"}),
            "file_manifest": captured.file_manifest.model_copy(update={"artifact_id": "products/source-snapshots/manifest"}),
        }
    )
    receipt, _ = await store_snapshot(db_session, grant, request, captured, "retained-source")
    relationship = await db_session.scalar(
        select(ProductProjectBinding).where(
            ProductProjectBinding.product_id == grant.product_id,
            ProductProjectBinding.project_id == grant.project_id,
        )
    )
    configuration_id, run_id = str(uuid4()), str(uuid4())
    scope = {
        "tenant_id": grant.tenant_id,
        "product_id": grant.product_id,
        "project_id": grant.project_id,
        "owner_id": source_member.user_id,
        "visibility": "only_me",
        "relationship_revision": str(relationship.relationship_revision),
    }
    db_session.add(
        Configuration(
            tenant_id=grant.tenant_id,
            configuration_id=configuration_id,
            product_id=grant.product_id,
            project_id=grant.project_id,
            service_id="security",
            relationship_revision=scope["relationship_revision"],
            owner_id=source_member.user_id,
            current_revision=1,
            handoff_state="linked",
        )
    )
    db_session.add(
        ConfigurationVersion(
            tenant_id=grant.tenant_id,
            configuration_id=configuration_id,
            revision=1,
            settings={},
            inherited_fields=[],
            gaps=[],
            state="ready",
            hash="a" * 64,
        )
    )
    await db_session.flush()
    sources = [request.source_ref.model_dump()]
    run = Run(
        tenant_id=grant.tenant_id,
        run_id=run_id,
        product_id=grant.product_id,
        project_id=grant.project_id,
        service_id="security",
        configuration_id=configuration_id,
        configuration_revision=1,
        binding_id="selected-binding",
        trigger_id="manual",
        binding_generation=1,
        input={"sources": sources},
        admission={"scope": scope, "delegation_id": grant.id},
        state="succeeded",
        provider_state="completed",
        deadline_at=datetime.now(UTC) - timedelta(hours=1),
        manifest={"scope": scope, "run_id": run_id, "sources": sources, "source_snapshot_ids": [receipt.snapshot_id], "files": []},
    )
    db_session.add(run)
    await db_session.flush()
    work = Work(
        tenant_id=grant.tenant_id,
        work_id=str(uuid4()),
        run_id=run_id,
        kind="execute",
        generation=1,
        step=0,
        due_at=datetime.now(UTC) - timedelta(hours=2),
        completed_at=datetime.now(UTC) - timedelta(hours=1),
        lease_owner=None,
        lease_until=None,
    )
    db_session.add(work)
    await db_session.commit()
    payloads = {"products/source-snapshots/content": b"original document bytes", "products/source-snapshots/manifest": b'{"files":["document-a"]}'}
    s3 = Mock()
    s3.get_object.side_effect = lambda **kwargs: {"VersionId": "version-r1", "Body": io.BytesIO(payloads[kwargs["Key"]])}
    monkeypatch.setattr("src.products.l5_retained_sources.get_snapshot_objects", lambda: SnapshotObjects(s3, "example-private-bucket"))
    path = f"/v1/products/{grant.product_id}/projects/{grant.project_id}/services/security/runs/{run_id}"
    return SimpleNamespace(
        path=path, run=run, work=work, grant=grant, receipt=receipt, s3=s3, relationship=relationship, payloads=payloads, member=source_member
    )


@pytest.mark.asyncio
async def test_completed_run_reads_original_snapshot_without_execution_lease(test_client, db_session, retained):
    manifest = await test_client.get(retained.path + "/source-manifest")
    assert manifest.status_code == 200, manifest.text
    assert manifest.json()["source_snapshot_ids"] == [retained.receipt.snapshot_id]
    path = retained.path + "/source-snapshots/" + retained.receipt.snapshot_id
    metadata = await test_client.get(path)
    assert metadata.status_code == 200, metadata.text
    assert metadata.json() == retained.receipt.model_dump(mode="json")
    for part, expected in (("content", b"original document bytes"), ("manifest", b'{"files":["document-a"]}')):
        response = await test_client.get(path + "/" + part)
        assert response.status_code == 200, response.text
        assert response.content == expected
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
    assert retained.s3.get_object.call_count == 2
    assert all(call.kwargs["VersionId"] == "version-r1" for call in retained.s3.get_object.call_args_list)
    await db_session.refresh(retained.work)
    assert retained.work.completed_at is not None and retained.work.lease_owner is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "foreign_run",
        "foreign_product",
        "foreign_service",
        "foreign_snapshot",
        "revoked_source",
        "unbound_project",
        "wrong_manifest_scope",
        "wrong_manifest_run",
        "wrong_snapshot_source",
        "wrong_snapshot_project",
        "wrong_snapshot_grant",
        "expired_snapshot",
        "changed_receipt",
        "unknown_part",
    ],
)
async def test_unavailable_or_foreign_sources_do_not_reach_storage(test_client, db_session, retained, fault):
    path = retained.path + "/source-snapshots/" + retained.receipt.snapshot_id + "/content"
    snapshot = await db_session.get(ProductSourceSnapshot, (retained.grant.tenant_id, retained.receipt.snapshot_id))
    if fault == "foreign_run":
        path = path.replace(retained.run.run_id, str(uuid4()))
    elif fault == "foreign_product":
        path = path.replace(retained.run.product_id, str(uuid4()))
    elif fault == "foreign_service":
        path = path.replace("/services/security/", "/services/devops/")
    elif fault == "foreign_snapshot":
        path = path.replace(retained.receipt.snapshot_id, str(uuid4()))
    elif fault == "revoked_source":
        binding = await db_session.scalar(select(ProductSourceBinding).where(ProductSourceBinding.project_id == retained.run.project_id))
        binding.status = "revoked"
    elif fault == "unbound_project":
        retained.relationship.valid_to = datetime.now(UTC)
    elif fault == "wrong_manifest_scope":
        retained.run.manifest = {**retained.run.manifest, "scope": {**retained.run.manifest["scope"], "tenant_id": "foreign"}}
    elif fault == "wrong_manifest_run":
        retained.run.manifest = {**retained.run.manifest, "run_id": str(uuid4())}
    elif fault == "wrong_snapshot_source":
        snapshot.source_ref = {**snapshot.source_ref, "record_id": "another-document"}
    elif fault == "wrong_snapshot_project":
        snapshot.project_id = str(uuid4())
    elif fault == "wrong_snapshot_grant":
        snapshot.delegation_id = str(uuid4())
    elif fault == "expired_snapshot":
        snapshot.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        snapshot.receipt = {**snapshot.receipt, "expires_at": snapshot.expires_at.isoformat()}
    elif fault == "changed_receipt":
        snapshot.receipt = {**snapshot.receipt, "snapshot_id": str(uuid4())}
    elif fault == "unknown_part":
        path = path.removesuffix("content") + "arbitrary-object"
    await db_session.commit()
    response = await test_client.get(path)
    assert response.status_code == (410 if fault == "expired_snapshot" else 409 if fault == "changed_receipt" else 404), response.text
    retained.s3.get_object.assert_not_called()


@pytest.mark.asyncio
async def test_corrupt_original_bytes_are_not_returned(test_client, retained):
    retained.payloads["products/source-snapshots/content"] = b"modified bytes"
    response = await test_client.get(retained.path + "/source-snapshots/" + retained.receipt.snapshot_id + "/content")
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "source_integrity_mismatch"


@pytest.mark.asyncio
async def test_source_revocation_during_read_suppresses_bytes(test_client, retained, monkeypatch):
    allowed = l5_integration.permitted_source_refs
    revoked = {"value": False}

    async def rights(*args):
        return set() if revoked["value"] else await allowed(*args)

    def read(**kwargs):
        revoked["value"] = True
        return {"VersionId": "version-r1", "Body": io.BytesIO(retained.payloads[kwargs["Key"]])}

    monkeypatch.setattr(l5_integration, "permitted_source_refs", rights)
    retained.s3.get_object.side_effect = read
    response = await test_client.get(retained.path + "/source-snapshots/" + retained.receipt.snapshot_id + "/content")
    assert response.status_code == 404, response.text
    assert b"original document bytes" not in response.content
