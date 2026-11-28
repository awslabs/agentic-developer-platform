"""A Crew box tells its owner whether its home is still being backed up.

The capture fails open: a refused capture never blocks a stop, and before this the only trace was
a ``dev_box_events`` row the owner cannot read. The owner's box refused every capture from
2026-11-06 to 2026-11-10 — 33 stops in a row, zero verified checkpoints — and they found out by
accident. GET /cloud-desktops now carries the age of the last verified capture, what the most
recent attempt did and the refusal the host named.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from src.shared.models.crew_checkpoint import CrewCheckpoint
from src.shared.models.crew_executor import CrewExecutor
from src.shared.models.dev_box import DevBox, DevBoxEvent, DevBoxOperation
from tests.cloud_desktop.test_routes import client, context, create

pytest_plugins = ("tests.cloud_desktop.test_routes",)


@pytest.fixture(autouse=True)
def checkpoints_enabled(monkeypatch):
    monkeypatch.setenv("ADP_CREW_CHECKPOINTS_ENABLED", "true")


async def running_box(database, *, profile="crew"):
    http = client(database, context("alice-sub"))
    accepted = create(http, profile=profile).json()
    async with database() as db:
        box = await db.get(DevBox, accepted["desktop_id"])
        box.status = box.observed_state = "running"
        operation = await db.get(DevBoxOperation, accepted["operation_id"])
        operation.status = "succeeded"
        await db.commit()
    return http, accepted["desktop_id"], accepted["operation_id"]


async def verified_capture(database, box_id, *, captured_at, sequence=1, size=10 * 1024 * 1024, target_kind="ec2-instance"):
    async with database() as db:
        executor = await db.scalar(select(CrewExecutor).where(CrewExecutor.user_id == "alice"))
        if executor is None:
            executor = CrewExecutor(
                id="executor-one",
                tenant_id="one",
                user_id="alice",
                target_kind="ec2-instance",
                generation=1,
                state="ready",
                owner_key="a" * 52,
                dev_box_id=box_id,
                target_ref=box_id,
            )
            db.add(executor)
            await db.flush()
        db.add(
            CrewCheckpoint(
                id=f"checkpoint-{sequence}",
                executor_id=executor.id,
                tenant_id="one",
                user_id="alice",
                owner_key="a" * 52,
                target_kind=target_kind,
                generation=1,
                sequence=sequence,
                idempotency_key=f"host:{sequence}",
                status="verified",
                crew_version="0.11.2",
                archive_size=size,
                captured_at=captured_at,
                verified_at=captured_at,
            )
        )
        await db.commit()


async def pre_stop_event(database, box_id, operation_id, outcome, *, detail=None, created_at=None):
    async with database() as db:
        box = await db.get(DevBox, box_id)
        db.add(
            DevBoxEvent(
                id=f"event-{outcome}-{created_at or datetime.now(UTC)}",
                box_id=box.id,
                user_id=box.user_id,
                org_id=box.org_id,
                deployment_id=box.deployment_id,
                machine_generation=box.machine_generation,
                operation_id=operation_id,
                event_type=f"pre_stop_checkpoint_{outcome}",
                detail=detail,
                created_at=created_at or datetime.now(UTC),
            )
        )
        await db.commit()


@pytest.mark.asyncio
async def test_a_fresh_verified_capture_reads_healthy(database):
    http, box_id, operation_id = await running_box(database)
    await verified_capture(database, box_id, captured_at=datetime.now(UTC) - timedelta(minutes=8))
    await pre_stop_event(database, box_id, operation_id, "verified")
    health = http.get(f"/cloud-desktops/{box_id}").json()["crew_checkpoint"]
    assert health["state"] == "healthy"
    assert health["consecutive_failures"] == 0 and health["refusal_reason"] is None
    assert health["last_attempt_outcome"] == "verified" and health["archive_size"] == 10 * 1024 * 1024
    assert health["last_verified_at"] is not None
    assert http.get("/cloud-desktops").json()["items"][0]["crew_checkpoint"]["state"] == "healthy"


@pytest.mark.asyncio
async def test_disabled_capability_preserves_verified_and_failed_history(database, monkeypatch):
    http, box_id, operation_id = await running_box(database)
    await verified_capture(database, box_id, captured_at=datetime.now(UTC) - timedelta(days=2))
    await pre_stop_event(database, box_id, operation_id, "failed", detail="CheckpointRefused: previous storage failure")
    before = http.get(f"/cloud-desktops/{box_id}").json()["crew_checkpoint"]
    assert before["state"] == "failing"
    monkeypatch.setenv("ADP_CREW_CHECKPOINTS_ENABLED", "false")
    disabled = http.get(f"/cloud-desktops/{box_id}").json()["crew_checkpoint"]
    assert disabled == {**before, "state": "disabled"}
    monkeypatch.setenv("ADP_CREW_CHECKPOINTS_ENABLED", "true")
    assert http.get(f"/cloud-desktops/{box_id}").json()["crew_checkpoint"] == before


@pytest.mark.asyncio
async def test_a_refused_capture_reaches_the_owner_with_the_hosts_reason(database):
    http, box_id, operation_id = await running_box(database)
    await verified_capture(database, box_id, captured_at=datetime.now(UTC) - timedelta(days=5))
    await pre_stop_event(database, box_id, operation_id, "verified", created_at=datetime.now(UTC) - timedelta(days=5, minutes=1))
    for minute in range(3):
        await pre_stop_event(
            database,
            box_id,
            operation_id,
            "failed",
            detail="CheckpointRefused: Crew home exceeds the checkpoint size bound",
            created_at=datetime.now(UTC) - timedelta(minutes=10 - minute),
        )
    health = http.get(f"/cloud-desktops/{box_id}").json()["crew_checkpoint"]
    assert health["state"] == "failing"
    assert health["consecutive_failures"] == 3
    assert health["refusal_reason"] == "CheckpointRefused: Crew home exceeds the checkpoint size bound"
    assert health["last_attempt_outcome"] == "failed"
    # Fail-open is unchanged: the owner can still stop the box while its captures are refused.
    assert http.post(f"/cloud-desktops/{box_id}/stop", headers={"Idempotency-Key": "stop-while-failing"}).status_code == 202


@pytest.mark.asyncio
async def test_a_running_box_with_only_old_captures_is_called_out_as_stale(database):
    """The 15-minute timer's refusals never reach the gateway; staleness is the only signal for them."""
    http, box_id, operation_id = await running_box(database)
    await verified_capture(database, box_id, captured_at=datetime.now(UTC) - timedelta(days=4))
    health = http.get(f"/cloud-desktops/{box_id}").json()["crew_checkpoint"]
    assert health["state"] == "stale" and health["consecutive_failures"] == 0
    assert health["last_attempt_outcome"] is None and health["refusal_reason"] is None


@pytest.mark.asyncio
async def test_a_running_box_that_never_captured_says_so(database):
    http, box_id, _ = await running_box(database)
    assert http.get(f"/cloud-desktops/{box_id}").json()["crew_checkpoint"] == {
        "state": "never",
        "last_verified_at": None,
        "verified_at": None,
        "archive_size": None,
        "last_attempt_at": None,
        "last_attempt_outcome": None,
        "consecutive_failures": 0,
        "refusal_reason": None,
    }


@pytest.mark.asyncio
async def test_a_pod_capture_never_stands_in_for_the_boxs_own_home(database):
    http, box_id, _ = await running_box(database)
    await verified_capture(database, box_id, captured_at=datetime.now(UTC), target_kind="eks-pod")
    assert http.get(f"/cloud-desktops/{box_id}").json()["crew_checkpoint"]["state"] == "never"


@pytest.mark.asyncio
async def test_a_stopped_box_without_captures_is_not_accused_of_failing(database):
    http, box_id, _ = await running_box(database)
    async with database() as db:
        box = await db.get(DevBox, box_id)
        box.observed_state = box.status = "stopped"
        await db.commit()
    assert http.get(f"/cloud-desktops/{box_id}").json()["crew_checkpoint"]["state"] == "unknown"


@pytest.mark.asyncio
async def test_a_box_without_a_crew_home_reports_no_backup_health(database):
    http, box_id, _ = await running_box(database)
    async with database() as db:
        (await db.get(DevBox, box_id)).profile = "developer"
        await db.commit()
    assert http.get(f"/cloud-desktops/{box_id}").json()["crew_checkpoint"] is None
