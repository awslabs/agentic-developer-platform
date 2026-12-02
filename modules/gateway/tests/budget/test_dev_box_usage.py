"""Host model detail uses verified owners, never the shared guest's identity."""

from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from src.auth.dependencies import get_current_user
from src.shared.models.metering import MeteringAttempt
from src.shared.models.organization import User
from src.shared.models.usage import UsageLog
from src.shared.models.vault import UserIdentity
from src.shared.schemas.auth import TokenContext
from tests.budget.test_overview_routes import client, usage
from tests.budget.test_overview_routes import db as db_fixture

db = db_fixture
MONTH = "/me/budget/dev-box-usage?month=2026-11-01"


def request_row(**changes):
    return UsageLog(
        **{
            "timestamp": datetime(2026, 11, 12, tzinfo=UTC),
            "org_id": "eng",
            "user_id": "iam-agent:shared-guest",
            "root_human_id": "alex",
            "account_type": "service",
            "department_id": "",
            "team_id": "",
            "model": "test-sonnet",
            "input_tokens": 12,
            "output_tokens": 3,
            "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": 20,
            "cost_usd": Decimal("0.123456"),
            "pricing_confidence": "verified",
            "latency_ms": 1,
            "status_code": 200,
            "origin": "dev_box",
            **changes,
        }
    )


async def test_host_models_use_same_person_partitions_and_month_without_changing_budget(db):
    db.add(User(id="alex-ops", org_id="ops", team_id="", email="other@example.test"))
    for owner, org in (("alex", "eng"), ("alex-ops", "ops")):
        db.add(UserIdentity(user_id=owner, org_id=org, team_id="", provider="github", provider_user_id="123", verification_method="oauth"))
    db.add_all(
        [
            request_row(timestamp=datetime(2026, 11, 1, tzinfo=UTC)),
            request_row(org_id="ops", root_human_id="alex-ops", cost_usd=Decimal("0.000001")),
            request_row(model="test-haiku", input_tokens=4, output_tokens=1),
            request_row(root_human_id="admin", cost_usd=Decimal("900")),
            request_row(org_id="foreign", cost_usd=Decimal("900")),
            request_row(root_human_id=None, user_id="alex", cost_usd=Decimal("900")),
            request_row(origin="local", cost_usd=Decimal("900")),
            request_row(timestamp=datetime(2026, 10, 31, 23, 59, 59, tzinfo=UTC), cost_usd=Decimal("900")),
            request_row(timestamp=datetime(2026, 12, 1, tzinfo=UTC), cost_usd=Decimal("900")),
        ]
    )
    await db.commit()
    await usage(db, "eng", "root_user", "alex", "10.000001", "monthly", date.today().replace(day=1))
    async with client(db) as http:
        before = (await http.get("/me/budget/monthly-spend")).json()
        response = await http.get(MONTH)
        after = (await http.get("/me/budget/monthly-spend")).json()
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["month"] == "2026-11-01"
    assert body["models"] == [
        {
            "model": "test-haiku",
            "requests": 1,
            "input_tokens": 4,
            "output_tokens": 1,
            "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": 20,
            "recorded_cost_usd": "0.123456",
            "unpriced_requests": 0,
        },
        {
            "model": "test-sonnet",
            "requests": 2,
            "input_tokens": 24,
            "output_tokens": 6,
            "cache_read_input_tokens": 200,
            "cache_creation_input_tokens": 40,
            "recorded_cost_usd": "0.123457",
            "unpriced_requests": 0,
        },
    ]
    assert before["totals"] == after["totals"] == {"direct_usd": "0.000000", "cloud_usd": "10.000001", "total_usd": "10.000001"}
    async with client(db, org="ops") as http:
        assert (await http.get(MONTH)).json()["models"] == body["models"]
    # Platform authority does not turn the own endpoint into another human's report.
    async with client(db, admin=True) as http:
        own = (await http.get(MONTH)).json()["models"]
    assert len(own) == 1 and own[0]["recorded_cost_usd"] == "900.000000"


async def test_missing_price_and_cache_counters_remain_unknown(db):
    db.add_all(
        [
            request_row(),
            request_row(pricing_confidence=None, cost_usd=Decimal("0"), cache_read_input_tokens=None),
            request_row(model="unpriced", pricing_confidence=None, cost_usd=Decimal("0"), cache_creation_input_tokens=None),
        ]
    )
    await db.commit()
    async with client(db) as http:
        body = (await http.get(MONTH)).json()
    priced, unknown = body["models"]
    assert priced["recorded_cost_usd"] == "0.123456" and priced["unpriced_requests"] == 1
    assert priced["cache_read_input_tokens"] is None and priced["cache_creation_input_tokens"] == 40
    assert unknown["recorded_cost_usd"] is None and unknown["unpriced_requests"] == 1
    assert unknown["cache_creation_input_tokens"] is None


def durable_attempt(**changes):
    return MeteringAttempt(
        **{
            "tenant_id": "eng",
            "request_id": "host-request",
            "owner_id": "iam-agent:shared-guest",
            "model_id": "test-sonnet",
            "request_sha256": "a" * 64,
            "submitted_sha256": "b" * 64,
            "pricing_revision": "fixture",
            "quote_snapshot": {},
            "attribution_snapshot": {"account_type": "service", "host_run_id": "host-run", "root_user_id": "alex"},
            "bound_usd": Decimal("1"),
            "state": "settled",
            "prepare_deadline": datetime(2026, 11, 12, tzinfo=UTC),
            "completion_deadline": datetime(2026, 11, 12, tzinfo=UTC),
            "admission_key": "admission",
            "final_key": "final",
            "final_version": "version",
            "final_sha256": "c" * 64,
            **changes,
        }
    )


async def test_durable_host_usage_is_identified_from_its_existing_bound_receipt(db):
    row = request_row(origin=None, request_id="host-request", agent_run_id="host-run")
    db.add_all([row, durable_attempt()])
    await db.commit()
    async with client(db) as http:
        models = (await http.get(MONTH)).json()["models"]
    assert len(models) == 1 and models[0]["requests"] == 1
    assert models[0]["recorded_cost_usd"] == "0.123456"
    await db.refresh(row)
    assert row.origin is None  # This read never rewrites historical attribution.


@pytest.mark.parametrize("mismatch", ["tenant", "owner", "model", "state", "root", "run", "account", "origin", "missing"])
async def test_unproven_or_conflicting_durable_source_is_not_called_dev_box_usage(db, mismatch):
    row = request_row(origin="local" if mismatch == "origin" else None, request_id="host-request", agent_run_id="host-run")
    attempt = durable_attempt()
    if mismatch == "tenant":
        attempt.tenant_id = "ops"
    elif mismatch == "owner":
        attempt.owner_id = "other-service"
    elif mismatch == "model":
        attempt.model_id = "other-model"
    elif mismatch == "state":
        attempt.state = "quarantined"
    elif mismatch in {"root", "run", "account"}:
        key, value = {"root": ("root_user_id", "admin"), "run": ("host_run_id", "other-run"), "account": ("account_type", "human")}[mismatch]
        attempt.attribution_snapshot[key] = value
    db.add(row)
    if mismatch != "missing":
        db.add(attempt)
    await db.commit()
    async with client(db) as http:
        assert (await http.get(MONTH)).json()["models"] == []


@pytest.mark.parametrize(
    "query", ["", "?month=2026-11-02", "?month=9999-12-01", "?month=2026-11-01&user_id=admin", "?month=2026-11-01&org_id=foreign"]
)
async def test_month_and_own_scope_cannot_be_overridden(db, query):
    async with client(db) as http:
        assert (await http.get("/me/budget/dev-box-usage" + query)).status_code == 422


@pytest.mark.parametrize("identity", ["unknown", "service"])
async def test_unresolved_or_machine_identity_cannot_read_host_usage(db, identity):
    async with client(db) as http:
        http._transport.app.dependency_overrides[get_current_user] = lambda: TokenContext(
            user_id="missing" if identity == "unknown" else "sub-alex",
            org_id="eng",
            team_id="",
            department_id="",
            account_type="service" if identity == "service" else "human",
            expires_at=date(2099, 1, 1),
        )
        assert (await http.get(MONTH)).status_code == 422


async def test_empty_or_expired_month_is_not_an_invented_zero_cost_model(db):
    async with client(db) as http:
        result = (await http.get("/me/budget/dev-box-usage?month=2000-01-01")).json()
    assert result["models"] == [] and result["within_retention"] is False
