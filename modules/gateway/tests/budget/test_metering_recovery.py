"""Recovery entrypoint against killed Responses children and independent SQL/journal evidence."""

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta

import psycopg2
import pytest
import rfc8785
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from src.budget.metering_admission import MeteringAccountingUnresolvedError
from src.budget.metering_recovery import scan_metering_attempts
from src.usage.metering_journal import ImmutableMeteringJournal
from tests.budget.test_metering_scope_admission import admission_for, context, insert_budget, prepare
from tests.migrations.conftest_postgres import to_async_url
from tests.proxy.test_mantle_receipt_process_kill import BUCKET, FileBackedS3, kill_worker, object_path, read_attempt

pytest_plugins = ("tests.proxy.test_mantle_receipt_process_kill",)


async def scan(pg_url, root, *, client=None, now=None):
    engine = create_async_engine(to_async_url(pg_url), poolclass=NullPool)
    try:
        return await scan_metering_attempts(
            async_sessionmaker(engine, expire_on_commit=False),
            ImmutableMeteringJournal(BUCKET, region="us-east-1", client=client or FileBackedS3(root)),
            now=now or datetime.now(UTC) + timedelta(hours=2),
        )
    finally:
        await engine.dispose()


def accounting(pg_url, request_id):
    with psycopg2.connect(pg_url) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT org_id, user_id, cost_usd, total_tokens FROM budget_settlement_receipts WHERE request_id=%s", (request_id,))
        receipts = cursor.fetchall()
        cursor.execute("SELECT org_id, user_id, cost_usd, input_tokens, output_tokens FROM usage_logs WHERE request_id=%s", (request_id,))
        usage = cursor.fetchall()
        cursor.execute("SELECT entity_type, total_cost_usd, request_count FROM budget_usage ORDER BY entity_type, period_type")
        debits = cursor.fetchall()
    return receipts, usage, debits


def assert_one_charge(pg_url, request_id):
    receipts, usage, debits = accounting(pg_url, request_id)
    assert len(receipts) == 1 and receipts[0][:2] == ("tenant-1", "owner-1")
    assert receipts[0][2] > 0 and receipts[0][3] == 3
    assert usage == [("tenant-1", "owner-1", receipts[0][2], 1, 2)]
    assert len(debits) == 9
    assert all(cost == receipts[0][2] and count == 1 for _, cost, count in debits)


@pytest.mark.parametrize("stage", ["before", "after", "after_pointer"])
def test_killed_responses_are_classified_or_recovered_without_manual_sql(metering_db, tmp_path, stage):
    kill_worker(metering_db, tmp_path, stage)
    request_id = f"killed-{stage}"
    initial, scope_count, usage_count, receipt_count = read_attempt(metering_db, request_id)
    assert initial[0] == "dispatch_armed" and scope_count == 3
    assert usage_count == receipt_count == 0
    assert object_path(tmp_path, initial[5]).exists() is (stage != "before")
    if stage == "after":
        assert initial[6] is None
    result, next_cursor = asyncio.run(scan(metering_db, tmp_path))
    assert next_cursor is None
    assert result == ["unknown" if stage == "before" else "settled"]
    updated = read_attempt(metering_db, request_id)
    if stage == "before":
        assert updated[0][0] == "unknown" and updated[0][6] is None
        assert accounting(metering_db, request_id) == ([], [], [])
        with psycopg2.connect(metering_db) as connection, connection.cursor() as cursor:
            insert_budget(cursor, "tenant-1", "org", "tenant-1", 0, enforcement_mode="soft")

        async def reject_affected_spend():
            admission, engine = admission_for(metering_db, ImmutableMeteringJournal(BUCKET, region="us-east-1", client=FileBackedS3(tmp_path)))
            try:
                with pytest.raises(MeteringAccountingUnresolvedError):
                    await prepare(admission, context(), "denied-after-scan")
            finally:
                await engine.dispose()

        asyncio.run(reject_affected_spend())
        assert read_attempt(metering_db, "denied-after-scan")[0] is None
    else:
        assert updated[0][0] == "settled" and updated[0][6] == "fixture-v1"
        assert_one_charge(metering_db, request_id)
        assert asyncio.run(scan(metering_db, tmp_path))[0] == []


def test_competing_scanners_recover_pointerless_receipt_once(metering_db, tmp_path):
    kill_worker(metering_db, tmp_path, "after")

    async def compete():
        return await asyncio.gather(scan(metering_db, tmp_path), scan(metering_db, tmp_path))

    results = asyncio.run(compete())
    assert any("settled" in statuses for statuses, _ in results)
    assert_one_charge(metering_db, "killed-after")


@pytest.mark.parametrize("fence_column", ["revision", "producer_epoch"])
def test_stale_revision_or_epoch_cannot_attach_receipt_after_network_read(metering_db, tmp_path, fence_column):
    kill_worker(metering_db, tmp_path, "after")

    class EpochChangingS3(FileBackedS3):
        changed = False

        def get_object(self, **kwargs):
            if not self.changed:
                self.changed = True
                with psycopg2.connect(metering_db) as connection, connection.cursor() as cursor:
                    statement = {
                        "revision": "UPDATE metering_attempts SET revision=revision+1 WHERE request_id='killed-after'",
                        "producer_epoch": "UPDATE metering_attempts SET producer_epoch=producer_epoch+1 WHERE request_id='killed-after'",
                    }[fence_column]
                    cursor.execute(statement)
            return super().get_object(**kwargs)

    assert asyncio.run(scan(metering_db, tmp_path, client=EpochChangingS3(tmp_path)))[0] == ["stale"]
    assert read_attempt(metering_db, "killed-after")[0][6] is None
    assert accounting(metering_db, "killed-after") == ([], [], [])
    assert asyncio.run(scan(metering_db, tmp_path))[0] == ["settled"]
    assert_one_charge(metering_db, "killed-after")


def test_conflicting_final_evidence_quarantines_without_guessing_usage(metering_db, tmp_path):
    kill_worker(metering_db, tmp_path, "after")
    attempt = read_attempt(metering_db, "killed-after")[0]
    path = object_path(tmp_path, attempt[5])
    original = path.read_bytes()
    payload = json.loads(original)
    payload["admission_sha256"] = "0" * 64
    path.write_bytes(rfc8785.dumps(payload))
    assert asyncio.run(scan(metering_db, tmp_path))[0] == ["quarantined"]
    assert read_attempt(metering_db, "killed-after")[0][0] == "quarantined"
    assert accounting(metering_db, "killed-after") == ([], [], [])
    path.write_bytes(original)
    assert asyncio.run(scan(metering_db, tmp_path))[0] == ["quarantined"]
    assert accounting(metering_db, "killed-after") == ([], [], [])
    with psycopg2.connect(metering_db) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT action, disposition FROM metering_reconciliation_events WHERE request_id='killed-after'")
        assert cursor.fetchall() == [("quarantine", "quarantined")]


def test_scan_pages_past_unresolved_exposure_to_receipted_attempt(metering_db, tmp_path):
    kill_worker(metering_db, tmp_path, "before")
    kill_worker(metering_db, tmp_path, "after")

    async def pages():
        engine = create_async_engine(to_async_url(metering_db), poolclass=NullPool)
        journal = ImmutableMeteringJournal(BUCKET, region="us-east-1", client=FileBackedS3(tmp_path))
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            first, cursor = await scan_metering_attempts(factory, journal, now=datetime.now(UTC) + timedelta(hours=2), limit=1)
            assert first == ["unknown"] and cursor is not None
            second, next_cursor = await scan_metering_attempts(factory, journal, now=datetime.now(UTC) + timedelta(hours=2), limit=1, cursor=cursor)
            assert second == ["settled"] and next_cursor is not None
        finally:
            await engine.dispose()

    asyncio.run(pages())
    assert read_attempt(metering_db, "killed-before")[0][0] == "unknown"
    assert_one_charge(metering_db, "killed-after")


def test_delayed_journal_respects_scan_deadline_and_next_page_progresses(metering_db, tmp_path):
    kill_worker(metering_db, tmp_path, "before")
    kill_worker(metering_db, tmp_path, "after")

    class DelayedJournal(ImmutableMeteringJournal):
        async def discover_final(self, admission, *, deadline):
            if admission.request_id == "killed-before":
                await asyncio.sleep(1)
            return await super().discover_final(admission, deadline=deadline)

    async def pages():
        engine = create_async_engine(to_async_url(metering_db), poolclass=NullPool)
        client = FileBackedS3(tmp_path)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            started = time.monotonic()
            held, cursor = await scan_metering_attempts(
                factory,
                DelayedJournal(BUCKET, region="us-east-1", client=client),
                now=datetime.now(UTC) + timedelta(hours=2),
                limit=1,
                budget_seconds=0.2,
            )
            assert time.monotonic() - started < 0.8
            assert held == ["held"] and cursor is not None
            settled, _ = await scan_metering_attempts(
                factory,
                ImmutableMeteringJournal(BUCKET, region="us-east-1", client=client),
                now=datetime.now(UTC) + timedelta(hours=2),
                limit=1,
                cursor=cursor,
            )
            assert settled == ["settled"]
        finally:
            await engine.dispose()

    asyncio.run(pages())
    assert read_attempt(metering_db, "killed-before")[0][0] == "dispatch_armed"
    assert accounting(metering_db, "killed-before")[:2] == ([], [])
    assert_one_charge(metering_db, "killed-after")


def test_held_attempt_row_lock_does_not_block_later_healthy_candidate(metering_db, tmp_path):
    kill_worker(metering_db, tmp_path, "before")
    kill_worker(metering_db, tmp_path, "after")
    with psycopg2.connect(metering_db) as blocker, blocker.cursor() as cursor:
        cursor.execute("SELECT request_id FROM metering_attempts WHERE request_id='killed-before' FOR UPDATE")
        started = time.monotonic()
        results, _ = asyncio.run(scan(metering_db, tmp_path))
        assert time.monotonic() - started < 4
        assert results == ["held", "settled"]
        assert read_attempt(metering_db, "killed-before")[0][0] == "dispatch_armed"
        assert accounting(metering_db, "killed-before")[:2] == ([], [])
    assert_one_charge(metering_db, "killed-after")


def test_expired_prepared_attempt_is_not_released_by_recovery(metering_db, tmp_path):
    async def prepare_expired():
        admission, engine = admission_for(metering_db, ImmutableMeteringJournal(BUCKET, region="us-east-1", client=FileBackedS3(tmp_path)))
        try:
            await prepare(admission, context(), "expired-prepared")
        finally:
            await engine.dispose()

    asyncio.run(prepare_expired())
    with psycopg2.connect(metering_db) as connection, connection.cursor() as cursor:
        cursor.execute("UPDATE metering_attempts SET prepare_deadline=NOW()-interval '1 hour' WHERE request_id='expired-prepared'")
    assert asyncio.run(scan(metering_db, tmp_path))[0] == []
    with psycopg2.connect(metering_db) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT state FROM metering_attempts WHERE request_id='expired-prepared'")
        assert cursor.fetchone() == ("prepared",)
        cursor.execute("SELECT count(*) FROM metering_attempt_scopes WHERE request_id='expired-prepared'")
        assert cursor.fetchone() == (3,)

    async def reject_same_scope():
        admission, engine = admission_for(metering_db, ImmutableMeteringJournal(BUCKET, region="us-east-1", client=FileBackedS3(tmp_path)))
        try:
            with pytest.raises(MeteringAccountingUnresolvedError):
                await prepare(admission, context(), "denied-expired-prepared")
        finally:
            await engine.dispose()

    asyncio.run(reject_same_scope())
    assert read_attempt(metering_db, "denied-expired-prepared")[0] is None


@pytest.mark.asyncio
async def test_recovery_rejects_unbounded_page_and_scan():
    with pytest.raises(ValueError, match="1–100"):
        await scan_metering_attempts(None, None, limit=101)
    with pytest.raises(ValueError, match="at most 30 seconds"):
        await scan_metering_attempts(None, None, budget_seconds=31)


@pytest.mark.asyncio
async def test_recovery_loop_advances_cursor_and_stops_cleanly(monkeypatch):
    from src.budget import metering_recovery

    seen = []
    second_scan = asyncio.Event()
    page_cursor = (datetime.now(UTC), "tenant-1", "attempt-1")

    async def fake_scan(_session_factory, _journal, *, cursor=None):
        seen.append(cursor)
        if len(seen) == 2:
            second_scan.set()
        return [], page_cursor if cursor is None else None

    monkeypatch.setattr(metering_recovery, "scan_metering_attempts", fake_scan)
    task = asyncio.create_task(metering_recovery.maintain_metering_recovery(object(), object(), interval_seconds=0.01))
    try:
        await asyncio.wait_for(second_scan.wait(), timeout=1)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert seen[:2] == [None, page_cursor]
