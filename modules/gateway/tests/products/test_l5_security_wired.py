"""Security admission uses Product, setup, run and delegation rows without allow callbacks."""

import asyncio
import io
import json
import zipfile
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import pytest
from fastapi import HTTPException, Request
from l5_services import runtime
from l5_services.adapters.security.binding import SecurityBindingAdapter
from l5_services.api.bindings import _intent_hash
from l5_services.api.configuration import view
from l5_services.models.attempt import WorkerAttempt
from l5_services.models.base import Base as L5Base
from l5_services.models.binding import Binding
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.evidence import AssessmentResult
from l5_services.models.preparation import AdmissionPreparation
from l5_services.models.receipt import RunReceipt
from l5_services.models.run import Run
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from l5_services.models.work import Work
from l5_services.product_client import ProductClient
from l5_services.security_registration import current_registration
from l5_services.source_manifest import materialize_inputs
from l5_services.workers.execution import AuthorityRevoked, load_service
from l5_services.workers.relay import repair_once
from sqlalchemy import delete, select

from src.auth.aws_connection_authority import connection_binding
from src.internal import assume_role_routes
from src.internal.assume_role_routes import get_secrets_manager
from src.internal.auth_deps import verify_internal_or_irsa
from src.internal.l5_credential_routes import ConnectionRef, CredentialSessionRequest, get_l5_work_authorizer
from src.internal.sts_assume_service import AssumeRoleResult
from src.l5_integration import GatewayConfigurationBackend
from src.products.models import ProductProjectBinding, ProductSourceBinding, ProductSourceSnapshot
from src.products.source_capture import SnapshotObjects, get_snapshot_objects
from src.products.source_snapshots import ArtifactRef, CapturedSource
from src.shared.models.vault import ChannelTenantMap, CredentialServiceDelegation, UserCredential
from tests.products.test_i01 import HEADERS, REQUEST


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider_boundary",
    [
        "accepted",
        "draft_selection",
        "revoked",
        "foreign_product",
        "foreign_connection",
        "expired_grant",
        "expired_lease",
        "stale_fence",
        "revoked_after_session",
        "expired_after_session",
        "stale_after_session",
    ],
)
async def test_mounted_security_code_review_admission(test_client, test_engine, db_session, app, source_member, monkeypatch, provider_boundary):
    async with test_engine.begin() as connection:
        await connection.run_sync(L5Base.metadata.create_all)
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    assert created.status_code == 201, created.text
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    monkeypatch.setenv("ADP_GATEWAY_ACCOUNT_ID", "999999999999")
    tenant_id, owner_id = source_member.org_id, source_member.user_id
    now = datetime.now(UTC)
    source_sha = "a" * 40
    mapping = ChannelTenantMap(org_id=tenant_id, provider="github", provider_scope_id="example-team", installation_id="17", ownership_disputed=False)
    credential = UserCredential(
        org_id=tenant_id,
        user_id=owner_id,
        agent_consent=True,
        service="aws",
        credential_type="aws_role",
        label="offline-role",
        secret_arn="offline-secret",
        aws_external_id="offline-external-id",
        aws_verified_at=now,
        aws_verification_attempt="verification-one",
        aws_verified_version_id="version-one",
        scopes={"account_id": "123456789012", "role_arn": "arn:aws:iam::123456789012:role/Selected", "source": "imported_role", "status": "verified"},
    )
    db_session.add_all([mapping, credential])
    await db_session.flush()
    credential.aws_verified_binding = connection_binding(credential)
    source = {
        "tenant_id": tenant_id,
        "project_id": project_id,
        "source_connection_id": mapping.id,
        "record_type": "repository_commit",
        "record_id": "repo-one",
        "record_revision": source_sha,
    }
    draft_source = {**source, "record_type": "repository", "record_revision": "discovery-v1"} if provider_boundary == "draft_selection" else source
    connection_ref = {
        "tenant_id": tenant_id,
        "project_id": project_id,
        "source_connection_id": credential.id,
        "record_type": "connection",
        "record_id": credential.id,
        "record_revision": "version-one",
    }
    db_session.add(
        ProductSourceBinding(
            tenant_id=tenant_id,
            project_id=project_id,
            kind="repository",
            provider="github",
            installation_id=mapping.id,
            namespace="example-team",
            native_id="repo-one",
            desired={"source_revision": source_sha},
            observed={"source_revision": source_sha},
            status="healthy",
        )
    )
    db_session.add(
        ProductSourceBinding(
            tenant_id=tenant_id,
            project_id=project_id,
            credential_id=credential.id,
            kind="environment",
            provider="aws",
            namespace="selected-account",
            native_id="us-east-1",
            desired={"region": "us-east-1"},
            observed={"source_revision": "version-one"},
            status="healthy",
        )
    )
    relationship = await db_session.scalar(
        select(ProductProjectBinding).where(
            ProductProjectBinding.product_id == product_id, ProductProjectBinding.project_id == project_id, ProductProjectBinding.valid_to.is_(None)
        )
    )
    configuration = Configuration(
        tenant_id=tenant_id,
        configuration_id="security-config",
        product_id=product_id,
        project_id=project_id,
        service_id="security",
        owner_id=owner_id,
        relationship_revision=str(relationship.relationship_revision),
        current_revision=1,
        handoff_state="linked",
    )
    trigger = {
        "trigger_id": "manual-review",
        "kind": "manual",
        "enabled": True,
        "capability": "code_review",
        "binding_id": "security-space",
        "source_refs": [draft_source],
    }
    settings = {
        "service_id": "security",
        "enabled": True,
        "capabilities": ["code_review"],
        "connection_ref": connection_ref,
        "source_refs": [draft_source],
        "profile_ref": source,
        "triggers": [trigger],
        "region": "us-east-1",
        "purpose": "Review",
        "classification": "internal",
        "visibility": "only_me",
        "limits": {"deadline_seconds": 3600},
    }
    version = ConfigurationVersion(
        tenant_id=tenant_id,
        configuration_id="security-config",
        revision=1,
        settings=settings,
        inherited_fields=[],
        gaps=["execution_delegation"],
        state="needs_input",
        hash="b" * 64,
    )
    scope = view(configuration, version)["scope"]
    native_ref = {**connection_ref, "record_type": "security_space", "record_id": "space-one", "record_revision": now.isoformat()}
    identity = {"account_id": "123456789012", "role_arn": credential.scopes["role_arn"], "region": "us-east-1", "verified_at": now.isoformat()}

    class Native:
        def batch_get_agent_spaces(self, **kwargs):
            assert kwargs["agentSpaceIds"] == ["space-one"]
            return {
                "agentSpaces": [
                    {
                        "agentSpaceId": "space-one",
                        "createdAt": now,
                        "awsResources": {
                            "iamRoles": ["arn:aws:iam::123456789012:role/SourceReader"],
                            "s3Buckets": ["arn:aws:s3:::example-source-staging"],
                        },
                    }
                ]
            }

    readback = await SecurityBindingAdapter(Native(), identity).read(native_ref, identity)
    binding = Binding(
        tenant_id=tenant_id,
        binding_id="security-space",
        configuration_id=configuration.configuration_id,
        product_id=product_id,
        project_id=project_id,
        service_id="security",
        scope=scope,
        revision=1,
        generation=2,
        state=readback["state"],
        ownership="managed",
        connection_ref=connection_ref,
        connection_key="c" * 64,
        native_resource_ref=native_ref,
        native_key="d" * 64,
        provider_identity=identity,
        readiness=readback["readiness"],
        gaps=readback["gaps"],
    )
    template = CredentialServiceDelegation(
        tenant_id=tenant_id,
        credential_id=credential.id,
        service_id="l5-worker",
        product_id=product_id,
        project_id=project_id,
        created_by=owner_id,
        operations=["product:read", "source:pin", "source:read", "credential:session"],
        sources=[{**connection_ref, "record_type": "credential"}, source],
        capabilities=["code_review"],
        visibility="only_me",
        revision=1,
        binding_generation=2,
        expires_at=now + timedelta(hours=3),
    )
    db_session.add_all([configuration, version, binding, template])
    await db_session.commit()

    async def owned(*args, **kwargs):
        return None

    monkeypatch.setattr("src.products.source_routes.assert_installation_owned_by", owned)
    monkeypatch.setattr("src.product_onboarding.source_discovery.assert_installation_owned_by", owned)
    source_file = b"def checked(): return True\n"
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("src/main.py", source_file)
    source_bytes = archive.getvalue()
    listing = json.dumps(
        {
            "source_ref": source,
            "exclusions": [],
            "files": [{"source_ref": source, "path": "src/main.py", "sha256": sha256(source_file).hexdigest(), "bytes": len(source_file)}],
        }
    ).encode()
    content = ArtifactRef(
        artifact_id="products/source-snapshots/offline-content",
        version="v1",
        media_type="application/zip",
        bytes=len(source_bytes),
        sha256=sha256(source_bytes).hexdigest(),
    )
    manifest = ArtifactRef(
        artifact_id="products/source-snapshots/offline-manifest",
        version="v1",
        media_type="application/json",
        bytes=len(listing),
        sha256=sha256(listing).hexdigest(),
    )
    objects = SnapshotObjects(MagicMock(), "fictional-snapshot-bucket")
    objects.s3.get_object.side_effect = lambda **kwargs: {
        "Body": io.BytesIO({content.artifact_id: source_bytes, manifest.artifact_id: listing}[kwargs["Key"]])
    }
    app.dependency_overrides[get_snapshot_objects] = lambda: objects
    capture = AsyncMock(
        side_effect=lambda selected, mapping, body, objects: CapturedSource(
            source_ref=body.source_ref,
            exclusions=body.exclusions,
            file_count=1,
            expires_at=body.retain_until + timedelta(minutes=1),
            content=content,
            file_manifest=manifest,
        )
    )
    monkeypatch.setattr("src.products.l5_admission_capture.capture_source", capture)
    monkeypatch.setattr("src.products.l5_admission_capture.get_snapshot_objects", lambda: objects)
    backend = GatewayConfigurationBackend(db_session, source_member, publish=AsyncMock())
    run_input = {
        "service_id": "security",
        "configuration_revision": 1,
        "binding_id": "security-space",
        "capability": "code_review",
        "sources": [source],
    }
    run = await backend.submit(product_id, project_id, "security", run_input, "review-once")
    async with backend.sessions() as independent:
        durable = await independent.get(Run, (tenant_id, run.run_id))
        work = await independent.scalar(select(Work).where(Work.run_id == run.run_id))
        snapshot = await independent.scalar(
            select(ProductSourceSnapshot).where(ProductSourceSnapshot.delegation_id == durable.admission["delegation_id"])
        )
        receipt = await independent.get(RunReceipt, (tenant_id, product_id, project_id, "security", owner_id, "submit", "review-once"))
        preparation = await independent.get(AdmissionPreparation, (tenant_id, product_id, project_id, "security", owner_id, "submit", "review-once"))
        assert work is not None and snapshot is not None and receipt is not None and preparation is not None
        assert durable.admission["source_registration"]["bucket"] == "example-source-staging"
        assert durable.admission["source_snapshots"][0]["snapshot_id"] == snapshot.id
        child = await independent.get(CredentialServiceDelegation, durable.admission["delegation_id"])
        assert child.parent_delegation_id == template.id and child.operation_id is None
    work = await db_session.get(Work, (tenant_id, work.work_id))
    work.lease_owner = "offline-worker"
    work.lease_until = datetime.now(UTC) + timedelta(seconds=45)
    work.fence = 1
    await db_session.commit()
    child = await db_session.get(CredentialServiceDelegation, run.admission["delegation_id"])
    request = CredentialSessionRequest(
        delegation_id=child.id,
        delegation_revision=child.revision,
        operation_id=run.run_id,
        attempt_id=work.work_id,
        connection_ref=ConnectionRef.model_validate(source),
    )
    permit = await get_l5_work_authorizer(db_session)(child, request)
    assert permit.admitted_source_snapshot_ids == frozenset({snapshot.id})
    assert (child.operation_id, child.attempt_id, child.lease_fence) == (run.run_id, work.work_id, 1)
    db_session.add(
        WorkerAttempt(
            tenant_id=tenant_id,
            attempt_id="offline-attempt",
            run_id=run.run_id,
            operation="submit",
            first_work_id=work.work_id,
            first_fence=work.fence,
            idempotency_token="c" * 64,
            input_hash="d" * 64,
            started_at=now,
            status="prepared",
        )
    )
    await db_session.commit()
    service = source_member.model_copy(
        update={
            "user_id": "iam-agent:l5-worker",
            "agent_registry_id": "l5-worker",
            "org_id": "platform-service",
            "account_type": "service",
            "auth_source": "iam",
            "scope": "internal",
            "credential_scopes": ["l5:credential-session"],
        }
    )

    async def authenticated(request: Request):
        request.state.token_context = service

    app.dependency_overrides[verify_internal_or_irsa] = authenticated
    manager = MagicMock()
    manager.current_version_id.return_value = "version-one"
    manager.get_secret_at_version.return_value = (
        json.dumps(
            {
                "role_arn": credential.scopes["role_arn"],
                "external_id": "offline-external-id",
                "account_id": "123456789012",
                "default_region": "us-east-1",
            }
        ),
        "version-one",
    )
    app.dependency_overrides[get_secrets_manager] = lambda: manager
    assumed = Mock(
        return_value=AssumeRoleResult(
            access_key_id="offline-access",
            secret_access_key="offline-secret",
            session_token="offline-token",
            expiration=(datetime.now(UTC) + timedelta(seconds=900)).isoformat(),
            region="us-east-1",
            profile_name="offline-profile",
        )
    )
    monkeypatch.setattr(assume_role_routes, "assume_role", assumed)
    monkeypatch.setattr("src.internal.l5_credential_routes.verify_assumed_session", AsyncMock(return_value=identity))
    credential_request = request.model_copy(
        update={
            "connection_ref": ConnectionRef.model_validate({**connection_ref, "record_type": "credential"}),
            "lease_owner": work.lease_owner,
            "lease_fence": work.fence,
        }
    )
    foreign_owner = credential_request.model_copy(update={"lease_owner": "foreign-worker"})
    denied = await test_client.post("/internal/v1/l5/credential-session", json=foreign_owner.model_dump())
    assert denied.status_code == 409 and assumed.call_count == 0
    delivered = await test_client.post("/internal/v1/l5/credential-session", json=credential_request.model_dump())
    assert delivered.status_code == 200, delivered.text
    lease_end = work.lease_until.replace(tzinfo=UTC)
    assert datetime.fromisoformat(delivered.json()["expires_at"].replace("Z", "+00:00")) <= lease_end
    assert assumed.call_args.kwargs["session_duration_seconds"] == 900
    policy = json.loads(assumed.call_args.kwargs["session_policy"])
    assert policy["Statement"][1]["Resource"] == "arn:aws:s3:::example-source-staging/security-agent/source/*"
    assert all(statement["Condition"]["DateLessThan"]["aws:CurrentTime"] == lease_end.isoformat() for statement in policy["Statement"])
    replay = await backend.submit(product_id, project_id, "security", run_input, "review-once")
    assert replay.run_id == run.run_id and capture.await_count == 1
    work.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    expired = await test_client.post("/internal/v1/l5/credential-session", json=credential_request.model_dump())
    assert expired.status_code == 409 and assumed.call_count == 1
    work.lease_owner = "replacement-worker"
    work.lease_until = datetime.now(UTC) + timedelta(seconds=45)
    work.fence = 2
    await db_session.commit()
    stale = await test_client.post("/internal/v1/l5/credential-session", json=credential_request.model_dump())
    assert stale.status_code == 409 and assumed.call_count == 1
    renewed_request = credential_request.model_copy(update={"lease_owner": work.lease_owner, "lease_fence": work.fence})
    renewed = await test_client.post("/internal/v1/l5/credential-session", json=renewed_request.model_dump())
    assert renewed.status_code == 200, renewed.text
    await db_session.refresh(child)
    assert assumed.call_count == 2 and child.lease_fence == 2
    assert json.loads(assumed.call_args.kwargs["session_policy"])["Statement"][0]["Condition"]["DateLessThan"] == {
        "aws:CurrentTime": work.lease_until.replace(tzinfo=UTC).isoformat()
    }
    assert run.admission["source_snapshots"][0]["snapshot_id"] == snapshot.id
    source_client = ProductClient(test_client, child.id)
    source_request = {
        "delegation_id": child.id,
        "delegation_revision": child.revision,
        "operation_id": run.run_id,
        "attempt_id": work.work_id,
        "lease_fence": work.fence,
        "lease_owner": work.lease_owner,
    }
    assert await source_client.read_source(product_id, project_id, snapshot.id, source_request) == run.admission["source_snapshots"][0]
    assert await source_client.read_source_manifest(product_id, project_id, snapshot.id, source_request) == listing
    received = b"".join([chunk async for chunk in source_client.stream_source(product_id, project_id, snapshot.id, source_request)])
    assert received == source_bytes
    work.lease_owner = "later-worker"
    work.lease_until = datetime.now(UTC) + timedelta(seconds=45)
    work.fence = 3
    await db_session.commit()
    with pytest.raises(httpx.HTTPStatusError) as old_source:
        await source_client.read_source(product_id, project_id, snapshot.id, source_request)
    assert old_source.value.response.status_code == 409
    next_request = {**source_request, "lease_owner": work.lease_owner, "lease_fence": work.fence}
    assert await source_client.read_source(product_id, project_id, snapshot.id, next_request) == run.admission["source_snapshots"][0]
    await db_session.refresh(child)
    assert child.lease_fence == 3 and run.admission["source_snapshots"][0]["snapshot_id"] == snapshot.id

    class OfflineArchiveStore:
        content = None

        async def put_archive(self, run_id, content):
            assert run_id == run.run_id
            self.content = content
            return {
                "artifact_id": "offline-worker-archive",
                "version": "v1",
                "sha256": sha256(content).hexdigest(),
                "media_type": "application/zip",
                "bytes": len(content),
            }

        async def get_archive(self, run_id, reference):
            assert run_id == run.run_id and reference["sha256"] == sha256(self.content).hexdigest()
            return self.content

    archive_store = OfflineArchiveStore()
    materialized, inputs = await materialize_inputs(
        run,
        SimpleNamespace(work_id=work.work_id, fence=work.fence, owner=work.lease_owner),
        source_client,
        archive_store=archive_store,
        now=datetime.now(UTC),
    )
    assert inputs == [source_bytes]
    assert materialized["source_snapshot_ids"] == [snapshot.id]
    assert materialized["files"][0]["sha256"] == sha256(source_file).hexdigest()
    followup = Work(
        tenant_id=tenant_id,
        work_id="followup-work",
        run_id=run.run_id,
        kind="submit",
        generation=1,
        step=1,
        due_at=datetime.now(UTC),
        lease_owner="followup-worker",
        lease_until=datetime.now(UTC) + timedelta(seconds=45),
        fence=1,
    )
    db_session.add(followup)
    await db_session.commit()
    followup_request = {**next_request, "attempt_id": followup.work_id, "lease_owner": followup.lease_owner, "lease_fence": followup.fence}
    with pytest.raises(httpx.HTTPStatusError) as overlapping:
        await source_client.read_source(product_id, project_id, snapshot.id, followup_request)
    assert overlapping.value.response.status_code == 409 and child.attempt_id == work.work_id
    work.completed_at = datetime.now(UTC)
    await db_session.commit()
    with pytest.raises(httpx.HTTPStatusError) as completed_source:
        await source_client.read_source(product_id, project_id, snapshot.id, next_request)
    assert completed_source.value.response.status_code in {403, 404, 409}
    assert await source_client.read_source(product_id, project_id, snapshot.id, followup_request) == run.admission["source_snapshots"][0]
    await db_session.refresh(child)
    assert child.attempt_id == followup.work_id and child.lease_fence == 1
    followup_session = credential_request.model_copy(
        update={"attempt_id": followup.work_id, "lease_owner": followup.lease_owner, "lease_fence": followup.fence}
    )
    delivered_followup = await test_client.post("/internal/v1/l5/credential-session", json=followup_session.model_dump())
    assert delivered_followup.status_code == 200, delivered_followup.text
    assert assumed.call_count == 3
    assert run.manifest is None
    followup.kind = "execute"
    followup.lease_owner = None
    followup.lease_until = None
    await db_session.execute(delete(WorkerAttempt).where(WorkerAttempt.run_id == run.run_id))
    await db_session.commit()

    test_loop = asyncio.get_running_loop()

    async def change_authority_after_session():
        async with backend.sessions() as independent:
            if provider_boundary == "revoked_after_session":
                parent = await independent.get(CredentialServiceDelegation, template.id)
                parent.revoked_at = datetime.now(UTC)
            else:
                claimed = await independent.scalar(select(Work).where(Work.run_id == run.run_id, Work.kind == "submit"))
                if provider_boundary == "expired_after_session":
                    claimed.lease_until = clock["now"] - timedelta(seconds=1)
                else:
                    claimed.fence += 1
                    claimed.lease_owner = "replacement-worker"
            await independent.commit()

    class OfflineReview:
        started = 0
        effects = []

        def batch_get_agent_spaces(self, **kwargs):
            assert kwargs["agentSpaceIds"] == ["space-one"]
            if provider_boundary in {"revoked_after_session", "expired_after_session", "stale_after_session"}:
                asyncio.run_coroutine_threadsafe(change_authority_after_session(), test_loop).result(timeout=10)
            return {
                "agentSpaces": [
                    {
                        "agentSpaceId": "space-one",
                        "name": "review-space",
                        "createdAt": now,
                        "awsResources": {
                            "iamRoles": ["arn:aws:iam::123456789012:role/SourceReader"],
                            "s3Buckets": ["arn:aws:s3:::example-source-staging"],
                        },
                    }
                ]
            }

        def update_agent_space(self, **kwargs):
            assert kwargs["agentSpaceId"] == "space-one"
            self.effects.append("update")
            return {"agentSpaceId": "space-one"}

        def create_code_review(self, **kwargs):
            assert kwargs["agentSpaceId"] == "space-one"
            self.effects.append("create")
            return {"codeReviewId": "review-one"}

        def start_code_review_job(self, **kwargs):
            self.effects.append("start")
            self.started += 1
            return {"codeReviewJobId": "job-one"}

        def batch_get_code_review_jobs(self, **kwargs):
            assert kwargs["codeReviewJobIds"] == ["job-one"]
            return {
                "codeReviewJobs": [
                    {
                        "codeReviewJobId": "job-one",
                        "codeReviewId": "review-one",
                        "status": "COMPLETED",
                        "steps": [{"name": "STATIC_ANALYSIS", "status": "COMPLETED"}],
                    }
                ]
            }

        def list_code_review_job_tasks(self, **kwargs):
            return {"codeReviewJobTaskSummaries": []}

        def list_findings(self, **kwargs):
            assert kwargs["codeReviewJobId"] == "job-one"
            return {"findingsSummaries": []}

    class OfflineStaging:
        content = None

        def put_object(self, **kwargs):
            self.content = kwargs["Body"]
            self.digest = kwargs["Metadata"]["sha256"]

        def head_object(self, **kwargs):
            return {"ContentLength": len(self.content), "Metadata": {"sha256": self.digest}}

    native, staging = OfflineReview(), OfflineStaging()

    messages = []

    async def publish(envelope, delay):
        messages.append(envelope)

    class TakeoverTransport:
        armed = False

        async def post(self, path, json):
            if self.armed and path == "/internal/v1/l5/credential-session":
                self.armed = False
                async with backend.sessions() as independent:
                    competing = await independent.scalar(select(Work).where(Work.work_id == json["attempt_id"]))
                    if provider_boundary == "stale_fence":
                        competing.fence += 1
                        competing.lease_owner = "replacement-worker"
                    else:
                        competing.lease_until = clock["now"] - timedelta(seconds=1)
                    await independent.commit()
            return await test_client.post(path, json=json)

        async def request(self, *args, **kwargs):
            return await test_client.request(*args, **kwargs)

        def stream(self, *args, **kwargs):
            return test_client.stream(*args, **kwargs)

    transport = TakeoverTransport()
    monkeypatch.setenv("L5_WORKER_FACTORY", "l5_services.runtime:factory")
    monkeypatch.setattr(runtime, "_gateway_transport", lambda: transport)
    monkeypatch.setattr(runtime, "_sessions", lambda: backend.sessions)
    monkeypatch.setattr(runtime, "_archive_store", lambda: archive_store)
    monkeypatch.setattr(runtime, "_queue_publisher", lambda: publish)
    monkeypatch.setattr(
        runtime,
        "_provider_session",
        lambda credentials, region: SimpleNamespace(client=lambda service, region_name: {"securityagent": native, "s3": staging}[service]),
    )
    clock = {"now": datetime.now(UTC)}
    worker = load_service()
    worker.clock = lambda: clock["now"]
    worker.adapter.clock = lambda: clock["now"]
    initial_message = {"schema_version": "1.0", "work_id": followup.work_id, "generation": followup.generation}
    assert await worker.execute(initial_message)
    assert not await worker.execute(initial_message)
    assert native.started == 0 and len(messages) == 1
    submit_message = messages.pop()
    if provider_boundary not in {"accepted", "draft_selection"}:
        issued_before_submit = assumed.call_count
        if provider_boundary == "revoked":
            template.revoked_at = datetime.now(UTC)
        elif provider_boundary == "foreign_product":
            child.product_id = "foreign-product"
        elif provider_boundary == "foreign_connection":
            binding.connection_ref = {**binding.connection_ref, "record_id": "foreign-connection"}
        elif provider_boundary == "expired_grant":
            child.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        elif provider_boundary in {"expired_lease", "stale_fence"}:
            transport.armed = True
        await db_session.commit()
        assert await worker.execute(submit_message) is (
            provider_boundary not in {"expired_lease", "stale_fence", "expired_after_session", "stale_after_session"}
        )
        if provider_boundary not in {"expired_lease", "expired_after_session"}:
            assert not await worker.execute(submit_message)
        async with backend.sessions() as independent:
            retained = await independent.get(Run, (tenant_id, run.run_id))
            attempt = (await independent.scalars(select(WorkerAttempt).where(WorkerAttempt.run_id == run.run_id))).one()
            owed = await independent.scalar(select(Work).where(Work.work_id == submit_message["work_id"]))
            results = (await independent.scalars(select(AssessmentResult).where(AssessmentResult.run_id == run.run_id))).all()
            assert attempt.status == "prepared" and results == []
            assert retained.admission["source_snapshots"] == run.admission["source_snapshots"]
            if provider_boundary in {"expired_lease", "stale_fence", "expired_after_session", "stale_after_session"}:
                assert retained.state == "queued" and owed.completed_at is None
            else:
                assert retained.state == "blocked" and retained.provider_state == "unknown"
        expected_sessions = issued_before_submit + int(provider_boundary in {"revoked_after_session", "expired_after_session", "stale_after_session"})
        assert assumed.call_count == expected_sessions and native.effects == [] and staging.content is None
        return
    assert await worker.execute(submit_message)
    assert not await worker.execute(submit_message)
    assert native.started == 1 and len(messages) == 1
    async with backend.sessions() as independent:
        sealed = await independent.get(Run, (tenant_id, run.run_id))
        assert {key: value for key, value in sealed.manifest.items() if key != "sealed_at"} == {
            key: value for key, value in materialized.items() if key != "sealed_at"
        }
        assert sealed.admission["source_snapshots"] == run.admission["source_snapshots"]
    async with backend.sessions() as independent:
        persisted = await independent.get(Run, (tenant_id, run.run_id))
        assert persisted.state == "running" and persisted.native_job_ref["record_id"] == "job-one"
        assert (await independent.scalar(select(WorkerAttempt).where(WorkerAttempt.run_id == run.run_id))).status == "accepted"
        assert (await independent.scalars(select(AssessmentResult).where(AssessmentResult.run_id == run.run_id))).all() == []
    poll_message = messages.pop()
    async with backend.sessions() as independent:
        poll = await independent.scalar(select(Work).where(Work.work_id == poll_message["work_id"]))
        clock["now"] = max(clock["now"], poll.due_at.replace(tzinfo=UTC))
    assert await worker.execute(poll_message)
    assert await worker.execute(messages.pop())
    assert not await worker.execute(submit_message)
    async with backend.sessions() as independent:
        persisted = await independent.get(Run, (tenant_id, run.run_id))
        results = (await independent.scalars(select(AssessmentResult).where(AssessmentResult.run_id == run.run_id))).all()
        assert persisted.state == "succeeded" and persisted.provider_state == "completed"
        attempts = (await independent.scalars(select(WorkerAttempt).where(WorkerAttempt.run_id == run.run_id))).all()
        work_rows = (await independent.scalars(select(Work).where(Work.run_id == run.run_id))).all()
        assert len(results) == 1 and results[0].payload["finding_count"] == 0
        assert len(attempts) == 1 and attempts[0].status == "accepted"
        assert all(item.completed_at is not None for item in work_rows)
    assert native.started == 1 and native.effects == ["update", "create", "start"]
    assert staging.content == archive_store.content

    binding.readiness = [
        {**binding.readiness[0], "registration": {"bucket": "wrong-staging", "service_role": "arn:aws:iam::210987654321:role/Foreign"}}
    ]
    await db_session.commit()
    assert current_registration(binding) is None
    with pytest.raises(HTTPException) as invalid_readback:
        await backend.submit(product_id, project_id, "security", run_input, "another-review")
    assert invalid_readback.value.status_code == 409
    with pytest.raises(HTTPException) as stale_work:
        await get_l5_work_authorizer(db_session)(child, request)
    assert stale_work.value.status_code == 409 and capture.await_count == 1
    binding.readiness = []
    await db_session.commit()
    with pytest.raises(HTTPException) as missing_readback:
        await get_l5_work_authorizer(db_session)(child, request)
    assert missing_readback.value.status_code == 409
    binding.readiness = readback["readiness"]
    if provider_boundary in {"accepted", "draft_selection"}:
        setup = SetupIntent(
            tenant_id=tenant_id,
            operation_id="setup-operation",
            product_id=product_id,
            project_id=project_id,
            service_id="security",
            actor_id=owner_id,
            idempotency_key="setup-key",
            configuration_id=configuration.configuration_id,
            scope=scope,
            request={"action": "check", "configuration_revision": 1, "binding_id": binding.binding_id},
            binding_generation=2,
            authorization={
                "actor_id": owner_id,
                "delegation_id": template.id,
                "delegation_revision": template.revision,
                "authorized_at": now.isoformat(),
            },
            intent_hash="",
        )
        setup.intent_hash = _intent_hash(setup)
        setup_work = SetupWork(
            tenant_id=tenant_id,
            work_id="setup-work",
            operation_id=setup.operation_id,
            generation=1,
            due_at=now,
            lease_owner="setup-worker",
            fence=1,
            lease_until=datetime.now(UTC) + timedelta(seconds=45),
        )
        db_session.add_all(
            [
                setup,
                setup_work,
                BindingOperation(
                    tenant_id=tenant_id,
                    operation_id=setup.operation_id,
                    binding_id=binding.binding_id,
                    action="check",
                    state="accepted",
                    revision=1,
                    gaps=[],
                    attempts=0,
                    reconcile_checks=0,
                ),
            ]
        )
        await db_session.commit()
        setup_request = credential_request.model_copy(
            update={
                "delegation_id": template.id,
                "delegation_revision": template.revision,
                "operation_id": setup.operation_id,
                "attempt_id": setup_work.work_id,
                "lease_owner": setup_work.lease_owner,
                "lease_fence": setup_work.fence,
            }
        )
        setup_session = await test_client.post("/internal/v1/l5/credential-session", json=setup_request.model_dump())
        assert setup_session.status_code == 200, setup_session.text
        assert setup_session.json()["setup_verified"]["connection_ref"] == connection_ref
        assert template.operation_id is None and template.attempt_id is None
        setup_claim = SimpleNamespace(
            operation_id=setup.operation_id, work_id=setup_work.work_id, owner=setup_work.lease_owner, fence=setup_work.fence
        )
        verified_setup, setup_adapter = await worker.binding_authorize(setup, setup_claim)
        assert verified_setup["configuration_id"] == configuration.configuration_id
        native_readback = await setup_adapter._read(setup_adapter.client.batch_get_agent_spaces, agentSpaceIds=["space-one"])
        assert native_readback["agentSpaces"][0]["agentSpaceId"] == "space-one"
        setup_work.fence += 1
        await db_session.commit()
        stale_setup = await test_client.post("/internal/v1/l5/credential-session", json=setup_request.model_dump())
        assert stale_setup.status_code == 409
        with pytest.raises(AuthorityRevoked, match="current setup work unavailable"):
            await setup_adapter._read(setup_adapter.client.batch_get_agent_spaces, agentSpaceIds=["space-one"])
        setup_work.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        await db_session.commit()
        assert await repair_once(worker, now=datetime.now(UTC)) >= 1
        assert {"schema_version": "1.0", "work_id": setup_work.work_id, "generation": 1} in messages
        setup_enqueued = messages.count({"schema_version": "1.0", "work_id": setup_work.work_id, "generation": 1})
        assert await repair_once(worker, now=datetime.now(UTC)) == 0
        assert messages.count({"schema_version": "1.0", "work_id": setup_work.work_id, "generation": 1}) == setup_enqueued
        worker.clock = lambda: datetime.now(UTC)
        setup_envelope = {"schema_version": "1.0", "work_id": setup_work.work_id, "generation": 1}
        assert await worker.execute(setup_envelope)
        assert not await worker.execute(setup_envelope)
        async with backend.sessions() as reader:
            completed_setup = await reader.get(SetupWork, (tenant_id, setup_work.work_id))
            completed_operation = await reader.get(BindingOperation, (tenant_id, setup.operation_id))
            assert completed_setup.completed_at is not None
            assert completed_operation.state == "succeeded"
    issued_before_revocation = assumed.call_count
    template.revoked_at = datetime.now(UTC)
    await db_session.commit()
    with pytest.raises(httpx.HTTPStatusError) as revoked_read:
        await source_client.read_source(product_id, project_id, snapshot.id, followup_request)
    assert revoked_read.value.response.status_code in {403, 404, 409}
    revoked_session = await test_client.post("/internal/v1/l5/credential-session", json=renewed_request.model_dump())
    assert revoked_session.status_code in {403, 409} and assumed.call_count == issued_before_revocation
    with pytest.raises(HTTPException) as revoked:
        await backend.submit(product_id, project_id, "security", run_input, "another-review")
    assert revoked.value.status_code in {403, 404}
    assert capture.await_count == 1
