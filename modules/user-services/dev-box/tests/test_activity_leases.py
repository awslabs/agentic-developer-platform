"""Exercise budget authorization, durable propagation and same-run lifecycle fencing."""

import importlib.util
import json
import os
from pathlib import Path
import shlex
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from src.agentauth.chat_crew_run import CrewRunConflictError
from src.cloud_desktop.capacity import check_capacity
from src.cloud_desktop.lease_capacity import lease_exposure, utc
from src.shared.models.base import Base
from src.shared.models.dev_box import (
    DevBox, DevBoxAccessSession, DevBoxDevice, DevBoxEvent, DevBoxInstance, DevBoxOperation,
    DevBoxPolicy, DevBoxResource, DevBoxTemplate, DevBoxUsage,
)
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import Organization, User

from controller import activity_lease

RUN = "bc5ea0f5-c2e0-46d2-9142-7bde0aa30f5e"
PROVIDER = "i-0123456789abcdef0"
SPEC = importlib.util.spec_from_file_location("renew_crew_lease", Path(__file__).resolve().parents[1] / "image/renew_crew_lease.py")
HELPER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HELPER)


@pytest_asyncio.fixture
async def lease_database(tmp_path, monkeypatch):
    for key, value in {"LIVE_BOXES": "100", "RUNNING_BOXES": "100", "STORAGE_GB": "10000",
                       "RUNNING_HOURS": "400", "BUDGET_USD": "250"}.items():
        monkeypatch.setenv("BG_DEV_BOX_MAX_DEPLOYMENT_" + key, value)
    path = tmp_path / "ledger.db"
    engine = create_async_engine("sqlite+aiosqlite:///" + str(path))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    tables = [Organization.__table__, User.__table__, TenantMembership.__table__, DevBoxTemplate.__table__,
              DevBoxPolicy.__table__, DevBox.__table__, DevBoxInstance.__table__, DevBoxDevice.__table__,
              DevBoxAccessSession.__table__, DevBoxEvent.__table__, DevBoxResource.__table__, DevBoxUsage.__table__, DevBoxOperation.__table__]
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
    now = datetime.now(UTC).replace(microsecond=0)
    created = now - timedelta(minutes=20)
    scope = dict(box_id="box", user_id="owner", org_id="org", deployment_id="test", machine_generation=1)
    async with factory() as db:
        db.add(Organization(id="org", name="Org", settings={"crew": {"allowed_targets": ["ec2-instance"]}}))
        db.add(User(id="owner", org_id="org", team_id="t", email="owner@example.test", user_kind="human", is_shadow=False))
        db.add(TenantMembership(user_id="owner", tenant_id="org"))
        db.add(DevBoxTemplate(id="template", name="assistant", revision="r1", profile="crew", instance_size="small", disk_gb=50, approved=True))
        db.add(DevBoxPolicy(id="policy", org_id="org", deployment_id="test", enabled=True, allowed_sizes=["small"],
                            max_live_boxes=100, max_running_boxes=100, max_storage_gb=10000, max_disk_gb=50,
                            max_running_hours=400, max_lease_minutes=30, idle_stop_minutes=4320, lease_mode="inactivity",
                            budget_usd=Decimal(250), instance_hour_rate_usd=Decimal("0.1"),
                            disk_gb_hour_rate_usd=Decimal("0.0001"), snapshot_gb_hour_rate_usd=Decimal("0.0001")))
        db.add(DevBox(id="box", user_id="owner", org_id="org", deployment_id="test", template_id="template",
                     template_revision="r1", profile="crew", status="running", desired_state="running", observed_state="running",
                     machine_generation=1, auth_readiness="ready", lease_expires_at=now + timedelta(minutes=10),
                     last_activity_at=created, created_at=created))
        db.add(DevBoxInstance(id="instance", **scope, template_revision="r1", provider_instance_id=PROVIDER, observed_state="running", readiness_class="crew_ready"))
        db.add(DevBoxDevice(id="device", **scope, instance_id="instance", public_key_digest="a" * 64, enrollment_consumed_at=created))
        db.add(DevBoxAccessSession(id="access", **scope, device_id="device", provider_session_ref=RUN, expires_at=now + timedelta(minutes=10)))
        db.add(DevBoxOperation(id="setup", **scope, action="setup", status="succeeded", idempotency_key="setup",
                               request_digest="d", actor_user_id="owner", provider_token="provider-token", created_at=created))
        for rid, kind, rate, units in (("compute", "instance", "0.1", Decimal(1) / 3),
                                       ("disk", "workspace_disk", "0.0001", Decimal(50) / 3)):
            db.add(DevBoxResource(id=rid, **scope, resource_kind=kind, provider_resource_id=PROVIDER if rid == "compute" else "vol-0123456789abcdef0",
                                 deletion_state="present", retention_state="retained", encrypted=True, size_gb=50 if rid == "disk" else None,
                                 last_observed_at=now, last_observed_state="running" if rid == "compute" else "present", last_rate_usd=Decimal(rate)))
            db.add(DevBoxUsage(id="usage-" + rid, **scope, resource_id=rid, interval_start=created, interval_end=now,
                              units=units, cost_usd=units * Decimal(rate), unit_name="hour" if rid == "compute" else "gb_hour",
                              rate_usd=Decimal(rate), source_revision="verified", reconciled=False))
        await db.commit()
    root = tmp_path / "host"
    root.mkdir(mode=0o750)
    authority = {"run_id": RUN, "tenant_id": "org", "user_id": "owner", "box_id": "box", "instance_ref": PROVIDER,
                 "lease_generation": 1, "lease_expires_at": int((now + timedelta(minutes=10)).timestamp()), "unchanged": "provenance"}
    (root / "crew-host.json").write_text(json.dumps(authority))
    (root / "crew-host.json").chmod(0o640)

    class EC2:
        def describe_instances(self, **request):
            assert request == {"InstanceIds": [PROVIDER]}
            tags = {"adp:component": "dev-box", "adp:deployment-id": "test", "adp:owner-id": "owner", "adp:box-id": "box", "adp:generation": "1"}
            return {"Reservations": [{"Instances": [{"InstanceId": PROVIDER, "State": {"Name": "running"},
                                                     "Tags": [{"Key": key, "Value": value} for key, value in tags.items()]}]}]}

    class SSM:
        clock = now
        commands = 0
        result = None

        def send_command(self, **request):
            with sqlite3.connect(path) as connection:
                committed = json.loads(connection.execute("select lease_renewal from dev_boxes where id='box'").fetchone()[0])
            assert committed["state"] == "pending", "allowance must commit before any host mutation"
            intent = json.loads(shlex.split(request["Parameters"]["commands"][0])[-1])
            assert intent == committed
            self.result = HELPER.renew(intent, root=root, now=int(self.clock.timestamp()), trusted_uid=os.getuid())
            self.commands += 1
            return {"Command": {"CommandId": "command"}}

        def get_command_invocation(self, **request):
            assert request == {"CommandId": "command", "InstanceId": PROVIDER}
            return {"Status": "Success", "StandardOutputContent": json.dumps(self.result)}

    class Store:
        calls = 0
        refused = False
        revoked = False

        def read_run(self, run_id):
            return None if self.revoked else {"kind": "crew", "target_kind": "ec2-instance", "tenant_id": "org",
                    "user_id": "owner", "session_id": "box", "lease_generation": 1, "deployment_id": "test"}

        def revoke_for_lease(self, **request):
            self.revoked = True
            return True

        def renew_for_lease(self, **request):
            assert request["run_id"] == RUN and request["session_id"] == "box" and request["lease_generation"] == 1
            assert request["target_ref"] == PROVIDER and request["deployment_id"] == "test"
            if self.refused:
                raise CrewRunConflictError("revoked")
            self.calls += 1

    fixture = SimpleNamespace(factory=factory, now=now, root=root, authority=authority, ec2=EC2(), ssm=SSM(), store=Store())
    yield fixture
    await engine.dispose()


async def advance(fixture, **kwargs):
    fixture.ssm.clock = fixture.now
    return await activity_lease.renew_activity_lease(fixture.factory, fixture.ec2, fixture.ssm, fixture.store, "box", now=fixture.now, **kwargs)


@pytest.mark.asyncio
async def test_renewal_reserves_before_propagation_then_extends_same_run(lease_database):
    f = lease_database
    assert not await advance(f)  # Durable intent + bounded guest propagation, never a new run.
    async with f.factory() as db:
        box = await db.get(DevBox, "box")
        assert utc(box.lease_expires_at) == f.now + timedelta(minutes=10)
        assert box.lease_renewal["command_id"] == "command"
        before = await lease_exposure(db, "test", now=f.now)
        assert abs(before["org"][0] - Decimal(5) / 6) < Decimal("0.00001")
    assert json.loads((f.root / "crew-host.json").read_text()) == f.authority
    assert await advance(f)
    async with f.factory() as db:
        box, access = await db.get(DevBox, "box"), await db.get(DevBoxAccessSession, "access")
        assert utc(box.lease_expires_at) == f.now + timedelta(minutes=30)
        assert access.provider_session_ref == RUN and access.expires_at == box.lease_expires_at
        assert box.lease_renewal is None
    assert not await advance(f)
    assert f.ssm.commands == 1 and f.store.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["fixed", "expired", "idle", "budget", "hours", "unknown", "coverage_gap"])
async def test_refusal_never_touches_guest_or_registry(lease_database, change):
    f = lease_database
    async with f.factory() as db:
        box, policy, resource = await db.get(DevBox, "box"), await db.get(DevBoxPolicy, "policy"), await db.get(DevBoxResource, "compute")
        if change == "fixed":
            policy.lease_mode = "fixed"
        if change == "expired":
            box.lease_expires_at = f.now - timedelta(seconds=1)
        if change == "idle":
            box.created_at = box.last_activity_at = f.now - timedelta(hours=72)
        if change == "budget":
            policy.budget_usd = Decimal("0.01")
        if change == "hours":
            policy.max_running_hours = 0
        if change == "unknown":
            resource.last_observed_state = "unknown"
        if change == "coverage_gap":
            resource.coverage_gap_at = f.now - timedelta(hours=1)
        await db.commit()
    assert not await advance(f)
    assert f.ssm.commands == 0 and f.store.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["stop", "fixed", "revoked", "generation", "expired", "shorter_idle"])
async def test_stop_policy_and_run_fences_win_after_guest_propagation(lease_database, change):
    f = lease_database
    assert not await advance(f)
    async with f.factory() as db:
        box, policy = await db.get(DevBox, "box"), await db.get(DevBoxPolicy, "policy")
        if change == "stop":
            box.desired_state = "stopped"
        if change == "fixed":
            policy.lease_mode = "fixed"
        if change == "revoked":
            f.store.refused = True
        if change == "generation":
            box.machine_generation = 2
        if change == "expired":
            box.lease_expires_at = f.now - timedelta(seconds=1)
        if change == "shorter_idle":
            policy.idle_stop_minutes = 1
        await db.commit()
    assert not await advance(f)
    async with f.factory() as db:
        box = await db.get(DevBox, "box")
        assert box.lease_renewal["state"] == "pending", "uncertain external horizon must remain reserved"
    assert f.store.calls == 0


def test_inactivity_deadline_is_72_hours_after_latest_work():
    now = datetime.now(UTC)
    box = SimpleNamespace(created_at=now - timedelta(days=5), last_activity_at=now - timedelta(days=1), assistant_activity_at=now)
    assert activity_lease.inactivity_deadline(box, SimpleNamespace(idle_stop_minutes=4320)) == now + timedelta(hours=72)


@pytest.mark.asyncio
async def test_new_admission_counts_failed_propagations_reserved_horizon(lease_database, monkeypatch):
    f = lease_database
    assert not await advance(f)
    monkeypatch.setenv("BG_DEV_BOX_MAX_DEPLOYMENT_BUDGET_USD", "0.29")
    async with f.factory() as db:
        policy = await db.get(DevBoxPolicy, "policy")
        from fastapi import HTTPException
        with pytest.raises(HTTPException, match="budget allowance"):
            await check_capacity(db, policy, "test", new_box=True, requested_disk_gb=50, now=f.now)


async def meter_to(fixture, now):
    """Provider observations and settled usage through the injected controller clock."""
    fixture.now = now
    async with fixture.factory() as db:
        for rid in ("compute", "disk"):
            resource = await db.get(DevBoxResource, rid)
            usage = await db.get(DevBoxUsage, "usage-" + rid)
            usage.interval_end = resource.last_observed_at = now
            usage.units = Decimal(str((now - utc(usage.interval_start)).total_seconds())) / 3600 * (50 if rid == "disk" else 1)
            usage.cost_usd = usage.units * usage.rate_usd
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("activity_at_71h", [False, True])
async def test_controller_repeated_windows_stop_at_72h_inactivity_not_first_window(lease_database, monkeypatch, activity_at_71h):
    from controller.worker import schedule_stops

    f = lease_database
    monkeypatch.setattr("src.orchestration.intake_wiring._get_context_table", lambda: None)
    original = (f.root / "crew-host.json").read_bytes()
    beginning = f.now
    async with f.factory() as db:
        box = await db.get(DevBox, "box")
        box.last_activity_at = beginning
        await db.commit()
    expected_stop = beginning + timedelta(hours=143 if activity_at_71h else 72)
    while f.now < expected_stop:
        if activity_at_71h and f.now == beginning + timedelta(hours=71):
            async with f.factory() as db:
                box = await db.get(DevBox, "box")
                box.assistant_activity_at = f.now
                await db.commit()
        assert await schedule_stops(f.factory, "test", now=f.now, run_store=f.store) == 0
        await advance(f)
        await advance(f)
        async with f.factory() as db:
            box = await db.get(DevBox, "box")
            assert box.desired_state == "running" and utc(box.lease_expires_at) > f.now
            assert utc(box.last_activity_at) == beginning, "budget renewal is not user activity"
        await meter_to(f, f.now + timedelta(minutes=15))
    assert not await advance(f)
    assert await schedule_stops(f.factory, "test", now=f.now, run_store=f.store) == 1
    async with f.factory() as db:
        box = await db.get(DevBox, "box")
        assert box.desired_state == "stopped" and box.auth_readiness == "fenced"
        assert (await db.get(DevBoxAccessSession, "access")).terminated_at is not None
        stops = list((await db.scalars(select(DevBoxOperation).where(DevBoxOperation.action == "stop"))).all())
        assert len(stops) == 1
    assert (f.root / "crew-host.json").read_bytes() == original
    assert f.store.revoked and f.ssm.commands > 250


@pytest.mark.asyncio
async def test_fixed_lease_still_stops_with_recent_activity(lease_database, monkeypatch):
    from controller.worker import schedule_stops

    f = lease_database
    monkeypatch.setattr("src.orchestration.intake_wiring._get_context_table", lambda: None)
    async with f.factory() as db:
        (await db.get(DevBoxPolicy, "policy")).lease_mode = "fixed"
        (await db.get(DevBox, "box")).assistant_activity_at = f.now + timedelta(minutes=9)
        await db.commit()
    assert not await advance(f)
    assert await schedule_stops(f.factory, "test", now=f.now + timedelta(minutes=10), run_store=f.store) == 1
    assert f.ssm.commands == 0


@pytest.mark.asyncio
async def test_registry_success_then_db_crash_retries_same_durable_intent(lease_database, monkeypatch):
    f = lease_database
    assert not await advance(f)
    original_commit = AsyncSession.commit
    async def crash_after_registry(db):
        if f.store.calls and any(isinstance(row, DevBox) and row.lease_renewal is None for row in db.dirty):
            raise RuntimeError("simulated controller crash")
        await original_commit(db)
    with monkeypatch.context() as crash:
        crash.setattr(AsyncSession, "commit", crash_after_registry)
        with pytest.raises(RuntimeError, match="simulated controller crash"):
            await advance(f)
    async with f.factory() as db:
        box = await db.get(DevBox, "box")
        assert box.lease_renewal["command_id"] == "command"
        assert utc(box.lease_expires_at) == f.now + timedelta(minutes=10)
    assert await advance(f)
    assert f.ssm.commands == 1 and f.store.calls == 2


@pytest.mark.asyncio
async def test_pending_admission_without_resources_reserves_once_and_allows_delayed_provisioning(lease_database):
    f = lease_database
    async with f.factory() as db:
        await db.execute(delete(DevBoxUsage))
        await db.execute(delete(DevBoxResource))
        box = await db.get(DevBox, "box")
        box.status = "provisioning"
        exposure = await lease_exposure(db, "test", now=f.now)
        assert exposure["org"] == [Decimal("0.5"), Decimal("0.05")]
        await check_capacity(db, await db.get(DevBoxPolicy, "policy"), "test", new_box=False, admitted=True, box_id=box.id, now=f.now)


@pytest.mark.asyncio
async def test_retained_disk_keeps_startup_prefix_after_box_generation_changes(lease_database):
    f = lease_database
    async with f.factory() as db:
        usage = await db.get(DevBoxUsage, "usage-disk")
        usage.interval_start = utc(usage.interval_start) + timedelta(minutes=10)
        usage.units /= 2
        usage.cost_usd /= 2
        before = await lease_exposure(db, "test", now=f.now)
        box = await db.get(DevBox, "box")
        box.machine_generation = 2
        box.status = box.observed_state = box.desired_state = "stopped"
        (await db.get(DevBoxResource, "compute")).last_observed_state = "stopped"
        after = await lease_exposure(db, "test", now=f.now)
        # Only the 10-minute future compute horizon disappeared, never the first 10 minutes of storage.
        assert abs(before["org"][1] - after["org"][1] - Decimal("0.1") / 6) < Decimal("0.000001")


@pytest.mark.asyncio
async def test_accounting_failure_withholds_renewal_but_executes_queued_stop(lease_database, monkeypatch):
    from unittest.mock import AsyncMock
    from controller import worker

    f = lease_database
    async with f.factory() as db:
        box = await db.get(DevBox, "box")
        box.desired_state = "stopped"
        db.add(DevBoxOperation(id="stop", box_id="box", user_id="owner", org_id="org", deployment_id="test", machine_generation=1,
                              action="stop", status="pending", idempotency_key="stop", request_digest="d", actor_user_id="owner", provider_token="stop"))
        await db.commit()
    usage = AsyncMock(side_effect=[RuntimeError("provider unavailable"), RuntimeError("provider unavailable")])
    renewal, reconcile = AsyncMock(), AsyncMock()
    monkeypatch.setattr(worker, "reconcile_usage", usage)
    monkeypatch.setattr(worker, "renew_activity_leases", renewal)
    monkeypatch.setattr(worker, "reconcile_state", reconcile)
    with pytest.raises(RuntimeError, match="provider unavailable"):
        await worker.scan_once(f.factory, f.ec2, f.ssm, "test", SimpleNamespace(), "worker")
    reconcile.assert_awaited_once()
    assert reconcile.call_args.args[2] == "stop"
    renewal.assert_not_awaited()


def test_host_binding_never_extends_an_expiring_or_expired_fixed_lease():
    from controller.identity import host_binding_expiry

    now = datetime.now(UTC)
    assert host_binding_expiry(SimpleNamespace(lease_expires_at=now + timedelta(seconds=10)), now) == now + timedelta(seconds=10)
    with pytest.raises(ValueError, match="expired"):
        host_binding_expiry(SimpleNamespace(lease_expires_at=now - timedelta(seconds=1)), now)


@pytest.mark.asyncio
async def test_pending_observed_fallback_reserves_at_actual_higher_rate(lease_database):
    f = lease_database
    async with f.factory() as db:
        box = await db.get(DevBox, "box")
        box.status = "provisioning"
        before = await lease_exposure(db, "test", now=f.now)
        (await db.get(DevBoxResource, "compute")).last_rate_usd = Decimal("0.7")
        after = await lease_exposure(db, "test", now=f.now)
        assert after["org"][0] == before["org"][0]
        assert abs(after["org"][1] - before["org"][1] - Decimal("0.6") / 6) < Decimal("0.000001")


@pytest.mark.asyncio
async def test_dlm_retirement_keeps_unknown_cost_but_allows_admission_and_renewal(lease_database):
    from botocore.exceptions import ClientError
    from fastapi import HTTPException
    from src.cloud_desktop.status import infrastructure_status
    from controller import usage

    f = lease_database
    async with f.factory() as db:
        baseline = await lease_exposure(db, "test", now=f.now)
        db.add(DevBoxResource(
            id="snapshot", box_id="box", user_id="owner", org_id="org", deployment_id="test", machine_generation=1,
            resource_kind="snapshot", provider_resource_id="snap-owned", size_gb=50,
            snapshot_created_at=f.now - timedelta(hours=4), retention_state="retained", deletion_state="present",
        ))
        await db.commit()

    class SnapshotEC2:
        missing = False

        def describe_snapshots(self, **request):
            assert request == {"SnapshotIds": ["snap-owned"]}
            if self.missing:
                raise ClientError({"Error": {"Code": "InvalidSnapshot.NotFound"}}, "DescribeSnapshots")
            return {"Snapshots": [{"SnapshotId": "snap-owned", "VolumeSize": 50, "Tags": [
                {"Key": key, "Value": value} for key, value in {
                    "adp:component": "dev-box", "adp:deployment-id": "test", "adp:owner-id": "owner",
                    "adp:box-id": "box", "adp:generation": "1",
                }.items()
            ]}]}

    ec2 = SnapshotEC2()
    # First coverage leaves a reserved creation prefix; the next observation is actual usage.
    for ago in (3, 2):
        assert await usage.observe_resource(f.factory, ec2, "snapshot", None, now=f.now - timedelta(hours=ago))
    ec2.missing = True
    assert await usage.observe_resource(f.factory, ec2, "snapshot", None, now=f.now - timedelta(hours=1))
    async with f.factory() as db:
        row = await db.get(DevBoxResource, "snapshot")
        assert row.deletion_state == "present"
        with pytest.raises(HTTPException, match="infrastructure accounting"):
            await lease_exposure(db, "test", now=f.now)
    assert await usage.observe_resource(f.factory, ec2, "snapshot", None, now=f.now - timedelta(minutes=30))
    async with f.factory() as db:
        snapshot = await db.get(DevBoxResource, "snapshot")
        gap = snapshot.coverage_gap_at
        assert snapshot.deletion_state == "verified_deleted" and snapshot.last_observed_state == "missing"
        ledger = (await db.execute(select(DevBoxUsage.id, DevBoxUsage.cost_usd, DevBoxUsage.interval_start,
                                         DevBoxUsage.interval_end).where(DevBoxUsage.resource_id == "snapshot"))).all()
        assert len(ledger) == 1 and ledger[0].cost_usd == Decimal("0.005")
        after = await lease_exposure(db, "test", now=f.now)
        # 1h creation prefix + 1h known usage + 1.5h bounded deletion gap; no charge after deletion.
        assert after["org"][1] - baseline["org"][1] == Decimal("0.0175")
        assert after["org"][0] == baseline["org"][0]
        db.add(Organization(id="new-org", name="New owner organization"))
        db.add(User(id="new-owner", org_id="new-org", team_id="t", email="new-owner@example.test", user_kind="human", is_shadow=False))
        new_policy = DevBoxPolicy(
            id="new-policy", org_id="new-org", deployment_id="test", enabled=True, allowed_sizes=["small"],
            max_live_boxes=100, max_running_boxes=100, max_storage_gb=10000, max_disk_gb=50,
            max_running_hours=400, max_lease_minutes=30, idle_stop_minutes=4320, lease_mode="inactivity",
            budget_usd=Decimal(250), instance_hour_rate_usd=Decimal("0.1"),
            disk_gb_hour_rate_usd=Decimal("0.0001"), snapshot_gb_hour_rate_usd=Decimal("0.0001"),
        )
        db.add(new_policy)
        await db.flush()
        assert await db.scalar(select(DevBox.id).where(DevBox.user_id == "new-owner")) is None
        await check_capacity(db, new_policy, "test", new_box=True, requested_disk_gb=50, now=f.now)
        status = await infrastructure_status(db, await db.get(DevBox, "box"))
        assert status["coverage"] == "partial_unknown" and status["total_cost_usd"] is None
    assert not await advance(f)
    assert await advance(f)
    async with f.factory() as db:
        snapshot = await db.get(DevBoxResource, "snapshot")
        assert snapshot.coverage_gap_at == gap
        assert snapshot.deletion_state == "verified_deleted"
        assert ledger == (await db.execute(select(DevBoxUsage.id, DevBoxUsage.cost_usd, DevBoxUsage.interval_start,
                                                 DevBoxUsage.interval_end).where(DevBoxUsage.resource_id == "snapshot"))).all()


async def add_retired_snapshot(db, now):
    scope = dict(box_id="box", user_id="owner", org_id="org", deployment_id="test", machine_generation=1)
    row = DevBoxResource(
        id="retired", **scope, resource_kind="snapshot", provider_resource_id="snap-retired", size_gb=50,
        snapshot_created_at=now - timedelta(hours=4), coverage_gap_at=now - timedelta(hours=2),
        last_observed_at=now - timedelta(hours=1), last_observed_state="missing",
        last_rate_usd=Decimal("0.001"), deletion_state="verified_deleted", retention_state="deleted",
    )
    db.add(row)
    db.add(DevBoxUsage(
        id="retired-usage", **scope, resource_id=row.id, interval_start=now - timedelta(hours=3),
        interval_end=now - timedelta(hours=2), cost_usd=Decimal("0.1"), units=Decimal(50),
        unit_name="gb_hour", rate_usd=Decimal("0.002"), source_revision="known-prior-rate", reconciled=False,
    ))
    await db.flush()
    return row


@pytest.mark.asyncio
async def test_closed_gap_reserves_highest_known_rate_without_double_counting_coverage(lease_database):
    from src.cloud_desktop.lease_capacity import retired_snapshot_allowance

    f = lease_database
    async with f.factory() as db:
        before = await lease_exposure(db, "test", now=f.now)
        row = await add_retired_snapshot(db, f.now)
        db.add(DevBoxUsage(
            id="covered-after-gap", box_id="box", user_id="owner", org_id="org", deployment_id="test", machine_generation=1,
            resource_id=row.id, interval_start=f.now - timedelta(hours=1, minutes=45),
            interval_end=f.now - timedelta(hours=1, minutes=30), cost_usd=Decimal("0.0125"), units=Decimal("12.5"),
            unit_name="gb_hour", rate_usd=Decimal("0.001"), source_revision="later-covered", reconciled=False,
        ))
        await db.flush()
        rate, allowance = await retired_snapshot_allowance(db, row, await db.get(DevBoxPolicy, "policy"), f.now)
        assert rate == Decimal("0.002") and allowance == Decimal("0.075")
        assert await retired_snapshot_allowance(db, row, await db.get(DevBoxPolicy, "policy"), f.now + timedelta(days=30)) == (rate, allowance)
        after = await lease_exposure(db, "test", now=f.now)
        # Known cost .1125 + creation prefix .1 + uncovered gap .075.
        assert after["org"][1] - before["org"][1] == Decimal("0.2875")


@pytest.mark.asyncio
async def test_retired_unknown_allowance_still_consumes_budget(lease_database):
    from fastapi import HTTPException

    f = lease_database
    async with f.factory() as db:
        await add_retired_snapshot(db, f.now)
        policy = await db.get(DevBoxPolicy, "policy")
        # Known usage and creation prefix fit; the remaining bounded .10 gap does not.
        policy.budget_usd = Decimal("0.45")
        with pytest.raises(HTTPException, match="budget allowance exhausted"):
            await check_capacity(db, policy, "test", new_box=False, admitted=True, box_id="box", now=f.now)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [
    "live", "unknown-state", "missing-deletion-time", "future-deletion-time", "reversed-gap",
    "missing-creation", "unknown-size", "unknown-rate", "zero-rate", "ledger-after-deletion",
])
async def test_unbounded_or_malformed_snapshot_gaps_still_refuse(lease_database, fault):
    from fastapi import HTTPException

    f = lease_database
    async with f.factory() as db:
        row = await add_retired_snapshot(db, f.now)
        if fault == "live":
            row.deletion_state = "present"
        elif fault == "unknown-state":
            row.last_observed_state = "unknown"
        elif fault == "missing-deletion-time":
            row.last_observed_at = None
        elif fault == "future-deletion-time":
            row.last_observed_at = f.now + timedelta(seconds=1)
        elif fault == "reversed-gap":
            row.coverage_gap_at = f.now
        elif fault == "missing-creation":
            row.snapshot_created_at = None
        elif fault == "unknown-size":
            row.size_gb = None
        elif fault == "unknown-rate":
            row.last_rate_usd = None
        elif fault == "zero-rate":
            row.last_rate_usd = Decimal(0)
        elif fault == "ledger-after-deletion":
            (await db.get(DevBoxUsage, "retired-usage")).interval_end = f.now
        with pytest.raises(HTTPException, match="infrastructure accounting"):
            await lease_exposure(db, "test", now=f.now)
