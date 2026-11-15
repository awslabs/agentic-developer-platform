"""Exact result consent must not revive execution or bypass current source rights."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from adp_platform_common.l5_contributions.contract import digest
from fastapi import HTTPException
from l5_services.models.binding import Binding
from l5_services.models.configuration import Configuration
from l5_services.models.evidence import AssessmentResult
from l5_services.models.publication import Publication
from l5_services.models.result import ResultDetail
from l5_services.models.source_retention import SourceRetention
from sqlalchemy import delete, select, update

from src.auth.dependencies import get_current_user
from src.l5_consumer_authority import authorize_assertion, claims_for, current
from src.l5_service_identity import worker_id
from src.products.models import Product, ProductOperation, ProductProjectBinding, ProductSourceBinding, Project
from src.shared.models.audit import AuditLog
from src.shared.models.organization import TeamMembership
from src.shared.models.vault import CredentialServiceDelegation
from tests.products.test_l5_contribution_authority import contribution as _contribution

contribution = _contribution
pytestmark = pytest.mark.parametrize("contribution", ["transform"], indirect=True)


@pytest.fixture
def valid_token_context(valid_token_context):
    return valid_token_context.model_copy(update={"user_id": str(uuid4()), "org_id": str(uuid4())})


@pytest.fixture
async def retained(contribution, db_session, app):
    selected = contribution
    selected.actor = selected.actor.model_copy(update={"auth_source": "jwt", "token_use": "access"})
    run = selected.run
    run.service_id = "security"
    run.input = {"capability": "code_review", "sources": run.input["sources"]}
    run.admission = {**run.admission, "admitted_at": (datetime.now(UTC) - timedelta(days=2)).isoformat()}
    run.native_job_ref = {"record_type": "native_job", "record_id": "retained-native-job", "record_revision": "1"}
    run.manifest = {"archive": {"artifact_id": "retained-manifest", "sha256": "a" * 64}}
    config = await db_session.get(Configuration, (run.tenant_id, run.configuration_id))
    config.service_id = "security"
    binding = await db_session.get(Binding, (run.tenant_id, run.binding_id))
    binding.service_id, binding.generation = "security", 2
    for grant in (selected.parent, selected.grant):
        grant.service_id = worker_id("security")
        grant.capabilities = ["code_review"]
        grant.operations = ["source:read", "product:read", "credential:session"]
        grant.expires_at = datetime.now(UTC) - timedelta(days=1)
    result = await db_session.get(AssessmentResult, (run.tenant_id, "fixture-result"))
    detail = await db_session.get(ResultDetail, (run.tenant_id, result.result_id))
    detail.payload = {
        "result_id": result.result_id,
        "run_id": run.run_id,
        "revision": result.version,
        "scope": run.scope,
        "native_job_ref": run.native_job_ref,
        "coverage": "complete",
        "finding_count": 1,
    }
    result.payload = deepcopy(detail.payload)
    publication = selected.publication
    payload = {
        "schema_version": "1.0",
        "contribution_id": publication.publication_id,
        "scope": run.scope,
        "run_id": run.run_id,
        "native_job_ref": run.native_job_ref,
        "manifest_ref": run.manifest["archive"],
        "source_refs": run.input["sources"],
        "invalidation_watermark": 0,
        "claims": [],
        "evidence": [],
        "result_ref": {
            "tenant_id": run.tenant_id,
            "project_id": run.project_id,
            "source_connection_id": "l5-security",
            "record_type": "security_result",
            "record_id": result.result_id,
            "record_revision": str(result.version),
        },
    }
    publication.payload = payload
    publication.contribution_hash = digest(payload)
    publication.receipt = {**publication.receipt, "record_refs": [payload["result_ref"]]}
    await db_session.commit()
    selected.path = f"/v1/products/{run.product_id}/projects/{run.project_id}/services/security/results/{result.result_id}"
    selected.args = dict(tenant_id=run.tenant_id, contribution_id=publication.publication_id, destination="product-context", action="read")
    app.dependency_overrides[get_current_user] = lambda: selected.actor
    return selected


async def consent(client, selected, *, key="explicit_security_reuse_01"):
    preview = await client.get(selected.path + "/context-reuse-scope")
    assert preview.status_code == 200, preview.text
    body = {
        "scope_digest": preview.json()["scope_digest"],
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        "reason": "Owner-approved reuse of the original immutable result; no new assessment.",
    }
    headers = {"If-Match": preview.headers["etag"], "Idempotency-Key": key}
    granted = await client.post(selected.path + "/context-reuse-authorizations", json=body, headers=headers)
    assert granted.status_code == 200, granted.text
    return granted, body, headers


async def test_consent_is_audited_idempotent_and_replacement_does_not_revive_old_assertions(retained, test_client):
    selected = retained
    async with selected.sessions() as db:
        with pytest.raises(HTTPException):
            await current(db, selected.actor, **selected.args)
    granted, body, headers = await consent(test_client, selected)
    repeated = await test_client.post(selected.path + "/context-reuse-authorizations", json=body, headers=headers)
    assert repeated.status_code == 200 and repeated.json() == granted.json()
    async with selected.sessions() as db:
        run, publication = await current(db, selected.actor, **selected.args)
        claims = claims_for(selected.actor, run, publication, action="read")
        assert await authorize_assertion(claims, selected.sessions)
        assert (await db.get(CredentialServiceDelegation, selected.grant.id)).expires_at < datetime.now(UTC).replace(tzinfo=None)
        assert (await db.get(Binding, (run.tenant_id, run.binding_id))).generation == 2
        audit = (await db.scalars(select(AuditLog).where(AuditLog.event_type == "security_result_reuse_authorized"))).all()
        assert len(audit) == 1 and audit[0].details["reason"] == body["reason"]
        assert len((await db.scalars(select(AssessmentResult))).all()) == 1
        assert len((await db.scalars(select(Publication))).all()) == 1
    path = selected.path + "/context-reuse-authorizations/" + granted.json()["authorization_id"]
    revoked = await test_client.delete(path, headers={"If-Match": granted.headers["etag"]})
    assert revoked.status_code == 200 and revoked.json()["revoked_at"]
    assert not await authorize_assertion(claims, selected.sessions)
    assert (await test_client.post(selected.path + "/context-reuse-authorizations", json=body, headers=headers)).status_code == 409
    await consent(test_client, selected, key="fresh_security_reuse_02")
    assert not await authorize_assertion(claims, selected.sessions)


@pytest.mark.parametrize(
    "changed",
    [
        "membership",
        "relationship",
        "source",
        "product",
        "project",
        "owner",
        "product_owner",
        "binding",
        "result",
        "native",
        "publication",
        "receipt",
        "invalidation",
        "expiry",
        "grant",
        "parent",
        "journal",
        "source_retention",
    ],
)
async def test_stale_session_and_signed_callback_recheck_every_release(retained, test_client, changed):
    selected = retained
    await consent(test_client, selected)
    async with selected.sessions() as stale:
        run, publication = await current(stale, selected.actor, **selected.args)
        claims = claims_for(selected.actor, run, publication, action="read")
        async with selected.sessions() as db:
            if changed == "membership":
                await db.execute(delete(TeamMembership).where(TeamMembership.user_id == selected.actor.user_id))
            elif changed == "relationship":
                await db.execute(update(ProductProjectBinding).values(relationship_revision=2))
            elif changed == "source":
                await db.execute(update(ProductSourceBinding).values(status="revoked"))
            elif changed in {"product", "project"}:
                await db.execute(update(Product if changed == "product" else Project).values(archived_at=datetime.now(UTC)))
            elif changed == "owner":
                await db.execute(update(Configuration).values(owner_id="foreign-owner"))
            elif changed == "product_owner":
                await db.execute(update(Product).values(owner_user_id="another-owner"))
            elif changed == "binding":
                await db.execute(update(Binding).values(generation=3))
            elif changed in {"result", "native"}:
                cls = ResultDetail if changed == "result" else AssessmentResult
                row = await db.get(cls, (run.tenant_id, "fixture-result"))
                row.payload = {**row.payload, "finding_count": 2}
            elif changed in {"publication", "receipt", "invalidation"}:
                row = await db.get(Publication, (run.tenant_id, publication.publication_id))
                if changed == "publication":
                    row.payload = {**row.payload, "claims": [{"claim": "different"}]}
                    row.contribution_hash = digest(row.payload)
                elif changed == "receipt":
                    row.receipt = {**row.receipt, "receipt_id": "replacement-receipt"}
                else:
                    row.invalidation_watermark = 1
            elif changed == "source_retention":
                db.add(
                    SourceRetention(
                        tenant_id=run.tenant_id,
                        run_id=run.run_id,
                        project_id=run.project_id,
                        artifact_id="retained-source",
                        artifact_ref={},
                        reason="test",
                        required_until=datetime.now(UTC),
                        policy_expires_at=datetime.now(UTC),
                        revoked_at=datetime.now(UTC),
                    )
                )
            elif changed == "expiry":
                await db.execute(update(ProductOperation).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
            elif changed in {"grant", "parent"}:
                row = await db.get(CredentialServiceDelegation, selected.grant.id if changed == "grant" else selected.parent.id)
                row.revoked_at = datetime.now(UTC)
            else:
                row = await db.scalar(select(ProductOperation))
                row.request_hash = "b" * 64
            await db.commit()
        with pytest.raises(HTTPException):
            await current(stale, selected.actor, **selected.args)
        assert not await authorize_assertion(claims, selected.sessions)


async def test_consent_does_not_authorize_an_unknown_task_or_execution(retained, test_client):
    selected = retained
    await consent(test_client, selected)
    async with selected.sessions() as db:
        with pytest.raises(HTTPException):
            await current(db, selected.actor, **{**selected.args, "action": "use", "task_id": "unknown-task"})
        with pytest.raises(HTTPException):
            await current(db, selected.actor, **{**selected.args, "action": "admit"})
        with pytest.raises(HTTPException):
            await current(db, selected.actor.model_copy(update={"account_type": "service"}), **selected.args)


async def test_review_preconditions_and_single_active_consent(retained, test_client):
    selected = retained
    preview = await test_client.get(selected.path + "/context-reuse-scope")
    body = {
        "scope_digest": preview.json()["scope_digest"],
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        "reason": "Owner request",
    }
    path = selected.path + "/context-reuse-authorizations"
    assert (await test_client.post(path, json=body)).status_code == 428
    headers = {"If-Match": '"' + "0" * 64 + '"', "Idempotency-Key": "review_precondition_01"}
    assert (await test_client.post(path, json=body, headers=headers)).status_code == 412
    headers["If-Match"] = preview.headers["etag"]
    for expiry in (datetime.now(UTC) - timedelta(seconds=1), datetime.now(UTC) + timedelta(days=2)):
        assert (await test_client.post(path, json={**body, "expires_at": expiry.isoformat()}, headers=headers)).status_code == 422
    granted, body, headers = await consent(test_client, selected)
    assert (await test_client.post(path, json={**body, "reason": "different"}, headers=headers)).status_code == 409
    assert (await test_client.post(path, json=body, headers={**headers, "Idempotency-Key": "second_active_key_02"})).status_code == 409
    assert (await test_client.get(path)).json()["items"] == [granted.json()]
    assert (await test_client.get(selected.path.replace("/security/", "/finops/") + "/context-reuse-scope")).status_code == 422


async def test_original_nullable_run_scope_uses_immutable_admission_scope(retained, test_client):
    selected = retained
    async with selected.sessions() as db:
        from l5_services.models.run import Run

        run = await db.get(Run, (selected.run.tenant_id, selected.run.run_id))
        run.scope = None
        await db.commit()
    await consent(test_client, selected)
    async with selected.sessions() as db:
        run, publication = await current(db, selected.actor, **selected.args)
        assert run.scope is None
        assert await authorize_assertion(claims_for(selected.actor, run, publication, action="read"), selected.sessions)
