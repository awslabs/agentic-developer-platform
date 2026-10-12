"""Mounted Dev Box API exercises real admission rows, not a mocked controller."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.auth.middleware import get_current_user_context
from src.cloud_desktop.routes import router
from src.shared.database import get_db
from src.shared.models.base import Base
from src.shared.models.dev_box import DevBox, DevBoxEvent, DevBoxInstance, DevBoxOperation, DevBoxPolicy, DevBoxResource, DevBoxTemplate
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import Organization, User
from src.shared.models.vault import UserIdentity
from src.shared.schemas.auth import TokenContext


def context(subject, org="one"):
    return TokenContext(
        user_id=subject, org_id=org, team_id="team", department_id="dept", account_type="human", expires_at=datetime.now(UTC) + timedelta(hours=1)
    )


@pytest.fixture
async def database(monkeypatch):
    monkeypatch.setenv("BG_DEV_BOX_DEPLOYMENT_ID", "test-deployment")
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})

    @event.listens_for(engine.sync_engine, "connect")
    def enable_fks(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    tables = [
        Organization.__table__,
        User.__table__,
        TenantMembership.__table__,
        UserIdentity.__table__,
        DevBoxPolicy.__table__,
        DevBoxTemplate.__table__,
        DevBox.__table__,
        DevBoxInstance.__table__,
        DevBoxResource.__table__,
        DevBoxOperation.__table__,
        DevBoxEvent.__table__,
    ]
    async with engine.begin() as connection:
        await connection.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all([Organization(id="one", name="One"), Organization(id="two", name="Two")])
        session.add_all(
            [
                User(id="alice", org_id="one", team_id="team", email="alice@example.test", cognito_sub="alice-sub"),
                User(id="bob", org_id="one", team_id="team", email="bob@example.test", cognito_sub="bob-sub"),
                User(id="other", org_id="two", team_id="team", email="other@example.test", cognito_sub="other-sub"),
            ]
        )
        await session.flush()
        session.add_all(
            [
                TenantMembership(user_id=identity, tenant_id=org, revoked_at=None)
                for identity, org in (("alice", "one"), ("bob", "one"), ("other", "two"))
            ]
        )
        session.add_all(
            [
                DevBoxPolicy(
                    id="p1",
                    org_id="one",
                    deployment_id="test-deployment",
                    enabled=True,
                    max_live_boxes=1,
                    max_running_boxes=1,
                    allowed_sizes=["small"],
                    max_disk_gb=50,
                ),
                DevBoxPolicy(
                    id="p2",
                    org_id="two",
                    deployment_id="test-deployment",
                    enabled=True,
                    max_live_boxes=1,
                    max_running_boxes=1,
                    allowed_sizes=["small"],
                    max_disk_gb=50,
                ),
                DevBoxTemplate(id="t1", name="assistant", revision="r1", profile="crew", instance_size="small", disk_gb=30, approved=True),
            ]
        )
        await session.commit()
    yield factory
    await engine.dispose()


def client(factory, caller, *, raise_server_exceptions=False):
    app = FastAPI()
    app.include_router(router)

    async def get_session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = get_session
    app.dependency_overrides[get_current_user_context] = lambda: caller
    return TestClient(app, raise_server_exceptions=raise_server_exceptions)


def create(http, key="setup-1", profile="crew"):
    return http.post("/cloud-desktops", headers={"Idempotency-Key": key}, json={"template": "assistant", "profile": profile})


@pytest.mark.asyncio
async def test_duplicate_request_and_changed_digest_have_one_reservation(database):
    http = client(database, context("alice-sub"))
    first = create(http)
    assert first.status_code == 202, first.text
    assert first.json()["status"] == "pending"
    assert create(http).json() == first.json()
    assert create(http, profile="different").status_code == 409
    assert create(http, key="second").status_code == 409
    async with database() as db:
        assert await db.scalar(select(func.count(DevBox.id))) == 1
        assert await db.scalar(select(func.count(DevBoxOperation.id))) == 1
        assert await db.scalar(select(func.count(DevBoxEvent.id))) == 1


@pytest.mark.asyncio
async def test_owner_scope_revocation_and_quota(database, monkeypatch):
    alice = client(database, context("alice-sub"))
    bob = client(database, context("bob-sub"))
    other = client(database, context("other-sub", "two"))
    forged_org = client(database, context("other-sub", "one"), raise_server_exceptions=True)
    admitted = create(alice).json()
    identifier = admitted["desktop_id"]
    assert create(bob).status_code == 403
    assert bob.get(f"/cloud-desktops/{identifier}").status_code == 404
    assert bob.get(f"/cloud-desktops/{identifier}/operations/{admitted['operation_id']}").status_code == 404
    assert (
        bob.post(f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "x"}, json={"workspace_retention": "retain"}).status_code == 404
    )
    assert other.get(f"/cloud-desktops/{identifier}").status_code == 404
    assert other.get("/cloud-desktops").json()["items"] == []
    assert create(forged_org, key="forged-org").status_code == 403
    assert create(other).status_code == 202
    assert alice.get(f"/cloud-desktops/{identifier}").json()["observed_state"] == "unknown"
    assert len(alice.get("/cloud-desktops").json()["items"]) == 1
    async with database() as db:
        member = await db.scalar(select(TenantMembership).where(TenantMembership.user_id == "alice"))
        member.revoked_at = datetime.now(UTC)
        await db.commit()
    assert alice.get("/cloud-desktops").status_code == 403
    assert alice.get(f"/cloud-desktops/{identifier}").status_code == 403
    assert create(alice, key="new").status_code == 403
    monkeypatch.setenv("BG_DEV_BOX_DEPLOYMENT_ID", "other-deployment")
    assert alice.get(f"/cloud-desktops/{identifier}").status_code == 403


@pytest.mark.asyncio
async def test_policy_and_template_default_deny_without_reservation(database, monkeypatch):
    http = client(database, context("alice-sub"))
    assert create(http, profile="unapproved").status_code == 403
    assert (
        http.post(
            "/cloud-desktops", json={"template": "assistant", "profile": "crew", "user_id": "bob"}, headers={"Idempotency-Key": "forged"}
        ).status_code
        == 422
    )
    async with database() as db:
        policy = await db.get(DevBoxPolicy, "p1")
        policy.enabled = False
        await db.commit()
    assert create(http).status_code == 403
    async with database() as db:
        policy = await db.get(DevBoxPolicy, "p1")
        policy.enabled = True
        policy.max_running_boxes = 0
        await db.commit()
    assert create(http).status_code == 403
    monkeypatch.delenv("BG_DEV_BOX_DEPLOYMENT_ID")
    assert create(http).status_code == 403
    async with database() as db:
        assert await db.scalar(select(func.count(DevBox.id))) == 0


@pytest.mark.asyncio
async def test_conflicts_and_unknown_operation_are_pollable(database):
    http = client(database, context("alice-sub"))
    setup = create(http).json()
    identifier = setup["desktop_id"]
    url = f"/cloud-desktops/{identifier}/operations/{setup['operation_id']}"
    assert http.get(url).json()["status"] == "pending"
    assert http.get(f"/cloud-desktops/{identifier}/operations/not-an-operation").status_code == 404
    assert http.post(f"/cloud-desktops/{identifier}/stop", headers={"Idempotency-Key": "stop-1"}).status_code == 409
    async with database() as db:
        operation = await db.get(DevBoxOperation, setup["operation_id"])
        operation.status = "unknown"
        await db.commit()
    assert http.get(url).json()["status"] == "unknown"
    assert (
        http.post(
            f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "release-1"}, json={"workspace_retention": "retain"}
        ).status_code
        == 409
    )
    async with database() as db:
        operation = await db.get(DevBoxOperation, setup["operation_id"])
        operation.status = "succeeded"
        await db.commit()
    stop = http.post(f"/cloud-desktops/{identifier}/stop", headers={"Idempotency-Key": "stop-1"})
    assert stop.status_code == 202 and stop.json()["status"] == "pending"
    assert http.post(f"/cloud-desktops/{identifier}/stop", headers={"Idempotency-Key": "stop-1"}).json() == stop.json()
    assert (
        http.post(f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "stop-1"}, json={"workspace_retention": "retain"}).status_code
        == 409
    )
    async with database() as db:
        operation = await db.get(DevBoxOperation, stop.json()["operation_id"])
        operation.status = "succeeded"
        await db.commit()
    release = http.post(f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "release-1"}, json={"workspace_retention": "retain"})
    assert release.status_code == 202 and release.json()["status"] == "pending"
    assert create(http, key="new-setup").status_code == 409
    assert http.get(f"/cloud-desktops/{identifier}").json()["desired_state"] == "released"
    assert http.get(f"/cloud-desktops/{identifier}").json()["observed_state"] == "unknown"


@pytest.mark.asyncio
async def test_disabled_admission_still_allows_owner_cleanup(database):
    http = client(database, context("alice-sub"))
    setup = create(http).json()
    identifier = setup["desktop_id"]
    async with database() as db:
        operation = await db.get(DevBoxOperation, setup["operation_id"])
        operation.status = "succeeded"
        policy = await db.get(DevBoxPolicy, "p1")
        policy.enabled = False
        await db.commit()
    assert create(http, key="new").status_code == 403
    assert http.post(f"/cloud-desktops/{identifier}/start", headers={"Idempotency-Key": "start"}).status_code == 403
    stop = http.post(f"/cloud-desktops/{identifier}/stop", headers={"Idempotency-Key": "stop"})
    assert stop.status_code == 202
    async with database() as db:
        operation = await db.get(DevBoxOperation, stop.json()["operation_id"])
        operation.status = "succeeded"
        await db.commit()
    release = http.post(f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "release"}, json={"workspace_retention": "retain"})
    assert release.status_code == 202 and release.json()["status"] == "pending"
    assert http.get(f"/cloud-desktops/{identifier}").json()["observed_state"] == "unknown"


class FakeEC2:
    def __init__(self):
        self.launches = []
        self.visible = False
        self.instance = None
        self.instances = {}
        self.lose_response = True
        self.actions = []

    def run_instances(self, **kwargs):
        self.launches.append(kwargs)
        self.instance = {
            "InstanceId": "i-example-owned" if len(self.launches) == 1 else "i-example-replacement",
            "ClientToken": kwargs["ClientToken"],
            "Tags": kwargs["TagSpecifications"][0]["Tags"],
            "State": {"Name": "running"},
            "Placement": {"AvailabilityZone": "us-east-1a"},
        }
        self.instances[self.instance["InstanceId"]] = self.instance
        if self.lose_response:
            raise ConnectionError("provider accepted the launch but response was lost")
        return {"Instances": [self.instance]}

    def describe_instances(self, **kwargs):
        if "InstanceIds" in kwargs:
            instances = [self.instances[identity] for identity in kwargs["InstanceIds"] if identity in self.instances]
        else:
            filters = kwargs["Filters"]
            token = next(item["Values"][0] for item in filters if item["Name"] == "client-token")
            instances = [item for item in self.instances.values() if item["ClientToken"] == token] if self.visible else []
        return {"Reservations": [{"Instances": instances}]} if instances else {"Reservations": []}

    def create_volume(self, **kwargs):
        self.volume_calls = getattr(self, "volume_calls", [])
        self.volume_calls.append(kwargs)
        if not hasattr(self, "volume"):
            self.volume = {
                "VolumeId": "vol-owned-example",
                "Size": kwargs["Size"],
                "Encrypted": kwargs["Encrypted"],
                "KmsKeyId": kwargs["KmsKeyId"],
                "AvailabilityZone": kwargs["AvailabilityZone"],
                "Tags": kwargs["TagSpecifications"][0]["Tags"],
                "State": "available",
                "Attachments": [],
            }
        return {"VolumeId": self.volume["VolumeId"]}

    def describe_volumes(self, **kwargs):
        if "VolumeIds" in kwargs and hasattr(self, "volume"):
            assert kwargs["VolumeIds"] == [self.volume["VolumeId"]]
        return {"Volumes": [self.volume]} if hasattr(self, "volume") else {"Volumes": []}

    def attach_volume(self, **kwargs):
        self.volume["State"] = "in-use"
        self.volume["Attachments"] = [{"InstanceId": kwargs["InstanceId"], "State": "attached"}]
        self.actions.append(("attach", kwargs["InstanceId"]))
        if getattr(self, "lose_attachment", False):
            raise ConnectionError("attach response was lost")

    def detach_volume(self, **kwargs):
        self.actions.append(("detach", kwargs["InstanceId"]))
        self.volume["State"] = "available"
        self.volume["Attachments"] = []
        if getattr(self, "lose_detachment", False):
            raise ConnectionError("detach response was lost")

    def stop_instances(self, **kwargs):
        self.actions.append(("stop", kwargs["InstanceIds"][0]))
        self.instances[kwargs["InstanceIds"][0]]["State"] = {"Name": "stopped"}

    def start_instances(self, **kwargs):
        self.actions.append(("start", kwargs["InstanceIds"][0]))
        self.instances[kwargs["InstanceIds"][0]]["State"] = {"Name": "running"}

    def terminate_instances(self, **kwargs):
        instance_id = kwargs["InstanceIds"][0]
        self.actions.append(("terminate", instance_id))
        self.instances[instance_id]["State"] = {"Name": "terminated"}
        if hasattr(self, "volume") and self.volume["Attachments"] and self.volume["Attachments"][0]["InstanceId"] == instance_id:
            self.volume["Attachments"] = []
            self.volume["State"] = "available"
        if getattr(self, "lose_termination", False):
            self.lose_termination = False
            raise ConnectionError("termination response was lost")

    def delete_volume(self, **kwargs):
        assert kwargs["VolumeId"] == self.volume["VolumeId"]
        self.actions.append(("delete_volume", kwargs["VolumeId"]))
        if not getattr(self, "delay_deletion", False):
            del self.volume
        if getattr(self, "lose_deletion", False):
            raise ConnectionError("volume deletion response was lost")


class FakeSSM:
    def __init__(self):
        self.calls = []

    def describe_instance_information(self, **kwargs):
        filters = kwargs["Filters"]
        self.calls.append(filters)
        return {"InstanceInformationList": [{"InstanceId": filters[0]["Values"][0], "PingStatus": "Online"}]}


@pytest.mark.asyncio
async def test_mounted_setup_worker_restart_and_operation_poll(database, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "user-services" / "dev-box"))
    from controller.launch import LaunchTemplate
    from controller.worker import scan_once

    async with database() as db:
        template = await db.get(DevBoxTemplate, "t1")
        template.image_ref = "ami-example"
        await db.commit()

    http = client(database, context("alice-sub"))
    accepted = create(http)
    assert accepted.status_code == 202
    operation = accepted.json()
    assert operation["progress"] == "admitted"
    operation_url = f"/cloud-desktops/{operation['desktop_id']}/operations/{operation['operation_id']}"
    ec2 = FakeEC2()
    ssm = FakeSSM()
    launch_template = LaunchTemplate("lt-example", "1", "us-east-1", "ami-example", "r1", "small", 30, "kms-example")
    assert await scan_once(database, ec2, ssm, "test-deployment", launch_template, "first-worker") == 1
    pending = http.get(operation_url).json()
    assert pending["status"] == "unknown"
    assert pending["error_class"] == "provider_unknown"
    assert pending["progress"] == "launch_intent"
    assert ssm.calls == []
    assert len(ec2.launches) == 1
    assert await scan_once(database, ec2, ssm, "test-deployment", launch_template, "restarted-worker") == 1
    assert http.get(operation_url).json()["status"] == "unknown"
    ec2.visible = True
    assert await scan_once(database, ec2, ssm, "test-deployment", launch_template, "restarted-worker") == 1
    assert len(ec2.launches) == 1
    assert http.get(operation_url).json()["status"] == "succeeded", http.get(operation_url).json()
    assert await scan_once(database, ec2, ssm, "test-deployment", launch_template, "restarted-worker") == 0
    result = http.get(operation_url).json()
    assert result["status"] == "succeeded"
    assert result["progress"] == "instance_observed"
    assert http.get(f"/cloud-desktops/{operation['desktop_id']}").json()["observed_state"] == "running"
    async with database() as db:
        instances = list(await db.scalars(select(DevBoxInstance)))
        assert len(instances) == 1
        assert instances[0].provider_instance_id == "i-example-owned"
        assert instances[0].readiness_class == "machine_ssm_online"
    assert ssm.calls == [[{"Key": "InstanceIds", "Values": ["i-example-owned"]}]]


def test_worker_refuses_mismatched_release_and_controller_account(monkeypatch):
    import hashlib
    import json

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "user-services" / "dev-box"))
    from controller.worker import controller_clients, validate_release

    manifest = {
        "component": "dev-box",
        "deployment_id": "test-deployment",
        "account_id": "000000000000",
        "region": "us-east-1",
        "image_id": "ami-example",
        "template_revision": "r1",
        "instance_size": "small",
        "workspace_disk_gb": 30,
        "source_revision": "f" * 40,
        "kms_key_arn": "kms-example",
    }
    manifest["manifest_sha256"] = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    outputs = {
        key: {"value": value}
        for key, value in (
            ("controller_role_arn", "arn:aws:iam::999999999999:role/foreign"),
            ("image_id", "ami-example"),
            ("template_revision", "r1"),
            ("source_revision", "f" * 40),
            ("launch_template_id", "lt-example"),
            ("launch_template_version", 1),
        )
    }
    assert validate_release(manifest, outputs, "test-deployment").template_id == "lt-example"
    with pytest.raises(ValueError, match="account"):
        controller_clients(None, manifest, outputs)
    outputs["image_id"]["value"] = "ami-other"
    with pytest.raises(ValueError, match="image"):
        validate_release(manifest, outputs, "test-deployment")
    manifest["region"] = "us-west-2"
    with pytest.raises(ValueError, match="digest"):
        validate_release(manifest, outputs, "test-deployment")


class StateEC2:
    def __init__(self, instance):
        self.instance = instance
        self.actions = []

    def describe_instances(self, **kwargs):
        assert kwargs["InstanceIds"] == [self.instance["InstanceId"]]
        return {"Reservations": [{"Instances": [self.instance]}]}

    def stop_instances(self, **kwargs):
        self.actions.append(("stop", kwargs["InstanceIds"]))
        self.instance["State"] = {"Name": "stopped"}

    def start_instances(self, **kwargs):
        self.actions.append(("start", kwargs["InstanceIds"]))
        self.instance["State"] = {"Name": "running"}


async def admitted_running_instance(database, http):
    accepted = create(http).json()
    async with database() as db:
        operation = await db.get(DevBoxOperation, accepted["operation_id"])
        box = await db.get(DevBox, accepted["desktop_id"])
        operation.status = "succeeded"
        box.status = "running"
        box.observed_state = "running"
        tags = {
            "adp:component": "dev-box",
            "adp:owner-id": box.user_id,
            "adp:deployment-id": box.deployment_id,
            "adp:box-id": box.id,
            "adp:generation": "1",
        }
        db.add(
            DevBoxInstance(
                id="instance-one",
                box_id=box.id,
                user_id=box.user_id,
                org_id=box.org_id,
                deployment_id=box.deployment_id,
                machine_generation=1,
                template_revision="r1",
                provider_instance_id="i-original",
                observed_state="running",
            )
        )
        await db.commit()
    return accepted, StateEC2(
        {
            "InstanceId": "i-original",
            "Tags": [{"Key": key, "Value": value} for key, value in tags.items()],
            "State": {"Name": "running"},
        }
    )


@pytest.mark.asyncio
async def test_controller_races_stop_and_start_without_flapping(database, monkeypatch):
    import asyncio

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "user-services" / "dev-box"))
    from controller.launch import LaunchTemplate
    from controller.worker import scan_once

    http = client(database, context("alice-sub"))
    setup, ec2 = await admitted_running_instance(database, http)
    identifier = setup["desktop_id"]
    stopped = http.post(f"/cloud-desktops/{identifier}/stop", headers={"Idempotency-Key": "stop-once"})
    assert stopped.status_code == 202
    assert http.post(f"/cloud-desktops/{identifier}/start", headers={"Idempotency-Key": "start-racing"}).status_code == 409
    await asyncio.gather(
        *(
            scan_once(database, ec2, FakeSSM(), "test-deployment", LaunchTemplate("lt-example", "1", "us-east-1"), worker)
            for worker in ("worker-one", "worker-two")
        )
    )
    assert ec2.actions == [("stop", ["i-original"])]
    assert http.get(f"/cloud-desktops/{identifier}/operations/{stopped.json()['operation_id']}").json()["status"] == "succeeded"
    assert http.get(f"/cloud-desktops/{identifier}").json()["observed_state"] == "stopped"


@pytest.mark.asyncio
async def test_stale_generation_and_revoked_owner_cannot_mutate_replacement(database, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "user-services" / "dev-box"))
    from controller.fencing import claim
    from controller.launch import LaunchTemplate
    from controller.worker import scan_once

    http = client(database, context("alice-sub"))
    setup, ec2 = await admitted_running_instance(database, http)
    stopped = http.post(f"/cloud-desktops/{setup['desktop_id']}/stop", headers={"Idempotency-Key": "stop-stale"}).json()
    lease = await claim(database, stopped["operation_id"], "old-worker", ("stop",))
    assert lease is not None
    async with database() as db:
        box = await db.get(DevBox, setup["desktop_id"])
        box.machine_generation = 2
        box.desired_state = "stopped"
        operation = await db.get(DevBoxOperation, stopped["operation_id"])
        operation.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
    assert await scan_once(database, ec2, FakeSSM(), "test-deployment", LaunchTemplate("lt-example", "1", "us-east-1"), "new-worker") == 1
    assert ec2.actions == []
    assert http.get(f"/cloud-desktops/{setup['desktop_id']}/operations/{stopped['operation_id']}").json()["error_class"] == "stale_generation"
    async with database() as db:
        box = await db.get(DevBox, setup["desktop_id"])
        assert box.machine_generation == 2
        assert box.observed_state == "running"
        member = await db.scalar(select(TenantMembership).where(TenantMembership.user_id == "alice"))
        member.revoked_at = datetime.now(UTC)
        await db.commit()
    assert await scan_once(database, ec2, FakeSSM(), "test-deployment", LaunchTemplate("lt-example", "1", "us-east-1"), "old-worker") == 1
    assert ec2.actions == []


@pytest.mark.asyncio
async def test_delayed_stop_rechecks_membership_before_provider_call(database, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "user-services" / "dev-box"))
    from controller.launch import LaunchTemplate
    from controller.worker import scan_once

    http = client(database, context("alice-sub"))
    setup, ec2 = await admitted_running_instance(database, http)
    stopped = http.post(f"/cloud-desktops/{setup['desktop_id']}/stop", headers={"Idempotency-Key": "stop-revoked"}).json()
    async with database() as db:
        member = await db.scalar(select(TenantMembership).where(TenantMembership.user_id == "alice"))
        member.revoked_at = datetime.now(UTC)
        await db.commit()
    await scan_once(database, ec2, FakeSSM(), "test-deployment", LaunchTemplate("lt-example", "1", "us-east-1"), "worker")
    assert ec2.actions == []
    operation_url = f"/cloud-desktops/{setup['desktop_id']}/operations/{stopped['operation_id']}"
    assert http.get(operation_url).status_code == 403
    async with database() as db:
        operation = await db.get(DevBoxOperation, stopped["operation_id"])
        box = await db.get(DevBox, setup["desktop_id"])
        assert operation.error_class == "owner_membership_revoked"
        assert box.observed_state == "running"


@pytest.mark.asyncio
async def test_inflight_old_worker_cannot_commit_after_replacement(database, monkeypatch):
    import asyncio

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "user-services" / "dev-box"))
    from controller.launch import LaunchTemplate
    from controller.worker import scan_once

    http = client(database, context("alice-sub"))
    setup, ec2 = await admitted_running_instance(database, http)
    stopped = http.post(f"/cloud-desktops/{setup['desktop_id']}/stop", headers={"Idempotency-Key": "stop-inflight"}).json()
    loop = asyncio.get_running_loop()

    async def retire():
        async with database() as db:
            box = await db.get(DevBox, setup["desktop_id"])
            box.machine_generation = 2
            db.add(
                DevBoxInstance(
                    id="replacement",
                    box_id=box.id,
                    user_id=box.user_id,
                    org_id=box.org_id,
                    deployment_id=box.deployment_id,
                    machine_generation=2,
                    template_revision="r1",
                    provider_instance_id="i-replacement",
                    observed_state="running",
                )
            )
            await db.commit()

    original_stop = ec2.stop_instances

    def replace_during_stop(**kwargs):
        original_stop(**kwargs)
        asyncio.run_coroutine_threadsafe(retire(), loop).result(timeout=5)

    ec2.stop_instances = replace_during_stop
    await scan_once(database, ec2, FakeSSM(), "test-deployment", LaunchTemplate("lt-example", "1", "us-east-1"), "old-worker")
    assert ec2.actions == [("stop", ["i-original"])]
    async with database() as db:
        box = await db.get(DevBox, setup["desktop_id"])
        operation = await db.get(DevBoxOperation, stopped["operation_id"])
        replacement = await db.scalar(select(DevBoxInstance).where(DevBoxInstance.machine_generation == 2))
        assert box.machine_generation == 2
        assert box.observed_state == "running"
        assert operation.error_class == "stale_generation"
        assert replacement.observed_state == "running"


async def boot_workspace(database, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "user-services" / "dev-box"))
    from controller.launch import LaunchTemplate
    from controller.worker import scan_once

    async with database() as db:
        template = await db.get(DevBoxTemplate, "t1")
        template.image_ref = "ami-example"
        await db.commit()
    http = client(database, context("alice-sub"))
    setup = create(http).json()
    ec2 = FakeEC2()
    launch_template = LaunchTemplate("lt-example", "1", "us-east-1", "ami-example", "r1", "small", 30, "kms-example")
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-one")
    ec2.visible = True
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-two")
    assert http.get(f"/cloud-desktops/{setup['desktop_id']}/operations/{setup['operation_id']}").json()["status"] == "succeeded"
    return http, setup, ec2, launch_template, scan_once


@pytest.mark.asyncio
async def test_owned_encrypted_workspace_survives_stop_start_and_replacement(database, monkeypatch):
    http, setup, ec2, launch_template, scan_once = await boot_workspace(database, monkeypatch)
    ec2.volume["Files"] = {"draft.txt": "unchanged"}
    identifier = setup["desktop_id"]
    async with database() as db:
        resources = list(await db.scalars(select(DevBoxResource)))
        assert len(resources) == 1
        assert resources[0].provider_resource_id == "vol-owned-example"
        assert resources[0].encrypted is True
        assert resources[0].retention_state == "retained"
    stopped = http.post(f"/cloud-desktops/{identifier}/stop", headers={"Idempotency-Key": "stop-disk"})
    assert stopped.status_code == 202
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-one")
    assert http.get(f"/cloud-desktops/{identifier}").json()["observed_state"] == "stopped"
    assert ec2.volume["Attachments"][0]["InstanceId"] == "i-example-owned"
    started = http.post(f"/cloud-desktops/{identifier}/start", headers={"Idempotency-Key": "start-disk"})
    assert started.status_code == 202
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-two")
    assert http.get(f"/cloud-desktops/{identifier}/operations/{started.json()['operation_id']}").json()["status"] == "succeeded"
    assert ec2.volume["Files"] == {"draft.txt": "unchanged"}
    stopped_again = http.post(f"/cloud-desktops/{identifier}/stop", headers={"Idempotency-Key": "stop-replace"})
    assert stopped_again.status_code == 202
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-one")
    replaced = http.post(f"/cloud-desktops/{identifier}/replace", headers={"Idempotency-Key": "replace-disk"})
    assert replaced.status_code == 202
    assert http.get(f"/cloud-desktops/{identifier}").json()["machine_generation"] == 2
    ec2.lose_response = False
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-two")
    assert http.get(f"/cloud-desktops/{identifier}/operations/{replaced.json()['operation_id']}").json()["status"] == "succeeded"
    assert ec2.volume["Attachments"] == [{"InstanceId": "i-example-replacement", "State": "attached"}]
    assert ec2.volume["Files"] == {"draft.txt": "unchanged"}
    assert ec2.actions.count(("detach", "i-example-owned")) == 1
    async with database() as db:
        instances = list(await db.scalars(select(DevBoxInstance).order_by(DevBoxInstance.machine_generation)))
        resources = list(await db.scalars(select(DevBoxResource)))
        assert [(item.machine_generation, item.provider_instance_id) for item in instances] == [
            (1, "i-example-owned"),
            (2, "i-example-replacement"),
        ]
        assert len(resources) == 1 and resources[0].machine_generation == 1
        assert resources[0].retention_state == "retained"


@pytest.mark.parametrize("corruption", ("foreign_owner", "wrong_key", "foreign_attachment", "duplicate_record"))
@pytest.mark.asyncio
async def test_start_refuses_foreign_or_incompatible_workspace(database, monkeypatch, corruption):
    http, setup, ec2, launch_template, scan_once = await boot_workspace(database, monkeypatch)
    identifier = setup["desktop_id"]
    stopped = http.post(f"/cloud-desktops/{identifier}/stop", headers={"Idempotency-Key": "stop-before-denial"})
    assert stopped.status_code == 202
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-one")
    if corruption == "foreign_owner":
        next(tag for tag in ec2.volume["Tags"] if tag["Key"] == "adp:owner-id")["Value"] = "foreign-owner"
    elif corruption == "wrong_key":
        ec2.volume["KmsKeyId"] = "kms-foreign"
    elif corruption == "foreign_attachment":
        ec2.volume["Attachments"][0]["InstanceId"] = "i-foreign"
    else:
        async with database() as db:
            disk = await db.scalar(select(DevBoxResource))
            db.add(
                DevBoxResource(
                    id="another-disk",
                    box_id=disk.box_id,
                    user_id=disk.user_id,
                    org_id=disk.org_id,
                    deployment_id=disk.deployment_id,
                    machine_generation=disk.machine_generation,
                    resource_kind="workspace_disk",
                    provider_resource_id="vol-another-disk",
                    size_gb=30,
                    encrypted=True,
                    retention_state="retained",
                    deletion_state="present",
                )
            )
            await db.commit()
    started = http.post(f"/cloud-desktops/{identifier}/start", headers={"Idempotency-Key": "start-denied"})
    assert started.status_code == 202
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-two")
    assert ("start", "i-example-owned") not in ec2.actions
    assert http.get(f"/cloud-desktops/{identifier}/operations/{started.json()['operation_id']}").json()["status"] == "unknown"
    assert ec2.volume.get("Files", {}) == {}


@pytest.mark.asyncio
async def test_lost_attachment_response_reconciles_without_second_attach(database, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "user-services" / "dev-box"))
    from controller.launch import LaunchTemplate
    from controller.worker import scan_once

    async with database() as db:
        template = await db.get(DevBoxTemplate, "t1")
        template.image_ref = "ami-example"
        await db.commit()
    http = client(database, context("alice-sub"))
    setup = create(http).json()
    ec2 = FakeEC2()
    ec2.lose_attachment = True
    launch_template = LaunchTemplate("lt-example", "1", "us-east-1", "ami-example", "r1", "small", 30, "kms-example")
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-one")
    ec2.visible = True
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-two")
    operation_url = f"/cloud-desktops/{setup['desktop_id']}/operations/{setup['operation_id']}"
    assert http.get(operation_url).json()["status"] == "unknown"
    assert ec2.actions == [("attach", "i-example-owned")]
    ec2.lose_attachment = False
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-three")
    assert http.get(operation_url).json()["status"] == "succeeded"
    assert ec2.actions == [("attach", "i-example-owned")]


@pytest.mark.asyncio
async def test_replacement_recovers_lost_detach_response_without_relaunch(database, monkeypatch):
    http, setup, ec2, launch_template, scan_once = await boot_workspace(database, monkeypatch)
    ec2.volume["Files"] = {"work.txt": "retained"}
    identifier = setup["desktop_id"]
    stopped = http.post(f"/cloud-desktops/{identifier}/stop", headers={"Idempotency-Key": "stop-for-retry"})
    assert stopped.status_code == 202
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-one")
    replaced = http.post(f"/cloud-desktops/{identifier}/replace", headers={"Idempotency-Key": "replace-after-retry"}).json()
    ec2.lose_detachment = True
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-two")
    operation_url = f"/cloud-desktops/{identifier}/operations/{replaced['operation_id']}"
    assert http.get(operation_url).json()["status"] == "unknown"
    assert len(ec2.launches) == 1
    assert ec2.actions.count(("detach", "i-example-owned")) == 1
    ec2.lose_detachment = False
    ec2.lose_response = False
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-three")
    assert http.get(operation_url).json()["status"] == "succeeded"
    assert len(ec2.launches) == 2
    assert ec2.actions.count(("detach", "i-example-owned")) == 1
    assert ec2.volume["Files"] == {"work.txt": "retained"}


@pytest.mark.asyncio
async def test_guest_requires_identity_fence_before_stop(database, monkeypatch):
    http, setup, ec2, launch_template, scan_once = await boot_workspace(database, monkeypatch)
    identifier = setup["desktop_id"]
    stopped = http.post(f"/cloud-desktops/{identifier}/stop", headers={"Idempotency-Key": "stop-guest"}).json()
    async with database() as db:
        box = await db.get(DevBox, identifier)
        box.auth_readiness = "ready"
        await db.commit()
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-one")
    assert ("stop", "i-example-owned") not in ec2.actions
    assert http.get(f"/cloud-desktops/{identifier}/operations/{stopped['operation_id']}").json()["error_class"] == "identity_fence_required"
    assert http.post(f"/cloud-desktops/{identifier}/replace", headers={"Idempotency-Key": "replace-guest"}).status_code == 409


@pytest.mark.asyncio
async def test_release_retries_partial_cleanup_without_touching_foreign_inventory(database, monkeypatch):
    http, setup, ec2, launch_template, scan_once = await boot_workspace(database, monkeypatch)
    identifier = setup["desktop_id"]
    stopped = http.post(f"/cloud-desktops/{identifier}/stop", headers={"Idempotency-Key": "stop-for-release"})
    assert stopped.status_code == 202
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-one")
    replaced = http.post(f"/cloud-desktops/{identifier}/replace", headers={"Idempotency-Key": "replace-for-release"})
    assert replaced.status_code == 202
    ec2.lose_response = False
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-two")
    ec2.instances["i-foreign"] = {"InstanceId": "i-foreign", "State": {"Name": "running"}, "Tags": []}
    ec2.foreign_disk = {"VolumeId": "vol-foreign", "State": "available"}
    assert http.post(f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "missing-choice"}).status_code == 422
    release = http.post(f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "delete-all"}, json={"workspace_retention": "delete"})
    assert release.status_code == 202
    operation_url = f"/cloud-desktops/{identifier}/operations/{release.json()['operation_id']}"
    async with database() as db:
        operation = await db.get(DevBoxOperation, release.json()["operation_id"])
        disk = await db.scalar(select(DevBoxResource))
        assert operation.retention_choice == "delete" and disk.retention_state == "delete_requested"
    ec2.lose_termination = True
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-three")
    assert http.get(operation_url).json()["status"] == "unknown"
    assert http.get(f"/cloud-desktops/{identifier}").json()["status"] != "released"
    assert ec2.actions.count(("terminate", "i-example-owned")) == 1
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-four")
    assert http.get(operation_url).json()["status"] == "succeeded"
    assert ec2.actions.count(("terminate", "i-example-owned")) == 1
    assert ec2.actions.count(("terminate", "i-example-replacement")) == 1
    assert ec2.actions.count(("delete_volume", "vol-owned-example")) == 1
    assert ec2.instances["i-foreign"]["State"]["Name"] == "running"
    assert ec2.foreign_disk["State"] == "available"
    async with database() as db:
        disk = await db.scalar(select(DevBoxResource))
        events = list(
            await db.scalars(
                select(DevBoxEvent).where(
                    DevBoxEvent.event_type.in_(
                        (
                            "instance_terminated",
                            "resource_deleted",
                            "release_verified",
                        )
                    )
                )
            )
        )
        assert disk.provider_resource_id == "vol-owned-example"
        assert disk.deletion_state == "verified_deleted" and disk.retention_state == "deleted"
        assert len(events) == 4
    assert http.get(f"/cloud-desktops/{identifier}").json()["status"] == "released"


@pytest.mark.asyncio
async def test_release_retain_keeps_owned_disk_attributed_and_reserved(database, monkeypatch):
    http, setup, ec2, launch_template, scan_once = await boot_workspace(database, monkeypatch)
    identifier = setup["desktop_id"]
    ec2.volume["Files"] = {"workspace.txt": "keep"}
    release = http.post(f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "retain-disk"}, json={"workspace_retention": "retain"})
    assert release.status_code == 202
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-one")
    operation_url = f"/cloud-desktops/{identifier}/operations/{release.json()['operation_id']}"
    assert http.get(operation_url).json()["status"] == "succeeded"
    assert ec2.volume["Files"] == {"workspace.txt": "keep"}
    assert ec2.volume["State"] == "available"
    visible = http.get(f"/cloud-desktops/{identifier}/resources")
    assert visible.status_code == 200
    assert visible.json()["items"][0]["retention_state"] == "retained"
    foreign_owner = client(database, context("bob-sub"))
    assert foreign_owner.get(f"/cloud-desktops/{identifier}/resources").status_code == 404
    assert ("delete_volume", "vol-owned-example") not in ec2.actions
    assert http.get(f"/cloud-desktops/{identifier}").json()["status"] == "released"
    assert create(http, key="new-box-with-retained-disk").status_code == 403
    async with database() as db:
        disk = await db.scalar(select(DevBoxResource))
        assert disk.retention_state == "retained" and disk.deletion_state == "present"
        assert disk.provider_resource_id == "vol-owned-example"


@pytest.mark.parametrize("failure", ("foreign_owner", "lost_response", "still_present"))
@pytest.mark.asyncio
async def test_release_never_claims_deleted_until_owned_disk_disappears(database, monkeypatch, failure):
    http, setup, ec2, launch_template, scan_once = await boot_workspace(database, monkeypatch)
    identifier = setup["desktop_id"]
    release = http.post(
        f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "delete-pending"}, json={"workspace_retention": "delete"}
    ).json()
    if failure == "foreign_owner":
        next(tag for tag in ec2.volume["Tags"] if tag["Key"] == "adp:owner-id")["Value"] = "foreign-owner"
    elif failure == "lost_response":
        ec2.lose_deletion = True
    else:
        ec2.delay_deletion = True
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-one")
    operation_url = f"/cloud-desktops/{identifier}/operations/{release['operation_id']}"
    assert http.get(operation_url).json()["status"] == "unknown"
    assert http.get(f"/cloud-desktops/{identifier}").json()["status"] != "released"
    async with database() as db:
        disk = await db.scalar(select(DevBoxResource))
        assert disk.deletion_state != "verified_deleted"
    if failure == "foreign_owner":
        assert ("delete_volume", "vol-owned-example") not in ec2.actions
    elif failure == "lost_response":
        await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-two")
        assert http.get(operation_url).json()["status"] == "succeeded"
        assert ec2.actions.count(("delete_volume", "vol-owned-example")) == 1
    else:
        ec2.delay_deletion = False
        del ec2.volume
        await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-two")
        assert http.get(operation_url).json()["status"] == "succeeded"
        assert ec2.actions.count(("delete_volume", "vol-owned-example")) == 1


@pytest.mark.asyncio
async def test_retained_snapshot_stays_attributed_without_provider_deletion(database, monkeypatch):
    http, setup, ec2, launch_template, scan_once = await boot_workspace(database, monkeypatch)
    identifier = setup["desktop_id"]
    async with database() as db:
        box = await db.get(DevBox, identifier)
        db.add(
            DevBoxResource(
                id="snapshot-inventory",
                box_id=box.id,
                user_id=box.user_id,
                org_id=box.org_id,
                deployment_id=box.deployment_id,
                machine_generation=box.machine_generation,
                resource_kind="snapshot",
                provider_resource_id="snap-example",
                retention_state="retained",
                deletion_state="present",
            )
        )
        await db.commit()
    release = http.post(
        f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "retain-snapshot"}, json={"workspace_retention": "retain"}
    )
    assert release.status_code == 202
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-one")
    assert http.get(f"/cloud-desktops/{identifier}/operations/{release.json()['operation_id']}").json()["status"] == "succeeded"
    async with database() as db:
        snapshot = await db.get(DevBoxResource, "snapshot-inventory")
        assert snapshot.provider_resource_id == "snap-example"
        assert snapshot.retention_state == "retained" and snapshot.deletion_state == "present"
    assert all(action[0] != "delete_snapshot" for action in ec2.actions)


@pytest.mark.asyncio
async def test_release_does_not_terminate_foreign_recorded_instance(database, monkeypatch):
    http, setup, ec2, launch_template, scan_once = await boot_workspace(database, monkeypatch)
    identifier = setup["desktop_id"]
    release = http.post(
        f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "foreign-machine"}, json={"workspace_retention": "delete"}
    )
    assert release.status_code == 202
    next(tag for tag in ec2.instance["Tags"] if tag["Key"] == "adp:owner-id")["Value"] = "foreign-owner"
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-one")
    result = http.get(f"/cloud-desktops/{identifier}/operations/{release.json()['operation_id']}").json()
    assert result["status"] == "unknown" and result["error_class"] == "machine_ownership_mismatch"
    assert ("terminate", "i-example-owned") not in ec2.actions
    assert ("delete_volume", "vol-owned-example") not in ec2.actions
    assert http.get(f"/cloud-desktops/{identifier}").json()["status"] != "released"


@pytest.mark.asyncio
async def test_release_choice_is_required_and_idempotent(database, monkeypatch):
    http, setup, _, _, _ = await boot_workspace(database, monkeypatch)
    identifier = setup["desktop_id"]
    url = f"/cloud-desktops/{identifier}/release"
    assert http.post(url, headers={"Idempotency-Key": "same-key"}).status_code == 422
    assert http.post(url, headers={"Idempotency-Key": "same-key"}, json={"workspace_retention": "invalid"}).status_code == 422
    accepted = http.post(url, headers={"Idempotency-Key": "same-key"}, json={"workspace_retention": "retain"})
    assert accepted.status_code == 202
    assert http.post(url, headers={"Idempotency-Key": "same-key"}, json={"workspace_retention": "retain"}).json() == accepted.json()
    assert http.post(url, headers={"Idempotency-Key": "same-key"}, json={"workspace_retention": "delete"}).status_code == 409
    async with database() as db:
        operation = await db.get(DevBoxOperation, accepted.json()["operation_id"])
        assert operation.retention_choice == "retain"


@pytest.mark.asyncio
async def test_release_remains_available_after_admissions_are_disabled(database, monkeypatch):
    http, setup, ec2, launch_template, scan_once = await boot_workspace(database, monkeypatch)
    identifier = setup["desktop_id"]
    async with database() as db:
        policy = await db.get(DevBoxPolicy, "p1")
        policy.enabled = False
        await db.commit()
    release = http.post(
        f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "disabled-release"}, json={"workspace_retention": "retain"}
    )
    assert release.status_code == 202
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-one")
    assert http.get(f"/cloud-desktops/{identifier}/operations/{release.json()['operation_id']}").json()["status"] == "succeeded"
    assert ec2.volume["State"] == "available"
    assert create(http, key="disabled-new-setup").status_code == 403


@pytest.mark.asyncio
async def test_release_blocks_guest_before_provider_cleanup(database, monkeypatch):
    http, setup, ec2, launch_template, scan_once = await boot_workspace(database, monkeypatch)
    identifier = setup["desktop_id"]
    async with database() as db:
        box = await db.get(DevBox, identifier)
        box.auth_readiness = "ready"
        await db.commit()
    release = http.post(f"/cloud-desktops/{identifier}/release", headers={"Idempotency-Key": "guest-release"}, json={"workspace_retention": "delete"})
    assert release.status_code == 202
    await scan_once(database, ec2, FakeSSM(), "test-deployment", launch_template, "worker-one")
    operation_url = f"/cloud-desktops/{identifier}/operations/{release.json()['operation_id']}"
    assert http.get(operation_url).json()["error_class"] == "identity_fence_required"
    assert ("terminate", "i-example-owned") not in ec2.actions
    assert ("delete_volume", "vol-owned-example") not in ec2.actions
    assert http.get(f"/cloud-desktops/{identifier}").json()["status"] != "released"
