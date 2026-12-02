"""Source-owned lineage pages retain decisions without widening scope."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import src.orchestration.insights_export as export_module
from src.internal.auth_deps import verify_internal_or_irsa
from src.internal.routes import router
from src.orchestration.insights_export import export_page, source_items
from src.orchestration.insights_export import router as service_router
from src.orchestration.models import (
    OrchestrationAction,
    OrchestrationDecision,
    OrchestrationExecution,
    OrchestrationFlow,
    OrchestrationNode,
    OrchestrationPullRequestBinding,
)
from src.orchestration.run_reports import OrchestrationRunReport
from src.products.models import Product, ProductProjectBinding, Project
from src.shared.database import get_db
from src.shared.models.base import Base
from src.shared.models.budget import UsageExportSnapshot, UsageExportSnapshotLine
from src.shared.models.organization import Organization, User
from src.shared.models.vault import CredentialServiceDelegation, UserCredential
from tests.products.membership import add_team_member


@pytest.mark.asyncio
async def test_retained_source_pages_keep_decisions_and_project_boundary():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    tables = [
        model.__table__
        for model in (
            OrchestrationFlow,
            OrchestrationNode,
            OrchestrationDecision,
            OrchestrationExecution,
            OrchestrationAction,
            OrchestrationPullRequestBinding,
            OrchestrationRunReport,
        )
    ]
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all, tables=tables)
    when = datetime(2026, 1, 1, tzinfo=UTC)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        db.add_all(
            [
                OrchestrationFlow(id="flow-a", org_id="tenant-a", project_id="project-a", slug="a", title="A", created_at=when),
                OrchestrationFlow(id="flow-b", org_id="tenant-a", project_id="project-b", slug="b", title="B", created_at=when),
                OrchestrationFlow(id="flow-unbound", org_id="tenant-a", slug="unbound", title="Unbound", created_at=when),
                OrchestrationFlow(id="flow-other", org_id="tenant-b", project_id="project-a", slug="other", title="Other", created_at=when),
                OrchestrationNode(
                    id="node-a",
                    org_id="tenant-a",
                    flow_id="flow-a",
                    epic_ref="e",
                    wave_ref="w",
                    node_ref="n",
                    kind="story",
                    title="A story",
                    issue_ref="3",
                    provider_repository_id=42,
                    repository_connection={"provider": "github", "installation_id": 1},
                    created_at=when,
                ),
            ]
        )
        for position in range(3):
            db.add(
                OrchestrationDecision(
                    id=f"decision-{position}",
                    org_id="tenant-a",
                    flow_id="flow-a",
                    node_id="node-a",
                    kind="result_observed",
                    actor_id="actor",
                    actor_role="operator",
                    actor_kind="human",
                    created_at=when,
                    reason=f"attempt {position}",
                )
            )
        db.add(
            OrchestrationDecision(
                id="foreign",
                org_id="tenant-a",
                flow_id="flow-b",
                kind="result_observed",
                actor_id="actor",
                actor_role="operator",
                actor_kind="human",
                created_at=when,
            )
        )
        await db.commit()

        page = []
        after = None
        for _ in range(6):
            items = await source_items(db, tenant_id="tenant-a", project_id="project-a", watermark=when, after=after, limit=1)
            if not items:
                break
            assert len(items) == 1
            page.extend(items)
            item = items[-1]
            after = (item["event_time"], item["record_type"], item["record_id"])
        assert [item["record_id"] for item in page] == [
            "decision-0",
            "decision-1",
            "decision-2",
            "flow-a",
            "node-a",
        ]
        assert {item["project_id"] for item in page} == {"project-a"}
        story = next(item for item in page if item["record_type"] == "node")
        assert (story["payload"]["issue_ref"], story["payload"]["provider_repository_id"], story["payload"]["repository_connection"]["provider"]) == (
            "3",
            42,
            "github",
        )
        assert len((await db.scalars(select(OrchestrationDecision))).all()) == 4
        unbound = await source_items(db, tenant_id="tenant-a", project_id=None, watermark=when)
        assert [(item["record_type"], item["project_id"]) for item in unbound] == [("flow", None)]
    await engine.dispose()


@pytest.mark.asyncio
async def test_native_binding_export_keeps_qualified_repository_identity(db_session):
    db_session.add(OrchestrationFlow(id="flow-trace", org_id="tenant-a", project_id="project-a", product_id="product-a", slug="trace", title="Trace"))
    db_session.add(
        OrchestrationNode(
            id="node-trace",
            org_id="tenant-a",
            flow_id="flow-trace",
            epic_ref="epic",
            wave_ref="wave",
            node_ref="story",
            kind="story",
            title="Trace",
            issue_ref="3",
            repository_identity="example/repo",
            provider_repository_id=42,
            repository_connection={"provider": "github", "installation_id": 1},
        )
    )
    db_session.add(
        OrchestrationPullRequestBinding(
            id="binding-trace",
            org_id="tenant-a",
            flow_id="flow-trace",
            node_id="node-trace",
            attempt=2,
            provider_repository_id=42,
            provider_pr_node_id="PR-1",
            repo="example/repo",
            pr_number=7,
            head_sha="a" * 40,
            registered_by="owner",
            registered_by_kind="human",
        )
    )
    await db_session.commit()
    items = await source_items(db_session, tenant_id="tenant-a", project_id="project-a")
    node = next(item for item in items if item["record_type"] == "node")
    binding = next(item for item in items if item["record_type"] == "pr_binding")
    assert (node["payload"]["issue_ref"], node["payload"]["provider_repository_id"]) == ("3", 42)
    assert (binding["payload"]["provider"], binding["payload"]["provider_repository_id"], binding["payload"]["head_sha"]) == ("github", 42, "a" * 40)


@pytest.mark.asyncio
async def test_snapshot_pages_are_immutable_and_cursor_is_scope_bound():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(
            Base.metadata.create_all,
            tables=[
                OrchestrationFlow.__table__,
                OrchestrationNode.__table__,
                OrchestrationDecision.__table__,
                OrchestrationExecution.__table__,
                OrchestrationAction.__table__,
                OrchestrationPullRequestBinding.__table__,
                OrchestrationRunReport.__table__,
                UsageExportSnapshot.__table__,
                UsageExportSnapshotLine.__table__,
            ],
        )
    when = datetime(2026, 1, 1, tzinfo=UTC)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        db.add(OrchestrationFlow(id="flow", org_id="tenant-a", project_id="project-a", slug="flow", title="Original", created_at=when))
        db.add(OrchestrationFlow(id="other", org_id="tenant-a", project_id="project-b", slug="other", title="Private", created_at=when))
        for index in range(3):
            db.add(
                OrchestrationDecision(
                    id=f"decision-{index}",
                    org_id="tenant-a",
                    flow_id="flow",
                    kind="result_observed",
                    actor_id="operator",
                    actor_role="operator",
                    actor_kind="human",
                    created_at=when,
                )
            )
        await db.commit()
        pages = []
        cursor = None
        for page_number in range(2):
            result = await export_page(
                db,
                tenant_id="tenant-a",
                project_id="project-a",
                source_stream="project",
                policy_revision="grant:1",
                limit=2,
                cursor=cursor,
                secret="fixture-secret",
            )
            pages.append(result)
            cursor = result["next_cursor"]
            if page_number == 0:
                flow = await db.get(OrchestrationFlow, "flow")
                flow.title = "Changed after freeze"
                await db.commit()
        assert [item["record_id"] for page in pages for item in page["items"]] == ["decision-0", "decision-1", "decision-2", "flow"]
        assert pages[1]["items"][-1]["payload"]["title"] == "Original"
        assert pages[1]["complete"] and cursor is None
        assert len({page["high_watermark"] for page in pages}) == 1
        with pytest.raises(HTTPException) as denied:
            await export_page(
                db,
                tenant_id="tenant-a",
                project_id="project-b",
                source_stream="project",
                policy_revision="grant:1",
                limit=2,
                cursor=pages[0]["next_cursor"],
                secret="fixture-secret",
            )
        assert denied.value.status_code == 409
        with pytest.raises(HTTPException) as invalid:
            await export_page(
                db,
                tenant_id="tenant-a",
                project_id="project-a",
                source_stream="project",
                policy_revision="grant:1",
                limit=2,
                cursor=pages[0]["next_cursor"] + "x",
                secret="fixture-secret",
            )
        assert invalid.value.status_code == 409
    await engine.dispose()


@pytest.mark.asyncio
async def test_snapshot_keeps_all_records_across_fractional_second_boundary(db_session):
    when = datetime(2026, 1, 1, tzinfo=UTC)
    db_session.add(OrchestrationFlow(id="flow-export", org_id="tenant-a", project_id="project-a", slug="export", title="Export", created_at=when))
    db_session.add_all(
        OrchestrationDecision(
            id=f"decision-{position:03}",
            org_id="tenant-a",
            flow_id="flow-export",
            kind="result_observed",
            actor_id="actor",
            actor_role="operator",
            actor_kind="human",
            created_at=when + timedelta(milliseconds=100),
        )
        for position in range(500)
    )
    await db_session.commit()
    arguments = dict(
        tenant_id="tenant-a", project_id="project-a", source_stream="project", policy_revision="grant:1", limit=500, secret="fixture-secret"
    )
    first = await export_page(db_session, cursor=None, **arguments)
    assert first["complete"] is False
    assert first["items"][0]["record_id"] == "flow-export"
    second = await export_page(db_session, cursor=first["next_cursor"], **arguments)
    assert second["complete"] is True
    assert second["next_cursor"] is None
    identifiers = [item["record_id"] for item in first["items"] + second["items"]]
    assert len(identifiers) == len(set(identifiers)) == 501
    assert set(identifiers) == {"flow-export"} | {f"decision-{position:03}" for position in range(500)}
    assert await export_page(db_session, cursor=first["next_cursor"], **arguments) == second


@pytest.fixture
async def bound_export(db_session, valid_token_context):
    owner = valid_token_context
    when = datetime(2026, 1, 1, tzinfo=UTC)
    db_session.add(Organization(id=owner.org_id, name="Export workspace"))
    db_session.add(User(id=owner.user_id, org_id=owner.org_id, team_id=owner.team_id, email="owner@example.test", user_kind="human"))
    await add_team_member(db_session, owner)
    db_session.add(
        Product(
            tenant_id=owner.org_id,
            id="product-a",
            name="Export",
            purpose="Lineage",
            intended_users=[],
            owner_user_id=owner.user_id,
            starting_point="new",
            created_by=owner.user_id,
            team_id=owner.team_id,
        )
    )
    db_session.add(Project(tenant_id=owner.org_id, id="project-a", name="Export", owner_user_id=owner.user_id))
    db_session.add(
        ProductProjectBinding(tenant_id=owner.org_id, id="binding-a", product_id="product-a", project_id="project-a", provenance={}, valid_from=when)
    )
    db_session.add(
        UserCredential(
            id="credential-a",
            org_id=owner.org_id,
            user_id=owner.user_id,
            service="document",
            credential_type="api_key",
            label="synthetic-source",
            secret_arn="fixture-secret",
        )
    )
    db_session.add(
        CredentialServiceDelegation(
            id="grant-a",
            tenant_id=owner.org_id,
            credential_id="credential-a",
            service_id="worker",
            product_id="product-a",
            project_id="project-a",
            created_by=owner.user_id,
            operations=["product:read"],
            sources=["adp.delivery"],
            capabilities=[],
            visibility="restricted",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    db_session.add_all(
        OrchestrationFlow(
            id=f"flow-{position}", org_id=owner.org_id, project_id="project-a", slug=f"export-{position}", title="Export", created_at=when
        )
        for position in range(2)
    )
    await db_session.commit()
    actor = owner.model_copy(
        update={
            "user_id": "iam-agent:worker",
            "agent_registry_id": "worker",
            "account_type": "service",
            "auth_source": "iam",
            "scope": "internal",
            "credential_scopes": ["internal:insights:lineage-export"],
        }
    )
    app = FastAPI()
    app.include_router(service_router)

    async def verified(request: Request):
        request.state.token_context = actor

    app.dependency_overrides[verify_internal_or_irsa] = verified
    app.dependency_overrides[get_db] = lambda: db_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-L5-Delegation-ID": "grant-a"}) as client:
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["close", "revise", "replace"])
async def test_export_revalidates_relationship_after_read(bound_export, db_session, monkeypatch, change):
    original = export_module.export_page
    url = "/service/v1/insights/export?product_id=product-a&project_id=project-a"
    assert (await bound_export.get(url)).status_code == 200

    async def changed_page(db, **kwargs):
        page = await original(db, **kwargs)
        if change == "revise":
            await db.execute(update(ProductProjectBinding).values(relationship_revision=2))
        else:
            await db.execute(update(ProductProjectBinding).values(valid_to=datetime.now(UTC)))
            if change == "replace":
                db.add(
                    ProductProjectBinding(
                        tenant_id=kwargs["tenant_id"], id="binding-b", product_id="product-a", project_id="project-a", provenance={}
                    )
                )
        await db.commit()
        return page

    monkeypatch.setattr(export_module, "export_page", changed_page)
    response = await bound_export.get(url)
    assert response.status_code == 403
    assert "flow-" not in response.text


@pytest.mark.asyncio
async def test_closed_relationship_is_denied_before_reading_source(bound_export, db_session, monkeypatch):
    url = "/service/v1/insights/export?product_id=product-a&project_id=project-a"
    assert (await bound_export.get(url)).status_code == 200
    await db_session.execute(update(ProductProjectBinding).values(valid_to=datetime.now(UTC)))
    await db_session.commit()

    async def unexpected_page(*args, **kwargs):
        pytest.fail("closed relationship must not read source history")

    monkeypatch.setattr(export_module, "export_page", unexpected_page)
    assert (await bound_export.get(url)).status_code == 403


@pytest.mark.asyncio
async def test_closed_relationship_denies_export_and_changed_relationship_invalidates_cursor(bound_export, db_session):
    url = "/service/v1/insights/export?product_id=product-a&project_id=project-a&limit=1"
    first = await bound_export.get(url)
    assert first.status_code == 200
    assert first.json()["items"][0]["record_id"] == "flow-0"
    cursor = first.json()["next_cursor"]
    await db_session.execute(update(ProductProjectBinding).values(relationship_revision=2))
    await db_session.commit()
    assert (await bound_export.get(url + "&cursor=" + cursor)).status_code == 409
    await db_session.execute(update(ProductProjectBinding).values(valid_to=datetime.now(UTC)))
    await db_session.commit()
    assert (await bound_export.get(url)).status_code == 403
    assert (await bound_export.get(url + "&cursor=" + cursor)).status_code == 403


@pytest.mark.asyncio
async def test_native_deployment_receipt_survives_source_and_mapper(db_session, monkeypatch):
    from tests.orchestration.test_evaluation_evidence import evaluation

    receipt = evaluation.__wrapped__().expected.deployment
    db_session.add(OrchestrationFlow(id=receipt.flow_id, org_id=receipt.org_id, project_id="project-a", slug="export", title="Export"))
    db_session.add(
        OrchestrationExecution(
            id=receipt.execution_id,
            org_id=receipt.org_id,
            flow_id=receipt.flow_id,
            node_id=receipt.node_id,
            cycle=receipt.cycle,
            phase="deployment",
            status="succeeded",
            accepted_plan_version=receipt.accepted_plan_version,
            claim_id=receipt.claim_id,
            claim_generation=receipt.claim_generation,
        )
    )
    db_session.add(
        OrchestrationAction(
            id="deployment-action",
            org_id=receipt.org_id,
            execution_id=receipt.execution_id,
            operation_key=receipt.operation_key,
            kind="deployment_verification",
            status="succeeded",
            detail={"deployment_receipt": receipt.model_dump(mode="json")},
        )
    )
    await db_session.commit()
    items = await source_items(db_session, tenant_id=receipt.org_id, project_id="project-a")
    item = next(item for item in items if item["record_type"] == "action")
    insights = Path(__file__).resolve().parents[3] / "insights"
    monkeypatch.syspath_prepend(str(insights))
    monkeypatch.syspath_prepend(str(insights / "emitter"))
    from lineage_mappers import map_item

    kind, record = map_item(item)
    assert kind == "deployment"
    assert record["source_event_id"] == "action:deployment-action"
    assert record["deployment_id"] == receipt.operation_key
    assert "release_id" not in record
    assert json.loads(record["environment"]) == [{key: value for key, value in receipt.targets[0].items() if key != "evidence"}]
    assert record["result"] == "success"
    assert record["story_ids"] == [receipt.node_id]


@pytest.mark.asyncio
async def test_route_rejects_missing_identity_and_every_write_verb():
    app = FastAPI()
    app.include_router(service_router)

    async def transport_only(request: Request):
        return None

    app.dependency_overrides[verify_internal_or_irsa] = transport_only
    export = [route for route in app.routes if route.path == "/service/v1/insights/export"]
    assert len(export) == 1 and export[0].methods == {"GET"}
    assert not any(route.path == "/internal/v1/insights/export" for route in router.routes)
    from src.app import UNIT_MODULES

    assert "src.orchestration.insights_export" in UNIT_MODULES
    assert "src.internal.insights_export" not in UNIT_MODULES
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/service/v1/insights/export?product_id=product-a&project_id=project-a")
        assert response.status_code == 403
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            response = await client.request(method, "/service/v1/insights/export", json={"operation": "write"})
            assert response.status_code == 405


@pytest.mark.asyncio
async def test_current_project_grant_and_reconciliation_are_separate(monkeypatch):
    actor = SimpleNamespace(
        account_type="service",
        auth_source="iam",
        scope="internal",
        user_id="worker",
        org_id="tenant-a",
        agent_registry_id="registry",
        credential_scopes={"internal:insights:lineage-export"},
    )
    grant = SimpleNamespace(
        id="grant-1", tenant_id="tenant-a", revision=1, binding_generation=2, operations=["product:read"], sources=["adp.delivery"]
    )
    state = {"grant": grant, "reads": 0}

    async def service_grant(*args):
        state["reads"] += 1
        if state["grant"] is None:
            raise HTTPException(404, "not found")
        return state["grant"], None, None

    async def fake_page(db, **kwargs):
        if state.get("revoke_during_read"):
            state["grant"] = None
        return {
            "schema_version": "lineage-source-v1",
            "tenant_id": kwargs["tenant_id"],
            "project_id": kwargs["project_id"],
            "items": [],
            "complete": True,
            "high_watermark": "2026-01-01T00:00:00Z",
            "next_cursor": None,
        }

    class FakeSession:
        async def rollback(self):
            return None

        async def execute(self, query):
            return SimpleNamespace(one_or_none=lambda: ("binding-a", 1))

    app = FastAPI()
    app.include_router(service_router)

    async def service_transport(request: Request):
        request.state.token_context = actor

    app.dependency_overrides[verify_internal_or_irsa] = service_transport
    app.dependency_overrides[get_db] = FakeSession
    monkeypatch.setattr(export_module, "scoped_product", service_grant)
    monkeypatch.setattr(export_module, "export_page", fake_page)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        url = "/service/v1/insights/export?product_id=product-a&project_id=project-a"
        response = await client.get(url, headers={"X-L5-Delegation-ID": "grant-1"})
        assert response.status_code == 200 and response.json()["project_id"] == "project-a"
        assert state["reads"] == 2
        state["revoke_during_read"] = True
        assert (await client.get(url)).status_code == 403
        state["revoke_during_read"] = False
        state["grant"] = None
        assert (await client.get(url)).status_code == 403
        state["grant"] = grant
        response = await client.get("/service/v1/insights/export?source_stream=tenant-reconciliation")
        assert response.status_code == 403
        actor.credential_scopes.add("internal:insights:lineage-reconcile")
        response = await client.get("/service/v1/insights/export?source_stream=tenant-reconciliation")
        assert response.status_code == 200 and response.json()["project_id"] is None
        assert (await client.get(url + "&limit=501")).status_code == 422
