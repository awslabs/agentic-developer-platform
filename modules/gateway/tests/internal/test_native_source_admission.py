"""Exercise real native export serialization through the installed consumer."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from src.orchestration.insights_export import export_page
from src.orchestration.models import OrchestrationDecision, OrchestrationExecution, OrchestrationFlow, OrchestrationNode


@pytest.mark.asyncio
async def test_native_export_admits_projected_facts_and_retains_other_source_types(db_session, monkeypatch):
    insights = Path(__file__).resolve().parents[3] / "insights"
    monkeypatch.syspath_prepend(str(insights / "tests"))
    from test_native_refresh import NativeRefreshTest

    fixture = NativeRefreshTest()
    fixture.setUp()
    try:
        when = datetime(2026, 1, 1, tzinfo=UTC)
        db_session.add(
            OrchestrationFlow(id="flow-a", org_id="tenant-a", product_id="product-a", project_id="project-a", slug="a", title="A", created_at=when)
        )
        db_session.add(
            OrchestrationNode(
                id="node-a", org_id="tenant-a", flow_id="flow-a", epic_ref="e", wave_ref="w", node_ref="n", kind="wave", title="Wave", created_at=when
            )
        )
        db_session.add(
            OrchestrationExecution(
                id="execution-a",
                org_id="tenant-a",
                flow_id="flow-a",
                node_id="node-a",
                cycle=1,
                phase="delivery",
                status="succeeded",
                accepted_plan_version=1,
                claim_id="claim-a",
                claim_generation=1,
                created_at=when,
            )
        )
        db_session.add(
            OrchestrationDecision(
                id="decision-a",
                org_id="tenant-a",
                flow_id="flow-a",
                node_id="node-a",
                kind="review_approved",
                actor_id="reviewer",
                actor_role="reviewer",
                actor_kind="human",
                created_at=when,
            )
        )
        await db_session.commit()
        fixture.native = await export_page(
            db_session,
            tenant_id="tenant-a",
            project_id="project-a",
            source_stream="project",
            policy_revision="delegation:delivery-grant:1",
            limit=50,
            cursor=None,
            secret="fixture-secret",
        )
        assert {item["record_type"] for item in fixture.native["items"]} == {"flow", "execution", "node", "decision"}
        fixture.scope["feeds"] = []
        fixture.scope["native_delegations"] = {"adp.delivery": "delivery-grant"}
        response = fixture.tick()
        assert response.status_code == 200, response.text
        assert response.json()["feeds"][0]["state"] == "admitted"
        assert {event["record_id"] for event in fixture.events("product-a")["items"]} == {"decision:decision-a"}
        sources = Path(fixture.directory.name) / "lineage/v1/tenant=tenant-a/project=project-a/sources"
        assert {path.name for path in sources.iterdir()} == {"type=flow", "type=execution", "type=node", "type=decision"}
    finally:
        fixture.doCleanups()
