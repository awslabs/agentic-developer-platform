"""Real SQL debit/receipt and canonical conditional S3 transport recovery."""

import copy
import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws
from sqlalchemy import delete, func, select

from pricing_policy import RoutingEvidence, build_pricing_decision, canonical_billing_model_id, load_snapshot, normalize_usage
from src.agentauth.task_historical_usage import HistoricalTaskUsageWriter
from src.budget.reservations import ReservationTarget
from src.chat_logging.s3_writer import ChatLogS3Writer
from src.chat_logging.service import ChatLoggingService
from src.products.models import ProjectRun
from src.shared.models.budget import BudgetConfig, BudgetSettlementReceipt, BudgetUsage
from src.shared.models.metering import MeteringAttempt
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import Department, Team, TeamMembership, User
from src.shared.models.usage import UsageLog

DAY = datetime(2026, 8, 9, 12, 0, tzinfo=UTC)
OLD = DAY - timedelta(days=20)
MODEL = "openai.gpt-5.6-sol"


def target(kind, identity, period="daily", start="2026-08-09", *, tenant="tenant", strict=False):
    value = asdict(ReservationTarget(tenant, kind, identity, period, start, Decimal("10"), require_initialization=strict))
    value["headroom_usd"] = str(value["headroom_usd"])
    return {"target": value, "fields": ["5:2000000000", None, None, None, "5:2000000000" if kind == "project" else None]}


@pytest.fixture
async def accounting(db_session):
    db = db_session
    db.add_all(
        [
            User(id="owner", org_id="tenant", team_id="team", email="fixture@example.invalid", created_at=OLD),
            Team(id="team", org_id="tenant", department_id="department", name="Fixture", created_at=OLD),
            Department(id="department", org_id="tenant", name="Fixture", created_at=OLD),
            TeamMembership(user_id="owner", org_id="tenant", team_id="team", is_primary=True, created_at=OLD),
            TenantMembership(user_id="owner", tenant_id="tenant", created_at=OLD),
            ProjectRun(
                tenant_id="tenant",
                run_id="run",
                product_id="product",
                project_id="project",
                relationship_revision=1,
                owner_user_id="owner",
                created_at=DAY + timedelta(seconds=1),
            ),
        ]
    )
    await db.commit()
    scope = {"tenant": "tenant", "canonical_principal": "human:owner"}
    shared = {"task_id": "tsk_fixture", "invocation_id": "run", "generation": 1, "runtime_attempt_id": "attempt"}
    task = {**shared, "scope": scope, "created_at": (DAY - timedelta(seconds=5)).isoformat()}
    grant = {
        **shared,
        **scope,
        "model_binding": {"model_id": MODEL, "transport": "openai_responses"},
        "input": {
            "work_scope": {
                "tenant_id": "tenant",
                "product_id": "product",
                "project_id": "project",
                "relationship_revision": 1,
                "run_id": None,
                "flow_id": None,
            }
        },
    }
    operation = {
        **shared,
        "scope": scope,
        "turn_id": "turn",
        "request_digest": "a" * 64,
        "model_id": MODEL,
        "provider_request_id": "provider-request",
        "operation_status": "confirmed",
        "handoff": "confirmed",
        "claimed_at": DAY.isoformat(),
        "completed_at": (DAY + timedelta(seconds=2)).isoformat(),
    }
    snapshot = load_snapshot()
    decision = build_pricing_decision(
        request_id="turn",
        org_id="tenant",
        usage=normalize_usage(
            {"input_tokens": 2048, "output_tokens": 256, "input_tokens_details": {"cached_tokens": 1920, "cache_write_tokens": 0}},
            api_format="openai",
        ),
        evidence=RoutingEvidence(
            original_model_id=MODEL, billing_model_id=MODEL, served_service_tier_raw="standard", geography="in_region", endpoint_region="us-east-1"
        ),
        rows=snapshot.rates,
        snapshot=snapshot,
        generation_id=1,
        pointer_revision=1,
    ).to_dict()
    assert decision["confidence"] == "verified"
    targets = [
        target("run", "task:tsk_fixture", "qualification", "task-api-v1", tenant="task-qualification", strict=True),
        target("project", "project", "run", "1970-01-01", strict=True),
        target("team", "team"),
    ]
    with mock_aws():
        client = boto3.client("s3", region_name="us-east-1")
        client.create_bucket(Bucket="fixture-usage")
        s3 = ChatLogS3Writer("fixture-usage")
        s3._client = client
        chat = ChatLoggingService(s3_writer=s3)
        chat._bucket_name = "fixture-usage"
        yield SimpleNamespace(
            db=db,
            writer=HistoricalTaskUsageWriter(db, chat),
            task=task,
            grant=grant,
            operation=operation,
            decision=decision,
            targets=targets,
            s3=client,
            chat=chat,
        )


async def preview(s):
    return await s.writer.preview(s.task, s.grant, s.operation, s.decision, s.targets)


async def counts(s):
    return [await s.db.scalar(select(func.count()).select_from(table)) for table in (UsageLog, BudgetSettlementReceipt, BudgetUsage, BudgetConfig)]


@pytest.mark.asyncio
async def test_messages_usage_preserves_cache_and_all_output_in_sql_and_s3_once(accounting):
    s = accounting
    model = "global.anthropic.claude-opus-5-5"
    s.grant["model_binding"] = {"model_id": model, "transport": "anthropic_messages"}
    s.operation["model_id"] = model
    raw = {
        "input_tokens": 100,
        "cache_read_input_tokens": 20,
        "cache_creation_input_tokens": 30,
        "cache_creation": {"ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 20},
        "output_tokens": 80,
        "output_tokens_details": {"thinking_tokens": 50},
    }
    snapshot = load_snapshot()
    s.decision = build_pricing_decision(
        request_id="turn",
        org_id="tenant",
        usage=normalize_usage(raw, api_format="anthropic"),
        evidence=RoutingEvidence(
            original_model_id=model,
            billing_model_id=canonical_billing_model_id(model),
            forwarded_model_id=model,
            served_service_tier_raw="standard",
            geography="global_cris",
            endpoint_region="us-east-1",
        ),
        rows=snapshot.rates,
        snapshot=snapshot,
        generation_id=1,
        pointer_revision=1,
    ).to_dict()
    assert s.decision["confidence"] == "verified" and s.decision["decision_version"] == 2
    plan = await preview(s)
    assert await counts(s) == [0, 0, 0, 0]
    assert plan["receipt"]["total_tokens"] == 230
    await s.writer.write(plan)
    await s.writer.write(plan)
    await s.writer.verify(plan)
    assert await counts(s) == [1, 1, 16, 0]
    row = await s.db.scalar(select(UsageLog))
    assert row.input_tokens == 150 and row.output_tokens == 80
    assert row.cache_read_input_tokens == 20 and row.cache_creation_input_tokens == 30
    assert row.cost_usd == Decimal(s.decision["ledger_cost_usd"])
    assert all(r.request_count == 1 and r.total_tokens == 230 for r in (await s.db.scalars(select(BudgetUsage))).all())
    event = json.loads(s.s3.get_object(Bucket="fixture-usage", Key=plan["s3_key"])["Body"].read())
    assert event == plan["document"] and event["pricing_decision"] == s.decision
    assert event["api_format"] == "anthropic" and event["response"]["content"] is None


@pytest.mark.asyncio
async def test_preview_and_replay_use_original_day_and_debit_once(accounting, monkeypatch):
    s = accounting
    plan = await preview(s)
    assert await counts(s) == [0, 0, 0, 0]
    assert not s.s3.list_objects_v2(Bucket="fixture-usage").get("Contents")
    assert plan["attribution_proof"]["source"] == "preexisting-primary-membership-reconstruction-v1"
    assert plan["event"]["usage_recovery"]["project_attribution"]["run_id"] == "run"
    assert plan["receipt"]["reservation_scope_keys"] == ["budget:resv:{tenant}:project:project:run:1970-01-01"]
    assert plan["s3_key"] == "tenant/owner/2026/08/09/turn.json"
    await s.writer.write(plan)
    assert await counts(s) == [1, 1, 16, 0]
    balances = (await s.db.scalars(select(BudgetUsage))).all()
    assert all(r.request_count == 1 and r.total_cost_usd == Decimal("0.007040") and r.total_tokens == 2304 for r in balances)
    assert {r.period_start.isoformat() for r in balances} == {"2026-08-09", "2026-08-03", "2026-08-01", "1970-01-01"}
    assert (await s.db.scalar(select(UsageLog))).cache_read_input_tokens == 1920
    event = json.loads(s.s3.get_object(Bucket="fixture-usage", Key=plan["s3_key"])["Body"].read())
    assert event == plan["document"]
    assert not event["request"]["messages"] and event["response"]["content"] is None
    monkeypatch.setattr(s.chat, "write_usage_recovery", AsyncMock(side_effect=AssertionError("duplicate S3 write")))
    assert await preview(s) == plan
    await s.writer.write(plan)
    result = await s.writer.verify(plan)
    assert result["tracker_event_present"] and result["tracker_consumption"] == "not_observed"
    assert await counts(s) == [1, 1, 16, 0]
    assert all(r.request_count == 1 for r in (await s.db.scalars(select(BudgetUsage))).all())


@pytest.mark.asyncio
async def test_partial_sql_completion_retries_without_duplicate_debit(accounting, monkeypatch):
    s = accounting
    plan = await preview(s)
    original = s.chat.write_usage_recovery
    monkeypatch.setattr(s.chat, "write_usage_recovery", AsyncMock(return_value=False))
    with pytest.raises(ValueError, match="event is missing"):
        await s.writer.write(plan)
    assert await counts(s) == [1, 1, 16, 0]
    monkeypatch.setattr(s.chat, "write_usage_recovery", original)
    await s.writer.write(plan)
    await s.writer.verify(plan)
    assert all(r.request_count == 1 for r in (await s.db.scalars(select(BudgetUsage))).all())


@pytest.mark.asyncio
async def test_lost_s3_acknowledgement_requires_exact_readback(accounting, monkeypatch):
    s = accounting
    plan = await preview(s)
    original = s.chat.write_usage_recovery

    async def lost_ack(**event):
        await original(**event)
        return False

    monkeypatch.setattr(s.chat, "write_usage_recovery", lost_ack)
    await s.writer.write(plan)
    await s.writer.verify(plan)


@pytest.mark.asyncio
async def test_receipt_recovers_missing_diagnostic_without_debit(accounting):
    s = accounting
    plan = await preview(s)
    await s.writer.write(plan)
    await s.db.execute(delete(UsageLog))
    await s.db.commit()
    await s.writer.write(plan)
    assert await counts(s) == [1, 1, 16, 0]
    assert all(r.request_count == 1 for r in (await s.db.scalars(select(BudgetUsage))).all())


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["team", "member", "user", "tenant", "project", "no_primary"])
async def test_changed_original_attribution_refuses_all_writes(accounting, change):
    s = accounting
    plan = await preview(s)
    if change == "team":
        (await s.db.get(Team, "team")).updated_at = DAY + timedelta(seconds=5)
    elif change == "member":
        (await s.db.scalar(select(TeamMembership))).created_at = DAY
    elif change == "user":
        (await s.db.get(User, "owner")).org_id = "other"
    elif change == "tenant":
        (await s.db.scalar(select(TenantMembership))).revoked_at = OLD
    elif change == "project":
        (await s.db.get(ProjectRun, ("tenant", "run"))).project_id = "other"
    else:
        (await s.db.scalar(select(TeamMembership))).is_primary = False
    await s.db.commit()
    with pytest.raises(ValueError):
        await s.writer.write(plan)
    assert await counts(s) == [0, 0, 0, 0]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["tenant", "identity", "period", "missing", "duplicate", "project_marker"])
async def test_original_targets_must_match_attribution(accounting, change):
    s = accounting
    if change == "tenant":
        s.targets[1]["target"]["org_id"] = "other"
    elif change == "identity":
        s.targets[2]["target"]["entity_id"] = "other"
    elif change == "period":
        s.targets[2]["target"]["period_start"] = "2026-08-10"
    elif change == "missing":
        s.targets.pop(0)
    elif change == "duplicate":
        s.targets.append(copy.deepcopy(s.targets[0]))
    else:
        s.targets[1]["fields"][4] = None
    with pytest.raises(ValueError):
        await preview(s)
    assert await counts(s) == [0, 0, 0, 0]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["usage", "receipt", "event"])
async def test_conflicting_receipts_are_never_overwritten(accounting, kind):
    s = accounting
    plan = await preview(s)
    await s.writer.write(plan)
    if kind == "usage":
        (await s.db.scalar(select(UsageLog))).team_id = "wrong"
        await s.db.commit()
    elif kind == "receipt":
        (await s.db.get(BudgetSettlementReceipt, ("tenant", "turn"))).cost_usd = Decimal("9")
        await s.db.commit()
    else:
        event = copy.deepcopy(plan["document"])
        event["team_id"] = "wrong"
        s.s3.put_object(Bucket="fixture-usage", Key=plan["s3_key"], Body=json.dumps(event))
    for action in (s.writer.write, s.writer.verify):
        with pytest.raises(ValueError, match="Conflicting"):
            await action(plan)
    assert await counts(s) == [1, 1, 16, 0]


@pytest.mark.asyncio
async def test_event_conflict_precedes_sql_mutation(accounting):
    s = accounting
    plan = await preview(s)
    s.s3.put_object(Bucket="fixture-usage", Key=plan["s3_key"], Body=b"{}")
    with pytest.raises(ValueError, match="Conflicting"):
        await s.writer.write(plan)
    assert await counts(s) == [0, 0, 0, 0]


@pytest.mark.asyncio
async def test_plan_tampering_precedes_writers(accounting):
    s = accounting
    plan = await preview(s)
    plan["event"]["team_id"] = "wrong"
    with pytest.raises(ValueError, match="plan or attribution proof changed"):
        await s.writer.write(plan)
    assert await counts(s) == [0, 0, 0, 0]


@pytest.mark.asyncio
async def test_ambiguous_day_is_not_allocated_to_today(accounting):
    s = accounting
    s.operation["completed_at"] = (DAY + timedelta(days=1)).isoformat()
    with pytest.raises(ValueError, match="day is ambiguous"):
        await preview(s)
    assert await counts(s) == [0, 0, 0, 0]


@pytest.mark.asyncio
async def test_later_model_turn_retains_admission_identity_and_original_model_day(accounting):
    s = accounting
    s.task["created_at"] = (DAY - timedelta(days=1)).isoformat()
    project = await s.db.get(ProjectRun, ("tenant", "run"))
    project.created_at = DAY - timedelta(hours=10)
    await s.db.commit()
    plan = await preview(s)
    assert plan["event"]["timestamp"] == DAY.isoformat()
    assert plan["attribution_proof"]["cutoff"] == s.task["created_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "listing,absent",
    [
        ({"KeyCount": 0, "IsTruncated": False}, True),
        ({"KeyCount": 0, "Contents": [], "IsTruncated": False}, True),
        ({"KeyCount": 1, "Contents": [{"Key": "existing"}], "IsTruncated": False}, False),
        ({"KeyCount": 0, "IsTruncated": True}, False),
        ({"KeyCount": 0}, False),
        ({"IsTruncated": False}, False),
        ({"KeyCount": 0, "Contents": [{"Key": "inconsistent"}], "IsTruncated": False}, False),
    ],
)
async def test_denied_event_read_requires_complete_exact_prefix_absence(accounting, monkeypatch, listing, absent):
    s = accounting
    plan = await preview(s)
    denied = ClientError({"Error": {"Code": "AccessDenied", "Message": "GetObject denied"}}, "GetObject")
    monkeypatch.setattr(s.s3, "get_object", Mock(side_effect=denied))
    bounded_list = Mock(return_value=listing)
    monkeypatch.setattr(s.s3, "list_objects_v2", bounded_list)
    if absent:
        assert await preview(s) == plan
    else:
        with pytest.raises(ClientError) as caught:
            await preview(s)
        assert caught.value is denied
    bounded_list.assert_called_once_with(Bucket=plan["s3_bucket"], Prefix=plan["s3_key"], MaxKeys=1)
    assert await counts(s) == [0, 0, 0, 0]


@pytest.mark.asyncio
async def test_denied_exact_prefix_list_remains_denied(accounting, monkeypatch):
    s = accounting
    await preview(s)
    denied_get = ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
    denied_list = ClientError({"Error": {"Code": "AccessDenied"}}, "ListObjectsV2")
    monkeypatch.setattr(s.s3, "get_object", Mock(side_effect=denied_get))
    monkeypatch.setattr(s.s3, "list_objects_v2", Mock(side_effect=denied_list))
    with pytest.raises(ClientError) as caught:
        await preview(s)
    assert caught.value is denied_list
    assert await counts(s) == [0, 0, 0, 0]


@pytest.mark.asyncio
async def test_native_metering_gate_remains_authoritative(accounting, monkeypatch):
    s = accounting
    plan = await preview(s)
    monkeypatch.setattr("src.budget.settlement.lock_legacy_metering_gates", AsyncMock(side_effect=ValueError("active metering gate")))
    with pytest.raises(ValueError, match="active metering gate"):
        await s.writer.write(plan)
    assert await counts(s) == [0, 0, 0, 0]
    assert not s.s3.list_objects_v2(Bucket="fixture-usage").get("Contents")


@pytest.mark.asyncio
async def test_prepared_attempt_uses_native_recovery(accounting, monkeypatch):
    s = accounting
    original = s.db.get

    async def get(model, *args, **kwargs):
        return SimpleNamespace(attribution_snapshot={}) if model is MeteringAttempt else await original(model, *args, **kwargs)

    monkeypatch.setattr(s.db, "get", get)
    with pytest.raises(ValueError, match="native receipt recovery"):
        await preview(s)
