"""Product GETs remain observable while effect transactions hold source locks."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from l5_services import security_remediation
from l5_services.api.results import create_results_router
from l5_services.continuum_attempts import digest
from l5_services.models.security_remediation import SecurityRemediation
from l5_services.models.security_remediation_attempt import SecurityRemediationAttempt
from sqlalchemy import ForeignKeyConstraint, MetaData, event, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.l5_integration import GatewayConfigurationBackend
from src.l5_security_remediation import source_repository
from src.products.models import ProductOperation, ProductSourceBinding
from src.shared.models.organization import Organization
from src.shared.models.vault import ChannelTenantMap, InstallationOwnershipConflict, InstallationRevocation
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401

TASK = "tsk_00000000-0000-4000-8000-000000000001"
CHILD_TASK = "tsk_00000000-0000-4000-8000-000000000002"
CHILD = "00000000-0000-4000-8000-000000000002"
KEY = ("tenant", "result", "patch")
PATH = "/v1/products/product/projects/project/services/security/results/result/continuum-patches/patch"


@pytest.fixture
async def observations(pg_url, monkeypatch):  # noqa: F811
    engine = create_async_engine(to_async_url(pg_url))
    async with engine.begin() as connection:
        for model in (
            ProductSourceBinding,
            ChannelTenantMap,
            Organization,
            InstallationRevocation,
            InstallationOwnershipConflict,
            SecurityRemediation,
            SecurityRemediationAttempt,
            ProductOperation,
        ):
            table = model.__table__.to_metadata(MetaData())
            for constraint in list(table.constraints):
                if isinstance(constraint, ForeignKeyConstraint):
                    table.constraints.remove(constraint)
            await connection.run_sync(table.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    actor = SimpleNamespace(account_type="human", user_id="owner", org_id="tenant")
    source = {
        "tenant_id": "tenant",
        "project_id": "project",
        "record_type": "repository_commit",
        "source_connection_id": "connection",
        "record_id": "123",
        "record_revision": "a" * 40,
    }
    run = SimpleNamespace(
        tenant_id="tenant",
        product_id="product",
        project_id="project",
        run_id="original",
        configuration_id="config",
        admission={"scope": {"owner_id": "owner"}},
        input={"sources": [source]},
        manifest={"files": [{"path": "app.py"}]},
    )
    expected = {"provider": "github", "repository_id": "123", "repository": "example/app", "connection_id": "installation:456"}
    request = {"persona": "agent-task-gpt-developer", "inputs": {"continuum_remediation": {}}, "instructions": "repair", "acceptance_criteria": []}
    receipt = {"state": "task_pending", "task_id": TASK, "task_request": request, "fixed": False}
    task = {
        "scope": {"tenant": "tenant", "canonical_principal": "human:owner"},
        "persona": request["persona"],
        "product_id": "product",
        "project_id": "project",
        "input_payload": request,
        "state": "running",
        "invocation_id": "invocation",
        "generation": 1,
    }

    class Tasks:
        def read_task(self, task_id):
            assert task_id in {TASK, CHILD_TASK}
            return deepcopy(task)

        def _get_authority(self, *_):
            return {"repository_binding": {"binding": expected}}

    class Policy:
        def get(self, **_):
            return {
                "status": "active",
                "allowed_personas": [request["persona"]],
                "task_scopes": ["submit", "read", "artifacts"],
                "repositories": {
                    "app": {
                        **expected,
                        "base_branch": "main",
                        "validation_checks": [{"name": "tests", "image": "sha256:" + "a" * 64, "argv": ["/opt/adp-checks/tests"]}],
                        "acceptance_checks": {sha256(b"0\0tests pass").hexdigest(): "tests"},
                        "remediation_defaults": {"acceptance_criteria": ["tests pass"], "review_constraints": []},
                    }
                },
            }

    github = SimpleNamespace(
        get_installation_repository=AsyncMock(return_value={"id": 123, "full_name": "example/app", "owner": {"id": 789, "login": "example"}}),
        aclose=AsyncMock(),
    )
    monkeypatch.setattr("src.products.routes.scoped_product", AsyncMock())
    monkeypatch.setattr("src.products.source_routes.connection_actor", AsyncMock(return_value=actor))
    monkeypatch.setattr("src.admin.connections.service._get_github_app_credentials", lambda: ("app", "private"))
    monkeypatch.setattr("src.admin.connections.github_client.GitHubAppClient", lambda *_: github)
    monkeypatch.setattr("src.l5_security_remediation.TaskStore", Tasks)
    monkeypatch.setattr("src.agentauth.task_service_policy.TaskServicePolicyStore", Policy)
    recovery = AsyncMock(return_value={"allowed": False, "blocker": {"code": "task_running"}})
    monkeypatch.setattr("src.agentauth.task_recovery_eligibility.inspect_recovery", recovery)
    result = {"continuum": {"artifacts": [{"artifactId": "patch", "artifactType": "PATCH", "issue_id": "issue"}]}}
    monkeypatch.setattr(security_remediation, "selection", AsyncMock(return_value=(result, run, None)))
    monkeypatch.setattr(security_remediation, "product_preferences", AsyncMock(return_value={"auto_rescan": False, "delivery_mode": "pull_request"}))

    class Backend:
        result_store = GatewayConfigurationBackend.result_store

        def __init__(self, db):
            self.db, self.actor = db, actor

        async def list_runs(self, *_):
            return [run]

    async def backend():
        async with sessions() as db:
            yield Backend(db)

    app = FastAPI()
    app.include_router(create_results_router(backend), prefix="/v1/products/{product_id}/projects/{project_id}/services/{service_id}")
    async with sessions() as db:
        db.add_all(
            [
                ProductSourceBinding(
                    tenant_id="tenant",
                    id="source",
                    project_id="project",
                    kind="repository",
                    provider="github",
                    installation_id="connection",
                    namespace="789",
                    native_id="123",
                    desired={},
                    status="healthy",
                ),
                ChannelTenantMap(
                    id="connection",
                    provider="github",
                    provider_scope_id="789",
                    org_id="tenant",
                    installation_id="456",
                    ownership_disputed=False,
                    installed_by_user_id="owner",
                    install_metadata={"account_id": "789"},
                ),
                SecurityRemediation(
                    tenant_id=KEY[0], result_id=KEY[1], artifact_id=KEY[2], actor_id="owner", receipt=receipt, updated_at=datetime.now(UTC)
                ),
            ]
        )
        await db.commit()
    try:
        yield SimpleNamespace(engine=engine, sessions=sessions, actor=actor, run=run, github=github, app=app, Backend=Backend, recovery=recovery)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("suffix", ["context", "attempts", "status", "selected-status"])
@pytest.mark.parametrize("held", ["source", "connection"])
async def test_get_completes_while_effect_holds_source_or_connection_lock(observations, suffix, held):
    h = observations
    if suffix == "selected-status":
        async with h.sessions() as db:
            root = await db.get(SecurityRemediation, KEY)
            db.add(
                SecurityRemediationAttempt(
                    tenant_id=KEY[0],
                    result_id=KEY[1],
                    artifact_id=KEY[2],
                    attempt_id=CHILD,
                    attempt_number=2,
                    actor_id="owner",
                    predecessor_task_id=TASK,
                    predecessor_attempt_id=None,
                    idempotency_key="child",
                    request_digest="a" * 64,
                    root_digest=digest(root.receipt),
                    predecessor_digest=digest(root.receipt),
                    reason="retry",
                    eligibility={},
                    receipt={**root.receipt, "task_id": CHILD_TASK},
                    created_at=datetime.now(UTC),
                    updated_at=datetime.now(UTC),
                )
            )
            await db.commit()
        suffix = "status?attempt_id=" + CHILD
    model, key = (ProductSourceBinding, ("tenant", "source")) if held == "source" else (ChannelTenantMap, "connection")
    async with h.sessions() as writer:
        await writer.get(model, key, with_for_update=True)
        statements = []

        def observe(_conn, _cursor, statement, *_):
            statements.append(statement)

        event.listen(h.engine.sync_engine, "before_cursor_execute", observe)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://test") as client:
                async with asyncio.timeout(5):
                    response = await client.get(PATH + "/" + suffix)
            assert response.status_code == 200, response.text
            assert response.headers["cache-control"] == "no-store"
            assert not any("FOR UPDATE" in statement.upper() or "FOR SHARE" in statement.upper() for statement in statements)
            assert not any(statement.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for statement in statements)
            assert h.github.get_installation_repository.await_count >= 1
            if suffix == "attempts":
                assert h.recovery.await_count == 1
            if "attempt_id=" in suffix:
                assert response.json()["task_id"] == CHILD_TASK
        finally:
            event.remove(h.engine.sync_engine, "before_cursor_execute", observe)
            await writer.rollback()


@pytest.mark.parametrize("held", ["source", "connection"])
async def test_mutation_store_keeps_source_and_connection_fences(observations, held):
    h = observations
    model, key = (ProductSourceBinding, ("tenant", "source")) if held == "source" else (ChannelTenantMap, "connection")
    async with h.sessions() as writer, h.sessions() as contender:
        writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
        contender_pid = await contender.scalar(text("SELECT pg_backend_pid()"))
        await writer.get(model, key, with_for_update=True)
        store = await h.Backend(contender).result_store("product", "project", "security")
        task = asyncio.create_task(store.security_remediation_defaults(h.run))
        try:
            async with asyncio.timeout(5), h.engine.connect() as observer:
                while writer_pid not in await observer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": contender_pid}):
                    assert not task.done(), "Mutation source authorization bypassed its fence"
                    await asyncio.sleep(0.01)
            assert h.github.get_installation_repository.await_count == 0
            await writer.rollback()
            async with asyncio.timeout(5):
                assert (await task)["repository_alias"] == "app"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("held", ["source", "connection"])
async def test_mutation_http_cannot_select_readonly_authority(observations, held):
    h = observations
    model, key = (ProductSourceBinding, ("tenant", "source")) if held == "source" else (ChannelTenantMap, "connection")
    async with h.sessions() as writer, httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://test") as client:
        writer_pid = await writer.scalar(text("SELECT pg_backend_pid()"))
        await writer.get(model, key, with_for_update=True)
        task = asyncio.create_task(client.post(PATH + "/rescan-plan?remediation_read_only=true", json={}))
        try:
            async with asyncio.timeout(5), h.engine.connect() as observer:
                blocked = text("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid)))")
                while not await observer.scalar(blocked, {"pid": writer_pid}):
                    assert not task.done(), "Mutation HTTP caller bypassed its source fence"
                    await asyncio.sleep(0.01)
                    await observer.execute(text("SELECT pg_stat_clear_snapshot()"))
            assert h.github.get_installation_repository.await_count == 0
            await writer.rollback()
            async with asyncio.timeout(5):
                response = await task
            assert response.status_code == 409, response.text
            assert response.json()["detail"]["code"] == "validated_remediation_commit_required"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize(
    "change", ["source_revoked", "source_owner", "connection_disputed", "connection_owner", "connection_personal", "installation_revoked"]
)
async def test_readonly_reauthorization_refreshes_cached_source_and_connection(observations, change):
    h = observations
    async with h.sessions() as reader:
        # Retain both objects in the identity map: the next read must not reuse
        # cached authorization after another transaction commits a revocation.
        source = await reader.get(ProductSourceBinding, ("tenant", "source"))
        connection = await reader.get(ChannelTenantMap, "connection")
        assert await source_repository(reader, h.actor, h.run, lock=False, github_client=h.github)
        async with h.sessions() as writer:
            if change.startswith("source_"):
                values = {"status": "revoked"} if change == "source_revoked" else {"namespace": "999"}
                await writer.execute(update(ProductSourceBinding).values(**values))
            elif change == "installation_revoked":
                writer.add(InstallationRevocation(installation_id="456", org_id="tenant"))
            else:
                values = {
                    "connection_disputed": {"ownership_disputed": True},
                    "connection_owner": {"org_id": "foreign"},
                    "connection_personal": {"provider_scope_id": "personal:789:foreign", "installed_by_user_id": "foreign"},
                }[change]
                await writer.execute(update(ChannelTenantMap).values(**values))
            await writer.commit()
        with pytest.raises(HTTPException) as error:
            await source_repository(reader, h.actor, h.run, lock=False, github_client=h.github)
        assert error.value.status_code == 404
        assert source.id == "source" and connection.id == "connection"
