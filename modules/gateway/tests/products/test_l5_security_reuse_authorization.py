"""Exact result consent must not revive execution or bypass current source rights."""

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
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
    publication.receipt = {**publication.receipt, "record_refs": [payload["result_ref"]], "contribution_hash": publication.contribution_hash}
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


async def test_security_consent_survives_release_fence_but_revocation_does_not(retained, test_client):
    from src.knowledge.product_explain import _fence_service_authority

    selected = retained
    granted, _, _ = await consent(test_client, selected)
    cited = [{"source_id": selected.publication.publication_id}]
    async with selected.sessions() as db:
        await _fence_service_authority(db, selected.actor, selected.run.product_id, cited)
    revoked = await test_client.delete(
        selected.path + "/context-reuse-authorizations/" + granted.json()["authorization_id"],
        headers={"If-Match": granted.headers["etag"]},
    )
    assert revoked.status_code == 200
    async with selected.sessions() as db:
        with pytest.raises(HTTPException):
            await _fence_service_authority(db, selected.actor, selected.run.product_id, cited)


@pytest.fixture
async def prepared_reader(retained, test_client):
    from src.tasks.product_evidence_identity import TaskEvidenceReader

    selected = retained
    granted, _, _ = await consent(test_client, selected)
    reader = TaskEvidenceReader(
        user_id=selected.actor.user_id,
        org_id=selected.actor.org_id,
        product_id=selected.run.product_id,
        package_id=str(uuid4()),
        package_actor_id=selected.actor.user_id,
        package_digest="b" * 64,
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    async with selected.sessions() as db:
        db.add(
            ProductOperation(
                tenant_id=reader.org_id,
                id=reader.package_id,
                actor_id=reader.user_id,
                product_id=reader.product_id,
                project_id=selected.run.project_id,
                operation="prepareTaskContext",
                key_hash="c" * 64,
                request_hash=reader.package_digest,
                request={"task_id": "source-task"},
                state="succeeded",
                expires_at=reader.expires_at,
                receipt={"content": {"evidence": [{"kind": "service", "source_id": selected.publication.publication_id}]}},
            )
        )
        await db.commit()
    return selected, reader, granted


@pytest.mark.parametrize("changed", ["owner", "reader", "product", "digest", "expiry", "evidence", "revoked", "consent"])
async def test_package_reader_and_signed_callbacks_are_read_only_and_revalidated(prepared_reader, test_client, changed):
    from src.knowledge.product_explain import _fence_service_authority
    from src.l5_integration import GatewayConfigurationBackend
    from src.l5_security_reuse_authorization import selection

    selected, reader, granted = prepared_reader
    async with selected.sessions() as db:
        run, publication = await current(db, reader, **selected.args)
        claims = claims_for(reader, run, publication, action="read")
        assert claims["actor"]["auth_source"] == "task_evidence"
        assert await authorize_assertion(claims, selected.sessions)
        await _fence_service_authority(db, reader, reader.product_id, [{"source_id": publication.publication_id}])
        for action in ("use", "admit", "invalidate"):
            with pytest.raises(HTTPException):
                await current(db, reader, **{**selected.args, "action": action})
        with pytest.raises(HTTPException):
            await selection(GatewayConfigurationBackend(db, reader), run.product_id, run.project_id, publication.result_id)
        # The internal identity cannot be reproduced by adding a string to an ordinary token.
        with pytest.raises(HTTPException):
            await current(db, selected.actor.model_copy(update={"auth_source": "task_evidence"}), **selected.args)
    async with selected.sessions() as db:
        row = await db.get(ProductOperation, (reader.org_id, reader.package_id))
        if changed == "owner":
            row.actor_id = "different-owner"
        elif changed == "reader":
            claims["actor"]["user_id"] = "different-reader"
        elif changed == "product":
            row.product_id = "different-product"
        elif changed == "digest":
            row.request_hash = "d" * 64
        elif changed == "expiry":
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        elif changed == "evidence":
            row.receipt = {"content": {"evidence": []}}
        elif changed == "revoked":
            row.state = "revoked"
        else:
            row = await db.get(ProductOperation, (reader.org_id, granted.json()["authorization_id"]))
            row.state = "revoked"
        await db.commit()
    assert not await authorize_assertion(claims, selected.sessions)


async def test_package_author_never_becomes_the_current_result_reader(prepared_reader):
    selected, reader, _ = prepared_reader
    async with selected.sessions() as db:
        row = await db.get(ProductOperation, (reader.org_id, reader.package_id))
        row.actor_id = "another-preparing-author"
        await db.commit()
    reader = reader.model_copy(update={"package_actor_id": "another-preparing-author"})
    async with selected.sessions() as db:
        run, publication = await current(db, reader, **selected.args)
        assert await authorize_assertion(claims_for(reader, run, publication, action="read"), selected.sessions)
        with pytest.raises(HTTPException):
            await current(db, reader.model_copy(update={"user_id": "another-preparing-author"}), **selected.args)


async def test_actual_task_artifact_revalidates_security_through_explain_and_consumer(retained, test_client, monkeypatch, db_session):
    from src.internal import l5_consumer_routes
    from src.knowledge import product_explain
    from src.knowledge.product_prepare import build_package
    from src.tasks.errors import TaskApiError
    from src.tasks.product_artifact_access import require_current_product_artifact

    selected = retained
    # The real retained result has nine findings and a 34 KB summary. A single
    # indivisible claim was silently omitted from the 8 KB prepared package.
    findings = [{"finding_id": str(index), "description": str(index) + "x" * 3800} for index in range(9)]
    selected.publication.payload = {**selected.publication.payload, "claims": findings}
    selected.publication.contribution_hash = digest(selected.publication.payload)
    selected.publication.receipt = {**selected.publication.receipt, "contribution_hash": selected.publication.contribution_hash}
    await db_session.commit()
    granted, _, _ = await consent(test_client, selected)
    calls = []

    async def transport(claims, *, method, path, body, sessions):
        # Only the network is substituted. Both the request reader and callback
        # execute their real current-authority and package checks.
        assert method == "GET" and not body
        assert await authorize_assertion(claims, sessions)
        calls.append(claims["actor"]["auth_source"])
        return 200, {**selected.publication.payload, "contribution_hash": selected.publication.contribution_hash}

    monkeypatch.setattr(l5_consumer_routes, "get_session_factory", lambda: selected.sessions)
    monkeypatch.setattr(l5_consumer_routes, "send_to_consumer", transport)

    async def no_guides(*args, **kwargs):
        return []

    monkeypatch.setattr(product_explain, "read_guides", no_guides)

    class GatewayDatabase:
        """Adapt only PostgreSQL's raw enumeration query for SQLite fixtures."""

        def __init__(self, db):
            self.db = db

        def __getattr__(self, name):
            return getattr(self.db, name)

        async def execute(self, statement, *args, **kwargs):
            from sqlalchemy.sql.elements import TextClause

            if isinstance(statement, TextClause) and "SELECT publication_id FROM l5_service_publications" in str(statement):
                return [SimpleNamespace(publication_id=selected.publication.publication_id)]
            return await self.db.execute(statement, *args, **kwargs)

    async def empty_assets(*args, **kwargs):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))

    async with selected.sessions() as db:
        evidence = product_explain._cite(
            await product_explain._service_claims(GatewayDatabase(db), selected.actor, selected.run.product_id, lock=True)
        )
    assert len(evidence) == 9 and all(claim["kind"] == "service" for claim in evidence)
    package = build_package(
        task_id="source-task",
        product_id=selected.run.product_id,
        claims=evidence,
        constraints={},
        configuration_revision=1,
        max_tokens=8192,
        model_token_limit=8192,
    )
    payload = package["content"]
    assert 0 < len(payload["evidence"]) < len(findings)
    assert payload["omissions"]["budget"] == len(findings) - len(payload["evidence"])
    for claim in payload["evidence"]:
        excerpt = json.loads(claim["text"])
        assert excerpt["finding_count"] == len(findings)
        assert excerpt["findings"] == [findings[excerpt["finding_index"] - 1]]
        assert claim["source_id"] == selected.publication.publication_id
        assert claim["native_citation"] == f"security_result:{selected.publication.result_id}@{selected.publication.result_version}"
    content = json.dumps(package, sort_keys=True, separators=(",", ":")).encode()
    assert len(content) <= 8192
    record = SimpleNamespace(artifact_id="fixture-artifact", content_type="application/json", owner_principal_id="human:" + selected.actor.user_id)
    bound = {
        "artifact_id": record.artifact_id,
        "content_sha256": hashlib.sha256(content).hexdigest(),
        "package_id": package["package_id"],
        "product_id": payload["product_id"],
        "source_task_id": payload["task_id"],
        "source_revisions": payload["source_revisions"],
        "configuration_revision": 1,
        "expires_at": package["expires_at"],
    }
    task = {
        "scope": {"tenant": selected.actor.org_id, "canonical_principal": record.owner_principal_id},
        "product_id": payload["product_id"],
        "input_payload": {"inputs": {"product_context": bound}},
    }
    async with selected.sessions() as db:
        db.add(
            ProductOperation(
                tenant_id=selected.actor.org_id,
                id=package["package_id"],
                actor_id=selected.actor.user_id,
                product_id=payload["product_id"],
                project_id=selected.run.project_id,
                operation="prepareTaskContext",
                key_hash="f" * 64,
                request_hash=package["digest"],
                request={"task_id": payload["task_id"]},
                receipt=package,
                expires_at=datetime.fromisoformat(package["expires_at"]),
                state="succeeded",
            )
        )
        await db.commit()
    async with selected.sessions() as db:
        await require_current_product_artifact(GatewayDatabase(db), SimpleNamespace(execute=empty_assets), task, record, content)
    assert "task_evidence" in calls
    revoked = await test_client.delete(
        selected.path + "/context-reuse-authorizations/" + granted.json()["authorization_id"],
        headers={"If-Match": granted.headers["etag"]},
    )
    assert revoked.status_code == 200
    async with selected.sessions() as db:
        with pytest.raises(TaskApiError):
            await require_current_product_artifact(GatewayDatabase(db), SimpleNamespace(execute=empty_assets), task, record, content)
