"""Local source-ledger fixtures for bounded Insights usage pages."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from jsonschema import Draft202012Validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import src.internal.insights_usage_export as usage_export_module
from src.internal.insights_usage_export import _read_cursor, export_page
from src.internal.route_authority_manifest import classify_internal_route
from src.internal.routes import router
from src.shared.models.base import Base
from src.shared.models.budget import BudgetPricingCorrection, BudgetSettlementReceipt, UsageExportSnapshot, UsageExportSnapshotLine
from src.shared.models.metering import MeteringAttempt
from src.shared.models.usage import UsageLog
from tests.migrations import conftest_postgres

pg_server = conftest_postgres.pg_server

SOURCE_TABLES = [
    UsageLog.__table__,
    MeteringAttempt.__table__,
    BudgetSettlementReceipt.__table__,
    BudgetPricingCorrection.__table__,
    UsageExportSnapshot.__table__,
    UsageExportSnapshotLine.__table__,
]


@pytest.fixture
async def usage_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(
            Base.metadata.create_all,
            tables=SOURCE_TABLES,
        )
    async with async_sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


def log(line_id, amount, when, *, project="project-a", request_id=None):
    return UsageLog(
        id=line_id,
        org_id="tenant-a",
        project_id=project,
        timestamp=when,
        department_id="department",
        team_id="team",
        user_id="user",
        model="model",
        input_tokens=1,
        output_tokens=1,
        cost_usd=Decimal(amount),
        latency_ms=1,
        status_code=200,
        request_id=request_id,
    )


def attempt(request_id, when, *, project="project-a", amount="3.00", state="settled"):
    return MeteringAttempt(
        tenant_id="tenant-a",
        request_id=request_id,
        owner_id="user",
        model_id="model",
        request_sha256="a" * 64,
        submitted_sha256="b" * 64,
        pricing_revision="price-1",
        quote_snapshot={"total_usd": amount},
        attribution_snapshot={"project_attribution": {"project_id": project, "run_id": "run-1"}} if project else {},
        bound_usd=Decimal(amount),
        state=state,
        revision=1,
        producer_epoch=1,
        prepare_deadline=when,
        completion_deadline=when + timedelta(minutes=5),
        admission_key="admission",
        final_key="final",
        final_version="v1" if state == "settled" else None,
        final_sha256="c" * 64 if state == "settled" else None,
        created_at=when,
        updated_at=when,
    )


@pytest.mark.asyncio
async def test_source_page_six_distinct_lines_and_basis_totals(usage_db):
    when = datetime(2026, 1, 1, tzinfo=UTC)
    usage_db.add_all(
        [
            attempt("request-1", when, amount="3.00"),
            attempt("request-2", when + timedelta(seconds=1), amount="0", state="unknown"),
            log("m1", "2.50", when + timedelta(seconds=1), request_id="request-1"),
            log("z1", "0", when + timedelta(seconds=3)),
            BudgetSettlementReceipt(
                org_id="tenant-a", request_id="request-1", user_id="user", cost_usd=Decimal("2.00"), total_tokens=2, allocation_key="allocation"
            ),
        ]
    )
    await usage_db.commit()
    pages = []
    cursor = None
    for _ in range(4):
        page = await export_page(
            usage_db,
            tenant_id="tenant-a",
            project_id="project-a",
            source_stream="project",
            policy_revision="policy-1",
            limit=2,
            cursor=cursor,
            secret="test-secret",
        )
        pages.append(page)
        cursor = page["next_cursor"]
        if page["complete"]:
            break
    lines = [line for page in pages for line in page["items"]]
    schema = json.loads((Path(__file__).resolve().parents[3] / "insights/schemas/usage-evidence-v1.json").read_text())
    assert all(Draft202012Validator(schema).is_valid(page) for page in pages)
    assert len(lines) == len({line["source_event_id"] for line in lines}) == 6
    assert len(pages) == 3
    assert all(len(page["items"]) <= 2 for page in pages)
    assert len({page["high_watermark"] for page in pages}) == 1
    assert sum((Decimal(line["amount"]) for line in lines if line["basis"] == "estimated"), Decimal(0)) == Decimal("3.00")
    assert sum((Decimal(line["amount"]) for line in lines if line["basis"] == "settled"), Decimal(0)) == Decimal("2.00")
    metered = [line for line in lines if line["basis"] == "metered"]
    assert sum((Decimal(line["amount"]) for line in metered if line["amount_state"] == "known"), Decimal(0)) == Decimal("2.50")
    assert [(line["line_id"], line["amount_state"], line["amount"]) for line in metered if line["amount_state"] == "unknown"] == [
        ("unmetered:request-2", "unknown", None)
    ]
    assert [line["amount"] for line in lines if line["line_id"] == "usage:z1"] == ["0.000000"]


@pytest.mark.asyncio
async def test_invalid_bounds_and_cursor_scope_never_release_rows(usage_db):
    first = await export_page(
        usage_db,
        tenant_id="tenant-a",
        project_id="project-a",
        source_stream="project",
        policy_revision="policy-1",
        limit=1,
        cursor=None,
        secret="test-secret",
    )
    assert first["complete"] and first["next_cursor"] is None
    with pytest.raises(HTTPException) as error:
        _read_cursor("invalid", "test-secret", ("tenant-a", "project-a", "project", "policy-1", 1))
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_cursor_cannot_change_project_or_limit(usage_db):
    usage_db.add(log("line-a", "1.00", datetime(2026, 1, 1, tzinfo=UTC)))
    usage_db.add(log("line-b", "2.00", datetime(2026, 1, 2, tzinfo=UTC)))
    await usage_db.commit()
    first = await export_page(
        usage_db,
        tenant_id="tenant-a",
        project_id="project-a",
        source_stream="project",
        policy_revision="policy-1",
        limit=1,
        cursor=None,
        secret="test-secret",
    )
    assert not first["complete"]
    for change in ({"project_id": "project-b"}, {"policy_revision": "policy-2"}, {"limit": 2}):
        with pytest.raises(HTTPException) as error:
            options = dict(
                tenant_id="tenant-a",
                project_id="project-a",
                source_stream="project",
                policy_revision="policy-1",
                limit=1,
                cursor=first["next_cursor"],
                secret="test-secret",
            )
            options.update(change)
            await export_page(
                usage_db,
                **options,
            )
        assert error.value.status_code == 409


def test_export_is_mounted_under_verified_internal_authority():
    matches = [route for route in router.routes if route.path == "/internal/v1/insights/usage-export"]
    assert len(matches) == 1
    assert matches[0].methods == {"GET"}
    assert classify_internal_route(matches[0]).verifier == "registered_iam"


@pytest.mark.asyncio
async def test_unfinished_attempts_and_unattributed_lines_stay_in_their_source_stream(usage_db):
    when = datetime(2026, 1, 1, tzinfo=UTC)
    usage_db.add_all(
        [
            attempt("prepared", when, state="prepared"),
            attempt("retry", when, state="quarantined"),
            attempt("cancelled", when, state="cancelled_unsubmitted"),
            attempt("unattributed", when, project=None, state="unknown"),
            log("x1", "1.25", when, project=None, request_id="unattributed"),
        ]
    )
    await usage_db.commit()
    project = await export_page(
        usage_db,
        tenant_id="tenant-a",
        project_id="project-a",
        source_stream="project",
        policy_revision="policy-1",
        limit=20,
        cursor=None,
        secret="secret",
    )
    tenant = await export_page(
        usage_db,
        tenant_id="tenant-a",
        project_id=None,
        source_stream="tenant-reconciliation",
        policy_revision="policy-1",
        limit=20,
        cursor=None,
        secret="secret",
    )
    assert {item["line_id"] for item in project["items"]} == {
        "attempt:prepared",
        "unmetered:prepared",
        "attempt:retry",
        "unmetered:retry",
        "attempt:cancelled",
        "unmetered:cancelled",
    }
    assert {item["line_id"] for item in tenant["items"]} == {"attempt:unattributed", "usage:x1"}
    assert all(item["project_id"] == "project-a" for item in project["items"])
    assert all(item["project_id"] is None for item in tenant["items"])


@pytest.mark.asyncio
async def test_settlement_uses_attempt_scope_not_colliding_usage_request_id(usage_db):
    when = datetime(2026, 1, 1, tzinfo=UTC)
    usage_db.add_all(
        [
            attempt("shared", when),
            log("a", "2", when, request_id="shared"),
            log("b", "9", when, project="project-b", request_id="shared"),
            BudgetPricingCorrection(
                org_id="tenant-a",
                request_id="shared",
                correction_id="adjust",
                credit_usd=Decimal("0.25"),
                original_decision={},
                corrected_decision={},
                allocation_key="allocation",
                source_key="fixture",
                actor="operator",
                created_at=when + timedelta(seconds=1),
            ),
            BudgetSettlementReceipt(
                org_id="tenant-a", request_id="shared", user_id="user", cost_usd=Decimal("2"), total_tokens=2, allocation_key="allocation"
            ),
        ]
    )
    await usage_db.commit()
    pages = [
        await export_page(
            usage_db,
            tenant_id="tenant-a",
            project_id=project,
            source_stream="project",
            policy_revision="policy-1",
            limit=10,
            cursor=None,
            secret="secret",
        )
        for project in ("project-a", "project-b")
    ]
    assert [item["line_id"] for item in pages[0]["items"]].count("settled:shared") == 1
    assert {item["line_id"] for item in pages[1]["items"]} == {"usage:b"}
    assert pages[1]["items"][0]["amount"] == "9.000000"


@pytest.mark.asyncio
async def test_tenant_reconciliation_requires_separate_capability(usage_db):
    usage_db.add(log("x1", "1.25", datetime(2026, 1, 1, tzinfo=UTC), project=None))
    await usage_db.commit()
    actor = SimpleNamespace(
        account_type="service",
        auth_source="iam",
        scope="internal",
        user_id="worker",
        agent_registry_id="registry",
        org_id="tenant-a",
        credential_scopes={"internal:insights:usage-export"},
    )
    request = SimpleNamespace(state=SimpleNamespace(token_context=actor))
    with pytest.raises(HTTPException) as error:
        await usage_export_module.usage_export(request, None, None, "tenant-reconciliation", 2, None, None, None, usage_db)
    assert error.value.status_code == 403
    assert error.value.detail == "access denied"
    actor.credential_scopes.add("internal:insights:usage-reconcile")
    page = await usage_export_module.usage_export(request, None, None, "tenant-reconciliation", 2, None, None, None, usage_db)
    assert [item["line_id"] for item in page["items"]] == ["usage:x1"]


@pytest.mark.parametrize("release", ["revoke", "change-scope"])
@pytest.mark.asyncio
async def test_release_barrier_revocation_returns_generic_denial_without_page(usage_db, monkeypatch, release):
    usage_db.add(log("private", "1", datetime(2026, 1, 1, tzinfo=UTC)))
    await usage_db.commit()
    actor = SimpleNamespace(
        account_type="service",
        auth_source="iam",
        scope="internal",
        user_id="worker",
        agent_registry_id="registry",
        org_id="tenant-a",
        credential_scopes={"internal:insights:usage-export"},
    )
    request = SimpleNamespace(state=SimpleNamespace(token_context=actor))
    grant = SimpleNamespace(id="grant", revision=1, binding_generation=1, tenant_id="tenant-a", operations=["product:read"], sources=["source"])
    state = {"current": grant}

    async def current_grant(*args):
        return state["current"]

    async def page_then_revoke(*args, **kwargs):
        page = await export_page(*args, **kwargs)
        assert page["items"]
        state["current"] = (
            None
            if release == "revoke"
            else SimpleNamespace(
                id="grant", revision=1, binding_generation=1, tenant_id="tenant-a", operations=["product:read"], sources=["different-source"]
            )
        )
        return page

    monkeypatch.setattr(usage_export_module, "service_product_scope", current_grant)
    monkeypatch.setattr(usage_export_module, "export_page", page_then_revoke)
    with pytest.raises(HTTPException) as error:
        await usage_export_module.usage_export(request, "product", "project-a", "project", 2, None, "grant", None, usage_db)
    assert error.value.status_code == 403
    assert error.value.detail == "access denied"
    assert "private" not in str(error.value.detail)
    assert "cursor" not in str(error.value.detail)


@pytest.mark.parametrize("with_attempt", [True, False])
@pytest.mark.asyncio
async def test_immutable_receipt_and_correction_preserve_previous_snapshot(usage_db, monkeypatch, with_attempt):
    when = datetime(2026, 1, 1, tzinfo=UTC)

    class Clock(datetime):
        instant = when + timedelta(seconds=4)

        @classmethod
        def now(cls, tz=None):
            return cls.instant

    monkeypatch.setattr(usage_export_module, "datetime", Clock)
    usage_db.add_all(
        [
            log("m1", "2.50", when + timedelta(seconds=1), request_id="request-1"),
            BudgetSettlementReceipt(
                org_id="tenant-a",
                request_id="request-1",
                user_id="user",
                cost_usd=Decimal("2.00"),
                total_tokens=2,
                allocation_key="allocation",
                created_at=when + timedelta(seconds=2),
            ),
        ]
    )
    if with_attempt:
        usage_db.add(attempt("request-1", when, amount="3"))
    else:
        usage_db.add(log("earlier", "0", when))
    await usage_db.commit()

    async def collect(cursor, limit=1):
        lines = []
        while True:
            result = await export_page(
                usage_db,
                tenant_id="tenant-a",
                project_id="project-a",
                source_stream="project",
                policy_revision="policy-1",
                limit=limit,
                cursor=cursor,
                secret="secret",
            )
            lines.extend(result["items"])
            if result["complete"]:
                return lines
            cursor = result["next_cursor"]

    first = await export_page(
        usage_db,
        tenant_id="tenant-a",
        project_id="project-a",
        source_stream="project",
        policy_revision="policy-1",
        limit=1,
        cursor=None,
        secret="secret",
    )
    assert [item["line_id"] for item in first["items"]] == ["attempt:request-1" if with_attempt else "usage:earlier"]
    old_cursor = first["next_cursor"]
    usage = await usage_db.get(UsageLog, "m1")
    usage.cost_usd = Decimal("3.00")
    if with_attempt:
        source_attempt = await usage_db.get(MeteringAttempt, ("tenant-a", "request-1"))
        source_attempt.updated_at = when + timedelta(seconds=9)
    usage_db.add(
        BudgetPricingCorrection(
            org_id="tenant-a",
            request_id="request-1",
            correction_id="adjust-1",
            credit_usd=Decimal("-0.50"),
            original_decision={},
            corrected_decision={},
            allocation_key="allocation",
            source_key="fixture",
            actor="operator",
            created_at=when + timedelta(seconds=6),
        )
    )
    await usage_db.commit()
    old_lines = first["items"] + await collect(old_cursor)
    assert [(item["line_id"], item["amount"]) for item in old_lines] == (
        [("attempt:request-1", "3")] if with_attempt else [("usage:earlier", "0.000000")]
    ) + [
        ("usage:m1", "2.500000"),
        ("settled:request-1", "2.000000"),
    ]
    assert old_lines == first["items"] + await collect(old_cursor)

    Clock.instant = when + timedelta(seconds=10)
    new_lines = await collect(None)
    assert [(item["line_id"], item["amount"], item["adjustment_of"]) for item in new_lines if item["basis"] == "settled"] == [
        ("settled:request-1", "2.000000", None),
        ("correction-settled:adjust-1:request-1", "0.500000", "settled:request-1"),
    ]
    assert sum(Decimal(item["amount"]) for item in new_lines if item["basis"] == "settled") == Decimal("2.50")
    assert sum(Decimal(item["amount"]) for item in new_lines if item["basis"] == "metered") == Decimal("3.00")
    assert len(new_lines) == len({item["source_event_id"] for item in new_lines}) == 5


@pytest.mark.asyncio
async def test_postgres_snapshot_excludes_flushed_late_commit_and_survives_restart(pg_server):
    with conftest_postgres.postgres_database(pg_server) as url:
        engine = create_async_engine(conftest_postgres.to_async_url(url))
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all, tables=SOURCE_TABLES)
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            when = datetime(2026, 1, 1, tzinfo=UTC)
            async with sessions() as seed:
                seed.add(attempt("request-1", when))
                await seed.commit()
            options = dict(
                tenant_id="tenant-a", project_id="project-a", source_stream="project", policy_revision="policy-1", limit=1, secret="secret"
            )
            async with sessions() as writer, sessions() as reader:
                writer.add(log("m1", "2.50", when + timedelta(seconds=1), request_id="request-1"))
                await writer.flush()
                first = await export_page(reader, cursor=None, **options)
                before = await export_page(reader, cursor=first["next_cursor"], **options)
                await writer.commit()
            async with sessions() as restarted_reader:
                replay = await export_page(restarted_reader, cursor=first["next_cursor"], **options)
                assert replay == before
                assert replay["complete"]
                assert [(item["line_id"], item["amount_state"], item["amount"]) for item in replay["items"]] == [
                    ("unmetered:request-1", "unknown", None)
                ]
                fresh = await export_page(restarted_reader, cursor=None, **options)
                fresh_last = await export_page(restarted_reader, cursor=fresh["next_cursor"], **options)
                assert [(item["line_id"], item["amount"]) for item in fresh_last["items"]] == [("usage:m1", "2.500000")]
                assert await restarted_reader.scalar(select(UsageExportSnapshotLine.snapshot_id).limit(1))
        finally:
            await engine.dispose()


@pytest.mark.asyncio
async def test_postgres_snapshot_keeps_one_committed_view_across_source_batches(pg_server, monkeypatch):
    with conftest_postgres.postgres_database(pg_server) as url:
        engine = create_async_engine(conftest_postgres.to_async_url(url))
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all, tables=SOURCE_TABLES)
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            when = datetime(2026, 1, 1, tzinfo=UTC)
            async with sessions() as writer, sessions() as reader:
                writer.add_all([log(f"m{index:03}", "1", when + timedelta(seconds=index)) for index in range(501)])
                await writer.commit()
                writer.add(log("late", "9", when + timedelta(seconds=502)))
                await writer.flush()
                original = usage_export_module._source_lines
                calls = 0

                async def commit_after_first_batch(*args):
                    nonlocal calls
                    result = await original(*args)
                    calls += 1
                    if calls == 1:
                        await writer.commit()
                    return result

                monkeypatch.setattr(usage_export_module, "_source_lines", commit_after_first_batch)
                options = dict(
                    tenant_id="tenant-a", project_id="project-a", source_stream="project", policy_revision="policy-1", limit=500, secret="secret"
                )
                first = await export_page(reader, cursor=None, **options)
                last = await export_page(reader, cursor=first["next_cursor"], **options)
                assert calls == 2
                assert len(first["items"]) == 500
                assert [(item["line_id"], item["amount"]) for item in last["items"]] == [("usage:m500", "1.000000")]
                assert last["complete"]
                assert await export_page(reader, cursor=first["next_cursor"], **options) == last
                fresh = await export_page(reader, cursor=None, **options)
                fresh_last = await export_page(reader, cursor=fresh["next_cursor"], **options)
                assert {item["line_id"] for item in fresh_last["items"]} == {"usage:m500", "usage:late"}
        finally:
            await engine.dispose()


@pytest.mark.asyncio
async def test_snapshot_timeout_never_commits_partial_evidence(usage_db, monkeypatch):
    async def fail_source(*args):
        raise TimeoutError

    monkeypatch.setattr(usage_export_module, "_source_lines", fail_source)
    with pytest.raises(HTTPException) as error:
        await export_page(
            usage_db,
            tenant_id="tenant-a",
            project_id="project-a",
            source_stream="project",
            policy_revision="policy-1",
            limit=2,
            cursor=None,
            secret="secret",
        )
    assert error.value.status_code == 503
    assert error.value.detail == "source unavailable"
    assert (await usage_db.scalars(select(UsageExportSnapshot))).all() == []
    assert (await usage_db.scalars(select(UsageExportSnapshotLine))).all() == []


@pytest.mark.parametrize("project", ["project-a", None])
@pytest.mark.asyncio
async def test_absent_attempt_exports_receipt_and_each_correction_basis(usage_db, project):
    when = datetime(2026, 1, 1, tzinfo=UTC)
    usage_db.add_all(
        [
            log("m1", "1.75", when, project=project, request_id="request-1"),
            BudgetSettlementReceipt(
                org_id="tenant-a",
                request_id="request-1",
                user_id="user",
                cost_usd=Decimal("2"),
                total_tokens=2,
                allocation_key="allocation",
                created_at=when + timedelta(seconds=1),
            ),
            BudgetPricingCorrection(
                org_id="tenant-a",
                request_id="request-1",
                correction_id="adjust",
                credit_usd=Decimal("0.25"),
                original_decision={},
                corrected_decision={},
                allocation_key="allocation",
                source_key="fixture",
                actor="operator",
                created_at=when + timedelta(seconds=2),
            ),
        ]
    )
    await usage_db.commit()
    result = await export_page(
        usage_db,
        tenant_id="tenant-a",
        project_id=project,
        source_stream="project" if project else "tenant-reconciliation",
        policy_revision="policy-1",
        limit=20,
        cursor=None,
        secret="secret",
    )
    assert result["complete"]
    assert [(item["line_id"], item["amount"], item["basis"], item["adjustment_of"]) for item in result["items"]] == [
        ("usage:m1", "2.000000", "metered", None),
        ("settled:request-1", "2.000000", "settled", None),
        ("correction-metered:adjust:request-1", "-0.250000", "metered", "usage:m1"),
        ("correction-settled:adjust:request-1", "-0.250000", "settled", "settled:request-1"),
    ]
    for basis in ("metered", "settled"):
        assert sum(Decimal(item["amount"]) for item in result["items"] if item["basis"] == basis) == Decimal("1.75")


@pytest.mark.parametrize("collision", ["project", "user", "tenant"])
@pytest.mark.asyncio
async def test_absent_attempt_never_borrows_ambiguous_or_foreign_attribution(usage_db, collision):
    when = datetime(2026, 1, 1, tzinfo=UTC)
    usage_db.add(log("a", "1.75", when, request_id="shared"))
    foreign = log("b", "9", when, project="project-b", request_id="shared")
    if collision == "tenant":
        foreign.org_id = "tenant-b"
    if collision != "user":
        usage_db.add(foreign)
    usage_db.add_all(
        [
            BudgetSettlementReceipt(
                org_id="tenant-a",
                request_id="shared",
                user_id="different-user" if collision == "user" else "user",
                cost_usd=Decimal("2"),
                total_tokens=2,
                allocation_key="allocation",
                created_at=when,
            ),
            BudgetPricingCorrection(
                org_id="tenant-a",
                request_id="shared",
                correction_id="adjust",
                credit_usd=Decimal("0.25"),
                original_decision={},
                corrected_decision={},
                allocation_key="allocation",
                source_key="fixture",
                actor="operator",
                created_at=when,
            ),
        ]
    )
    await usage_db.commit()
    result = await export_page(
        usage_db,
        tenant_id="tenant-a",
        project_id="project-a",
        source_stream="project",
        policy_revision="policy-1",
        limit=20,
        cursor=None,
        secret="secret",
    )
    if collision == "tenant":
        assert len(result["items"]) == 4
        assert all(item["tenant_id"] == "tenant-a" and item["project_id"] == "project-a" for item in result["items"])
        assert next(item["amount"] for item in result["items"] if item["line_id"] == "usage:a") == "2.000000"
    else:
        assert [(item["line_id"], item["amount"]) for item in result["items"]] == [("usage:a", "1.750000")]
