"""Exercise the canonical gateway operation store with a fake EC2 inventory."""

import importlib.util
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from src.shared.models.base import Base
from src.shared.models.crew_executor import CrewExecutor
from src.shared.models.dev_box import (
    DevBox,
    DevBoxEvent,
    DevBoxInstance,
    DevBoxOperation,
    DevBoxPolicy,
    DevBoxResource,
    DevBoxUsage,
    DevBoxTemplate,
)
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import Organization, User
from src.shared.models.vault import UserIdentity

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
CONTROLLER_PATH = Path(__file__).resolve().parents[1] / "controller" / "launch.py"
SPEC = importlib.util.spec_from_file_location("dev_box_controller_launch", CONTROLLER_PATH)
MODULE = importlib.util.module_from_spec(SPEC)

sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class FakeEC2:
    def __init__(self):
        self.instance = None
        self.visible = False
        self.calls = []
        self.lose_response = True
        self.state = "running"
        self.state_reason = None
        self.terminated = []

    def run_instances(self, **kwargs):
        self.calls.append(kwargs)
        tags = kwargs["TagSpecifications"][0]["Tags"]
        self.instance = {
            "InstanceId": "i-owned-example", "ClientToken": kwargs["ClientToken"],
            "Tags": tags, "State": {"Name": self.state}, "PrivateIpAddress": "10.4.0.3",
        }
        if self.state_reason:
            self.instance["StateReason"] = dict(self.state_reason)
        if self.lose_response:
            raise ConnectionError("the provider response was lost")
        return {"Instances": [self.instance]}

    def describe_instances(self, **kwargs):
        if "InstanceIds" in kwargs:
            found = self.instance if self.instance and self.instance["InstanceId"] in kwargs["InstanceIds"] else None
            return {"Reservations": [{"Instances": [found]}]} if found else {"Reservations": []}
        assert any(item["Name"] == "client-token" for item in kwargs["Filters"])
        return {"Reservations": [{"Instances": [self.instance]}]} if self.visible and self.instance else {"Reservations": []}

    def terminate_instances(self, **kwargs):
        self.terminated.extend(kwargs["InstanceIds"])
        self.instance["State"] = {"Name": "terminated"}


@pytest_asyncio.fixture
async def controller_database(monkeypatch):
    monkeypatch.setenv("BG_DEV_BOX_MAX_DEPLOYMENT_LIVE_BOXES", "1")
    monkeypatch.setenv("BG_DEV_BOX_MAX_DEPLOYMENT_RUNNING_BOXES", "1")
    monkeypatch.setenv("BG_DEV_BOX_MAX_DEPLOYMENT_STORAGE_GB", "100")
    monkeypatch.setenv("BG_DEV_BOX_MAX_DEPLOYMENT_RUNNING_HOURS", "100")
    monkeypatch.setenv("BG_DEV_BOX_MAX_DEPLOYMENT_BUDGET_USD", "100")
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})

    @event.listens_for(engine.sync_engine, "connect")
    def foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    tables = [Organization.__table__, User.__table__, UserIdentity.__table__, TenantMembership.__table__, DevBoxPolicy.__table__, DevBoxTemplate.__table__,
              DevBox.__table__, DevBoxInstance.__table__, DevBoxResource.__table__, DevBoxUsage.__table__, DevBoxOperation.__table__,
              DevBoxEvent.__table__, CrewExecutor.__table__]  # the stop leg parks the owner's executor (#8223)
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all([
            Organization(id="example-org", name="Example Org"),
            User(id="example-owner", org_id="example-org", team_id="example-team", email="owner@example.test", cognito_sub="example-sub"),
        ])
        await session.flush()
        session.add(TenantMembership(user_id="example-owner", tenant_id="example-org", revoked_at=None))
        session.add(DevBoxPolicy(id="policy", org_id="example-org", deployment_id="example-deployment", enabled=True,
                                 max_live_boxes=1, max_running_boxes=1, allowed_sizes=["t3.small"], max_disk_gb=50,
                                 max_lease_minutes=60, max_storage_gb=100, max_running_hours=100,
                                 instance_hour_rate_usd=0.10, disk_gb_hour_rate_usd=0.0001,
                                 snapshot_gb_hour_rate_usd=0.0001, budget_usd=50))
        await session.flush()
        session.add(DevBoxTemplate(id="template", name="assistant", revision="r1", profile="crew", instance_size="t3.small",
                                   disk_gb=40, image_ref="ami-example", approved=True))
        await session.flush()
        session.add(DevBox(id="box", user_id="example-owner", org_id="example-org", deployment_id="example-deployment",
                           template_id="template", template_revision="r1", profile="crew", machine_generation=1,
                           status="requested", desired_state="running", observed_state="unknown"))
        await session.flush()
        session.add(DevBoxOperation(id="operation", box_id="box", user_id="example-owner", org_id="example-org",
                                    deployment_id="example-deployment", machine_generation=1, action="setup", status="pending",
                                    idempotency_key="setup-key", request_digest="digest", actor_user_id="example-owner",
                                    provider_token="a" * 64, progress="admitted", retries=0))
        await session.commit()
    yield factory
    await engine.dispose()


@pytest.mark.asyncio
async def test_lost_launch_response_recovers_after_restart_without_a_second_instance(controller_database):
    ec2 = FakeEC2()
    launch = MODULE.LaunchTemplate("lt-example", "4", "us-east-1", account_id="000000000000")
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "first-worker", launch)
    async with controller_database() as session:
        operation = await session.get(DevBoxOperation, "operation")
        instance = await session.scalar(select(DevBoxInstance))
        assert operation.status == "unknown"
        assert operation.provider_request_ref == "launch:" + "a" * 64
        assert instance.provider_instance_id is None
        assert instance.provider_account_ref == "000000000000"
        assert instance.image_ref == "ami-example"
    # #8037: while inventory shows nothing the launch is re-sent, but only ever with the original ClientToken,
    # so a send that did reach EC2 is de-duplicated by the provider instead of producing a second instance.
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "restarted-worker", launch)
    assert len(ec2.calls) == 2
    assert {call["ClientToken"] for call in ec2.calls} == {"a" * 64}
    ec2.visible = True
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "restarted-worker", launch)
    assert len(ec2.calls) == 2
    async with controller_database() as session:
        operation = await session.get(DevBoxOperation, "operation")
        instance = await session.scalar(select(DevBoxInstance))
        box = await session.get(DevBox, "box")
        assert operation.status == "succeeded"
        assert operation.provider_request_ref == "i-owned-example"
        assert instance.provider_instance_id == "i-owned-example"
        assert instance.provider_account_ref == "000000000000"
        assert instance.private_address == "10.4.0.3"
        assert instance.readiness_class == "machine_running"
        assert box.observed_state == "running"
        assert box.auth_readiness == "unknown"


class RefusingEC2(FakeEC2):
    """RunInstances is rejected synchronously; nothing reaches the provider."""

    def __init__(self, code="UnauthorizedOperation"):
        super().__init__()
        self.code = code

    def run_instances(self, **kwargs):
        from botocore.exceptions import ClientError

        self.calls.append(kwargs)
        raise ClientError({"Error": {"Code": self.code, "Message": "refused"}}, "RunInstances")


class UnreachableEC2(FakeEC2):
    """RunInstances times out before the request reaches the provider until `reachable` is set."""

    def __init__(self):
        super().__init__()
        self.reachable = False

    def run_instances(self, **kwargs):
        if not self.reachable:
            self.calls.append(kwargs)
            raise ConnectionError("connect timeout before the provider saw the request")
        self.lose_response = False
        return super().run_instances(**kwargs)


async def read_operation(controller_database):
    async with controller_database() as session:
        operation = await session.get(DevBoxOperation, "operation")
        box = await session.get(DevBox, "box")
        events = list(await session.scalars(select(DevBoxEvent.event_type).order_by(DevBoxEvent.created_at)))
        return operation, box, events


@pytest.mark.parametrize("code, refused", [
    ("UnauthorizedOperation", True), ("InvalidParameterValue", True), ("InvalidParameterCombination", True),
    ("UnsupportedOperation", True), ("InvalidAMIID.NotFound", True), ("InvalidAMIID.Malformed", True),
    ("InstanceLimitExceeded", True), ("VcpuLimitExceeded", True), ("InsufficientInstanceCapacity", True),
    ("MissingParameter", True),
    ("RequestLimitExceeded", False), ("Throttling", False), ("InternalError", False), ("ServiceUnavailable", False),
    ("IdempotentParameterMismatch", False), ("", False),
])
def test_provider_refusal_table_classifies_only_definite_rejections(code, refused):
    from botocore.exceptions import ClientError

    error = ClientError({"Error": {"Code": code, "Message": "x"}}, "RunInstances")
    assert MODULE.provider_refusal(error) == (code if refused else None)
    assert MODULE.provider_refusal(ConnectionError("not a client error")) is None


@pytest.mark.asyncio
async def test_refused_launch_fails_operation_once_and_leaves_box_releasable(controller_database, caplog):
    import logging

    ec2 = RefusingEC2("UnauthorizedOperation")
    launch = MODULE.LaunchTemplate("lt-example", "4", "us-east-1", account_id="000000000000")
    with caplog.at_level(logging.INFO, logger=MODULE.__name__):
        assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "worker-one", launch)
    assert len(ec2.calls) == 1
    operation, box, events = await read_operation(controller_database)
    assert operation.status == "failed"
    assert operation.error_class == "provider_refused:UnauthorizedOperation"
    assert operation.progress == "launch_intent"
    assert operation.lease_owner is None
    assert box.status == "requested" and box.desired_state == "running" and box.observed_state == "unknown"
    assert events == ["launch_refused"]
    line = next(record for record in caplog.records if "operation_id=operation" in record.getMessage())
    assert line.levelno == logging.WARNING
    assert "status=failed" in line.getMessage() and "provider_code=UnauthorizedOperation" in line.getMessage()
    # A failed operation is no longer claimable, so the controller never calls RunInstances for it again.
    assert not await MODULE.reconcile_setup(controller_database, ec2, "operation", "worker-two", launch)
    assert len(ec2.calls) == 1


@pytest.mark.asyncio
async def test_refusal_error_class_is_bounded_to_the_column_width(controller_database):
    ec2 = RefusingEC2("InvalidParameter" + "X" * 80)
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "worker-one", MODULE.LaunchTemplate("lt-example", "4", "us-east-1"))
    operation, _, _ = await read_operation(controller_database)
    assert operation.status == "failed"
    assert len(operation.error_class) == 64 and operation.error_class.startswith("provider_refused:InvalidParameter")


@pytest.mark.asyncio
async def test_unconfirmed_launch_is_retried_with_the_same_client_token(controller_database):
    ec2 = UnreachableEC2()
    launch = MODULE.LaunchTemplate("lt-example", "4", "us-east-1", account_id="000000000000")
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "worker-one", launch)
    operation, _, _ = await read_operation(controller_database)
    assert operation.status == "unknown" and operation.error_class == "provider_unknown" and operation.progress == "launch_intent"
    assert len(ec2.calls) == 1
    ec2.reachable = True
    ec2.visible = True
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "worker-two", launch)
    assert len(ec2.calls) == 2
    assert ec2.calls[1]["ClientToken"] == ec2.calls[0]["ClientToken"] == "a" * 64
    assert ec2.calls[1]["LaunchTemplate"] == ec2.calls[0]["LaunchTemplate"]
    operation, box, events = await read_operation(controller_database)
    assert operation.status == "succeeded" and operation.provider_request_ref == "i-owned-example"
    assert box.observed_state == "running"
    assert events == []
    assert not await MODULE.reconcile_setup(controller_database, ec2, "operation", "worker-two", launch)
    assert len(ec2.calls) == 2


@pytest.mark.asyncio
async def test_launch_retry_bound_fails_operation_without_another_send(controller_database, monkeypatch):
    monkeypatch.setattr(MODULE, "DEV_BOX_LAUNCH_RETRY_BOUND", 2)
    ec2 = UnreachableEC2()
    launch = MODULE.LaunchTemplate("lt-example", "4", "us-east-1")
    for worker in ("tick-one", "tick-two"):
        assert await MODULE.reconcile_setup(controller_database, ec2, "operation", worker, launch)
        operation, _, _ = await read_operation(controller_database)
        assert operation.status == "unknown"
    assert len(ec2.calls) == 2
    assert {call["ClientToken"] for call in ec2.calls} == {"a" * 64}
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "tick-three", launch)
    assert len(ec2.calls) == 2
    operation, box, events = await read_operation(controller_database)
    assert operation.status == "failed" and operation.error_class == "launch_unconfirmed" and operation.retries == 3
    assert box.observed_state == "unknown" and box.desired_state == "running"
    assert events == ["launch_unconfirmed"]
    assert not await MODULE.reconcile_setup(controller_database, ec2, "operation", "tick-four", launch)


@pytest.mark.asyncio
async def test_launch_is_not_resent_outside_the_client_token_window(controller_database):
    from datetime import UTC, datetime, timedelta

    ec2 = UnreachableEC2()
    launch = MODULE.LaunchTemplate("lt-example", "4", "us-east-1")
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "tick-one", launch)
    assert len(ec2.calls) == 1
    async with controller_database() as session:
        operation = await session.get(DevBoxOperation, "operation")
        operation.created_at = datetime.now(UTC) - timedelta(hours=23, minutes=1)
        await session.commit()
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "tick-two", launch)
    assert len(ec2.calls) == 1
    operation, _, events = await read_operation(controller_database)
    assert operation.status == "failed" and operation.error_class == "launch_unconfirmed"
    assert events == ["launch_unconfirmed"]


@pytest.mark.asyncio
async def test_exhausted_launch_stays_unknown_while_inventory_cannot_be_read(controller_database, monkeypatch):
    monkeypatch.setattr(MODULE, "DEV_BOX_LAUNCH_RETRY_BOUND", 1)
    ec2 = UnreachableEC2()
    launch = MODULE.LaunchTemplate("lt-example", "4", "us-east-1")
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "tick-one", launch)

    def unreadable(**kwargs):
        raise ConnectionError("describe timed out")

    ec2.describe_instances = unreadable
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "tick-two", launch)
    operation, _, events = await read_operation(controller_database)
    assert operation.status == "unknown" and operation.error_class == "provider_unknown"
    assert len(ec2.calls) == 1 and events == []


class ReleaseEC2(RefusingEC2):
    """Refuses launches; answers inventory by ClientToken or InstanceIds; records terminations."""

    def __init__(self):
        super().__init__()
        self.stray = None
        self.inventory_error = None
        self.describes = []
        self.terminated = []

    def describe_instances(self, **kwargs):
        self.describes.append(kwargs)
        if self.inventory_error:
            raise self.inventory_error
        if "InstanceIds" in kwargs:
            matches = [self.stray] if self.stray and self.stray["InstanceId"] in kwargs["InstanceIds"] else []
        else:
            token = next(item["Values"][0] for item in kwargs["Filters"] if item["Name"] == "client-token")
            matches = [self.stray] if self.stray and self.stray["ClientToken"] == token else []
        return {"Reservations": [{"Instances": matches}]} if matches else {"Reservations": []}

    def terminate_instances(self, **kwargs):
        self.terminated.extend(kwargs["InstanceIds"])
        self.stray["State"] = {"Name": "terminated"}


async def admit_release(controller_database, retention="retain"):
    async with controller_database() as session:
        box = await session.get(DevBox, "box")
        box.desired_state = "released"
        session.add(DevBoxOperation(id="release", box_id="box", user_id="example-owner", org_id="example-org",
                                    deployment_id="example-deployment", machine_generation=1, action="release", status="pending",
                                    idempotency_key="release-key", request_digest="digest", actor_user_id="example-owner",
                                    provider_token="b" * 64, progress="admitted", retention_choice=retention))
        await session.commit()


async def read_release(controller_database):
    async with controller_database() as session:
        release = await session.get(DevBoxOperation, "release")
        launch = await session.get(DevBoxOperation, "operation")
        box = await session.get(DevBox, "box")
        instance = await session.scalar(select(DevBoxInstance))
        events = list(await session.scalars(select(DevBoxEvent.event_type).order_by(DevBoxEvent.created_at, DevBoxEvent.id)))
        return release, launch, box, instance, events


@pytest.mark.asyncio
async def test_release_completes_after_refused_launch_is_proven_absent_without_provider_mutation(controller_database):
    from controller import cleanup

    ec2 = ReleaseEC2()
    launch = MODULE.LaunchTemplate("lt-example", "4", "us-east-1", account_id="000000000000")
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "worker-one", launch)
    operation, _, _ = await read_operation(controller_database)
    assert operation.status == "failed" and operation.provider_request_ref == "launch:" + "a" * 64
    await admit_release(controller_database)
    assert await cleanup.reconcile_release(controller_database, ec2, "release", "worker-two", launch)
    release, failed_launch, box, instance, events = await read_release(controller_database)
    assert release.status == "succeeded" and release.progress == "release_verified" and release.error_class is None
    assert box.status == "released" and box.observed_state == "released"
    assert failed_launch.status == "failed" and failed_launch.provider_request_ref == "launch-absent:" + "a" * 64
    assert instance.provider_instance_id is None and instance.observed_state == "absent" and instance.error_class == "launch_absent"
    assert set(events) >= {"launch_refused", "launch_absent", "release_verified"}
    assert len(ec2.calls) == 1 and ec2.terminated == []
    # The absent launch is settled once: a later release tick does not read inventory for it again.
    assert not await cleanup.reconcile_release(controller_database, ec2, "release", "worker-three", launch)


@pytest.mark.asyncio
async def test_release_adopts_and_terminates_a_stray_instance_found_by_the_launch_token(controller_database):
    from controller import cleanup

    ec2 = ReleaseEC2()
    launch = MODULE.LaunchTemplate("lt-example", "4", "us-east-1", account_id="000000000000")
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "worker-one", launch)
    async with controller_database() as session:
        box = await session.get(DevBox, "box")
        operation = await session.get(DevBoxOperation, "operation")
        tags = MODULE.ownership_tags(box, operation)
    ec2.stray = {
        "InstanceId": "i-stray", "ClientToken": "a" * 64, "State": {"Name": "running"}, "PrivateIpAddress": "10.4.0.9",
        "Placement": {"AvailabilityZone": "us-east-1a"}, "Tags": [{"Key": key, "Value": value} for key, value in tags.items()],
    }
    await admit_release(controller_database)
    assert await cleanup.reconcile_release(controller_database, ec2, "release", "worker-two", launch)
    release, failed_launch, box, instance, events = await read_release(controller_database)
    assert release.status == "succeeded" and box.status == "released"
    assert ec2.terminated == ["i-stray"]
    assert failed_launch.status == "failed" and failed_launch.provider_request_ref == "i-stray"
    assert instance.provider_instance_id == "i-stray" and instance.observed_state == "terminated"
    assert instance.availability_zone == "us-east-1a" and instance.provider_account_ref == "000000000000"
    assert set(events) >= {"launch_refused", "launch_adopted", "instance_terminated", "release_verified"}
    assert len(ec2.calls) == 1


@pytest.mark.parametrize("status", ["pending", "unknown", "succeeded"])
@pytest.mark.asyncio
async def test_release_keeps_an_unsettled_launch_unresolved_without_reading_inventory(controller_database, status):
    from controller import cleanup
    from sqlalchemy import text

    ec2 = ReleaseEC2()
    launch = MODULE.LaunchTemplate("lt-example", "4", "us-east-1")
    async with controller_database() as session:
        # Gateway admission never lets a release coexist with an open launch; drop the guard index here to
        # exercise the controller's own fence against releasing before the launch outcome is settled.
        await session.execute(text("DROP INDEX uq_dev_box_active_operation"))
        open_launch = await session.get(DevBoxOperation, "operation")
        open_launch.status = status
        open_launch.progress = "launch_intent"
        open_launch.provider_request_ref = "launch:" + "a" * 64
        await session.commit()
    await admit_release(controller_database)
    assert await cleanup.reconcile_release(controller_database, ec2, "release", "worker", launch)
    release, open_launch, box, _, events = await read_release(controller_database)
    assert release.status == "unknown" and release.error_class == "launch_inventory_unresolved"
    assert open_launch.status == status and open_launch.provider_request_ref == "launch:" + "a" * 64
    assert box.status == "requested" and events == []
    assert ec2.describes == [] and ec2.terminated == []


@pytest.mark.asyncio
async def test_release_stays_unresolved_while_launch_inventory_cannot_be_read(controller_database):
    from controller import cleanup

    ec2 = ReleaseEC2()
    launch = MODULE.LaunchTemplate("lt-example", "4", "us-east-1")
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "worker-one", launch)
    await admit_release(controller_database, retention="delete")
    ec2.inventory_error = ConnectionError("describe timed out")
    assert await cleanup.reconcile_release(controller_database, ec2, "release", "worker-two", launch)
    release, failed_launch, box, _, events = await read_release(controller_database)
    assert release.status == "unknown" and release.error_class == "launch_inventory_unresolved"
    assert box.status == "requested" and failed_launch.provider_request_ref == "launch:" + "a" * 64
    assert "launch_absent" not in events and ec2.terminated == []
    ec2.inventory_error = None
    assert await cleanup.reconcile_release(controller_database, ec2, "release", "worker-three", launch)
    release, failed_launch, box, _, events = await read_release(controller_database)
    assert release.status == "succeeded" and box.status == "released"
    assert failed_launch.provider_request_ref == "launch-absent:" + "a" * 64 and "launch_absent" in events


KMS_REASON = {"Code": "Client.InvalidKMSKey.InvalidState", "Message": "The KMS key provided is in an incorrect state"}


def launched_ec2(state, state_reason=None):
    ec2 = FakeEC2()
    ec2.lose_response = False
    ec2.visible = True
    ec2.state = state
    ec2.state_reason = state_reason
    return ec2


@pytest.mark.parametrize("state, state_reason, error_class", [
    ("terminated", KMS_REASON, "provider_refused:Client.InvalidKMSKey.InvalidState"),
    ("shutting-down", KMS_REASON, "provider_refused:Client.InvalidKMSKey.InvalidState"),
    ("terminated", None, "instance_terminated_at_launch"),
    ("stopped", {"Code": "Server.InternalError", "Message": "internal error"}, "provider_refused:Server.InternalError"),
])
@pytest.mark.asyncio
async def test_instance_ended_by_ec2_at_launch_fails_with_its_state_reason(controller_database, caplog, state, state_reason, error_class):
    import logging

    ec2 = launched_ec2(state, state_reason)
    launch = MODULE.LaunchTemplate("lt-example", "4", "us-east-1", account_id="000000000000")
    with caplog.at_level(logging.INFO, logger=MODULE.__name__):
        assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "worker-one", launch)
    operation, box, events = await read_operation(controller_database)
    async with controller_database() as session:
        instance = await session.scalar(select(DevBoxInstance))
    assert operation.status == "failed" and operation.error_class == error_class
    assert operation.progress == "instance_observed" and operation.provider_request_ref == "i-owned-example"
    assert instance.provider_instance_id == "i-owned-example" and instance.observed_state == state
    assert instance.error_class == error_class and instance.readiness_class is None
    assert box.status == "requested" and box.observed_state == state and box.desired_state == "running"
    assert events == ["launch_terminated"]
    line = next(record for record in caplog.records if "operation_id=operation" in record.getMessage())
    assert line.levelno == logging.WARNING and "status=failed" in line.getMessage()
    if state_reason:
        assert f"provider_code={state_reason['Code']}" in line.getMessage() and state_reason["Message"] in line.getMessage()
    # A failed operation is no longer claimable and the machine is never launched again.
    assert not await MODULE.reconcile_setup(controller_database, ec2, "operation", "worker-two", launch)
    assert len(ec2.calls) == 1


@pytest.mark.asyncio
async def test_pending_instance_keeps_waiting_until_it_runs(controller_database):
    ec2 = launched_ec2("pending")
    launch = MODULE.LaunchTemplate("lt-example", "4", "us-east-1", account_id="000000000000")
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "worker-one", launch)
    operation, box, events = await read_operation(controller_database)
    async with controller_database() as session:
        instance = await session.scalar(select(DevBoxInstance))
    assert operation.status == "pending" and operation.progress == "instance_observed" and operation.error_class is None
    assert instance.provider_instance_id == "i-owned-example" and instance.observed_state == "pending"
    assert box.observed_state == "pending" and events == []
    ec2.instance["State"] = {"Name": "running"}
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "worker-two", launch)
    operation, box, events = await read_operation(controller_database)
    assert operation.status == "succeeded" and box.status == "running" and box.observed_state == "running"
    assert len(ec2.calls) == 1 and events == []


@pytest.mark.asyncio
async def test_owner_initiated_stop_right_after_launch_is_not_a_launch_failure(controller_database):
    ec2 = launched_ec2("stopped", {"Code": MODULE.USER_INITIATED_SHUTDOWN, "Message": "Client.UserInitiatedShutdown"})
    launch = MODULE.LaunchTemplate("lt-example", "4", "us-east-1")
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "worker-one", launch)
    operation, box, events = await read_operation(controller_database)
    assert operation.status == "pending" and operation.error_class is None and events == []
    assert box.observed_state == "stopped"


@pytest.mark.asyncio
async def test_release_after_ec2_terminated_the_launch_skips_the_already_terminated_machine(controller_database):
    from controller import cleanup

    ec2 = launched_ec2("terminated", KMS_REASON)
    launch = MODULE.LaunchTemplate("lt-example", "4", "us-east-1", account_id="000000000000")
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "worker-one", launch)
    operation, _, _ = await read_operation(controller_database)
    assert operation.status == "failed" and operation.provider_request_ref == "i-owned-example"
    await admit_release(controller_database)
    assert await cleanup.reconcile_release(controller_database, ec2, "release", "worker-two", launch)
    release, failed_launch, box, instance, events = await read_release(controller_database)
    assert release.status == "succeeded" and release.progress == "release_verified"
    assert box.status == "released" and box.observed_state == "released"
    assert ec2.terminated == [] and len(ec2.calls) == 1
    assert instance.provider_instance_id == "i-owned-example" and instance.observed_state == "terminated"
    assert failed_launch.provider_request_ref == "i-owned-example"
    assert events == ["launch_terminated", "instance_terminated", "release_verified"]
    # A machine EC2 has already forgotten is handled the same way.
    async with controller_database() as session:
        await session.execute(DevBoxOperation.__table__.update().where(DevBoxOperation.id == "release").values(status="pending", progress="admitted"))
        box = await session.get(DevBox, "box")
        box.status = "requested"
        box.observed_state = "terminated"
        await session.commit()
    ec2.instance = None
    assert await cleanup.reconcile_release(controller_database, ec2, "release", "worker-three", launch)
    release, _, box, _, _ = await read_release(controller_database)
    assert release.status == "succeeded" and box.status == "released" and ec2.terminated == []


@pytest.mark.asyncio
async def test_lease_renewal_fences_other_workers_and_old_epochs(controller_database):
    from controller.fencing import claim, renew

    lease = await claim(controller_database, "operation", "worker-one", ("setup",), lease_seconds=1)
    assert lease is not None
    async with controller_database() as session:
        before = (await session.get(DevBoxOperation, "operation")).lease_expires_at
    assert await renew(controller_database, "operation", "worker-one", lease, lease_seconds=60)
    assert not await renew(controller_database, "operation", "worker-one", lease - 1, lease_seconds=60)
    assert await claim(controller_database, "operation", "worker-two", ("setup",)) is None
    async with controller_database() as session:
        operation = await session.get(DevBoxOperation, "operation")
        assert operation.lease_expires_at > before
        assert operation.lease_owner == "worker-one"


@pytest.mark.asyncio
async def test_owner_revocation_blocks_delayed_setup_before_ec2(controller_database):
    from datetime import UTC, datetime

    async with controller_database() as session:
        membership = await session.scalar(select(TenantMembership))
        membership.revoked_at = datetime.now(UTC)
        await session.commit()
    ec2 = FakeEC2()
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "worker-one", MODULE.LaunchTemplate("lt-example", "4", "us-east-1"))
    assert ec2.calls == []
    async with controller_database() as session:
        operation = await session.get(DevBoxOperation, "operation")
        assert operation.error_class == "owner_membership_revoked"
        assert operation.status == "unknown"


@pytest.mark.asyncio
async def test_restart_refuses_overcommitted_running_capacity_before_provider_call(controller_database):
    ec2 = FakeEC2()
    async with controller_database() as session:
        policy = await session.get(DevBoxPolicy, "policy")
        policy.max_running_boxes = 0
        await session.commit()
    assert await MODULE.reconcile_setup(controller_database, ec2, "operation", "restarted-worker", MODULE.LaunchTemplate("lt-example", "4", "us-east-1"))
    assert ec2.calls == []
    async with controller_database() as session:
        operation = await session.get(DevBoxOperation, "operation")
        assert operation.error_class == "quota_changed"
        assert operation.status == "unknown"


@pytest.mark.parametrize("address, expected", [
    ("10.4.0.3", "10.4.0.3"), ("172.16.1.2", "172.16.1.2"),
    ("192.168.1.2", "192.168.1.2"), ("203.0.113.3", None),
    ("169.254.169.254", None), ("0.0.0.0", None), (None, None), ("not-an-ip", None),
])
def test_observed_private_address_never_admits_public_or_missing_address(address, expected):
    assert MODULE.private_host_address({"PrivateIpAddress": address}) == expected
    assert MODULE.private_host_address({}) is None


@pytest.mark.asyncio
async def test_wake_rebinds_private_address_and_stop_removes_old_route(controller_database, monkeypatch):
    from controller import state

    async def mounted_workspace(*args, **kwargs):
        return None

    monkeypatch.setattr(state, "workspace", mounted_workspace)

    class OwnedEC2:
        address = "10.4.0.3"
        observed_state = "running"

        def describe_instances(self, *, InstanceIds):
            assert InstanceIds == ["i-owned-example"]
            return {"Reservations": [{"Instances": [{
                "InstanceId": "i-owned-example",
                "PrivateIpAddress": self.address,
                "State": {"Name": self.observed_state},
                "Tags": [{"Key": key, "Value": value} for key, value in self.tags.items()],
            }]}]}

    provider = OwnedEC2()
    async with controller_database() as session:
        box = await session.get(DevBox, "box")
        operation = await session.get(DevBoxOperation, "operation")
        operation.action = "start"
        box.status = "stopped"
        box.observed_state = "stopped"
        provider.tags = MODULE.ownership_tags(box, operation)
        session.add(DevBoxInstance(box_id=box.id, user_id=box.user_id, org_id=box.org_id,
                                   deployment_id=box.deployment_id, machine_generation=1,
                                   template_revision="r1", provider_instance_id="i-owned-example",
                                   observed_state="stopped", private_address="10.4.0.2",
                                   enrollment_public_key=b"stale-key", certificate_fingerprint="a" * 64))
        await session.commit()

    assert await state.reconcile_state(controller_database, provider, "operation", "worker")
    async with controller_database() as session:
        instance = await session.scalar(select(DevBoxInstance))
        assert instance.private_address == "10.4.0.3"
        assert instance.readiness_class == "machine_running"
        # The host's /run/adp (tmpfs) is empty after a start: both the enrollment key and the
        # certificate pin must be forgotten so the controller re-provisions them (#8223).
        assert instance.enrollment_public_key is None
        assert instance.certificate_fingerprint is None
        operation = await session.get(DevBoxOperation, "operation")
        operation.action = "stop"
        operation.status = "pending"
        operation.progress = "admitted"
        box = await session.get(DevBox, "box")
        box.desired_state = "stopped"
        await session.commit()

    provider.observed_state = "stopped"
    assert await state.reconcile_state(controller_database, provider, "operation", "worker")
    async with controller_database() as session:
        instance = await session.scalar(select(DevBoxInstance))
        assert instance.private_address is None
        assert instance.readiness_class is None
        operation = await session.get(DevBoxOperation, "operation")
        assert operation.status == "succeeded"


def test_controller_carries_only_approved_image_profile_revision():
    import hashlib
    import json

    from controller.worker import validate_release

    manifest = {"component": "dev-box", "deployment_id": "example-deployment",
                "account_id": "000000000000",
                "image_id": "ami-example", "source_revision": "a" * 40,
                "template_revision": "r1", "dashboard_enabled": True,
                "crew_profile_revision": "crew-r1", "region": "us-east-1",
                "instance_size": "t3.small", "workspace_disk_gb": 40,
                "kms_key_arn": "arn:example"}
    outputs = {field: {"value": value} for field, value in {
        "image_id": "ami-example", "source_revision": "a" * 40,
        "template_revision": "r1", "launch_template_id": "lt-example",
        "launch_template_version": 4,
    }.items()}
    def seal():
        manifest["manifest_sha256"] = hashlib.sha256(json.dumps({
            field: value for field, value in manifest.items() if field != "manifest_sha256"
        }, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    seal()
    assert validate_release(manifest, outputs, "example-deployment").profile_revision == "crew-r1"
    assert validate_release(manifest, outputs, "example-deployment").account_id == "000000000000"
    manifest["gateway_execute_arn"] = "arn:aws:execute-api:us-east-1:000000000000:exampleapi/dev"
    seal()
    with pytest.raises(ValueError, match="gateway bootstrap is not pinned"):
        validate_release(manifest, outputs, "example-deployment")
    manifest["crew_model_id"] = "us.anthropic.example-v1:0"
    seal()
    assert validate_release(manifest, outputs, "example-deployment").crew_model_id == manifest["crew_model_id"]
    manifest.pop("gateway_execute_arn")
    manifest.pop("crew_model_id")
    manifest.pop("crew_profile_revision")
    seal()
    with pytest.raises(ValueError, match="profile is not pinned"):
        validate_release(manifest, outputs, "example-deployment")


def test_launch_tags_instance_volume_and_primary_interface(tmp_path):
    """The controller policy requires ownership request tags on instance, volume and ENI."""
    import inspect

    source = inspect.getsource(MODULE.reconcile_setup)
    assert '("instance", "volume", "network-interface")' in source
