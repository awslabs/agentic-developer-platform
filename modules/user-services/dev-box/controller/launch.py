"""Reconcile admitted setup operations without replaying an uncertain launch."""

import asyncio
import ipaddress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import or_, select, update
from src.shared.models.base import new_uuid
from src.shared.models.dev_box import (
    DevBoxInstance,
    DevBoxOperation,
    DevBoxTemplate,
)

from controller.fencing import current as current_operation
from controller.fencing import finish, maintained_lease
from controller.storage import prepare_replacement, workspace


@dataclass(frozen=True)
class LaunchTemplate:
    template_id: str
    version: str
    region: str
    image_id: str | None = None
    revision: str | None = None
    instance_size: str | None = None
    disk_gb: int | None = None
    kms_key_arn: str | None = None
    profile_revision: str | None = None
    source_revision: str | None = None
    gateway_execute_arn: str | None = None
    crew_model_id: str | None = None
    account_id: str | None = None


def ownership_tags(box, operation):
    return {
        "adp:component": "dev-box",
        "adp:deployment-id": box.deployment_id,
        "adp:owner-id": box.user_id,
        "adp:box-id": box.id,
        "adp:generation": str(operation.machine_generation),
    }


def private_host_address(observed):
    try:
        address = ipaddress.IPv4Address(observed.get("PrivateIpAddress"))
    except (ipaddress.AddressValueError, TypeError):
        return None
    if any(address in network for network in (
        ipaddress.IPv4Network("10.0.0.0/8"),
        ipaddress.IPv4Network("172.16.0.0/12"),
        ipaddress.IPv4Network("192.168.0.0/16"),
    )):
        return str(address)
    return None


def inventory(ec2, operation, tags):
    filters = [{"Name": "client-token", "Values": [operation.provider_token]}]
    filters.extend({"Name": f"tag:{key}", "Values": [value]} for key, value in tags.items())
    response = ec2.describe_instances(Filters=filters)
    instances = [instance for reservation in response.get("Reservations", []) for instance in reservation.get("Instances", [])]
    for instance in instances:
        actual = {tag["Key"]: tag["Value"] for tag in instance.get("Tags", [])}
        if any(actual.get(key) != value for key, value in tags.items()) or instance.get("ClientToken") != operation.provider_token:
            raise ValueError("Provider inventory does not match launch intent")
    if len(instances) > 1:
        raise ValueError("Multiple instances match one launch intent")
    return instances[0] if instances else None


async def reconcile_setup(session_factory, ec2, operation_id, worker_id, launch_template, *, ssm=None, lease_seconds=60):
    """Return false if another worker owns the lease; never relaunch after an uncertain send."""
    now = datetime.now(UTC)
    async with session_factory() as db:
        claimed = await db.scalar(
            update(DevBoxOperation)
            .where(
                DevBoxOperation.id == operation_id,
                DevBoxOperation.action.in_(("setup", "replace")),
                DevBoxOperation.status.in_(("pending", "unknown")),
                or_(DevBoxOperation.lease_expires_at.is_(None), DevBoxOperation.lease_expires_at <= now),
            )
            .values(lease_owner=worker_id, lease_expires_at=now + timedelta(seconds=lease_seconds), retries=DevBoxOperation.retries + 1)
            .returning(DevBoxOperation.retries)
        )
        if claimed is None:
            await db.rollback()
            return False
        operation, box, eligibility = await current_operation(db, operation_id, worker_id, claimed)
        if eligibility:
            finish(operation, eligibility)
            await db.commit()
            return True
        template = await db.get(DevBoxTemplate, box.template_id)
        if (box.machine_generation != operation.machine_generation or box.desired_state != "running" or not template.approved
                or (launch_template.image_id is not None and template.image_ref != launch_template.image_id)
                or (launch_template.revision is not None and box.template_revision != launch_template.revision)
                or (launch_template.instance_size is not None and template.instance_size != launch_template.instance_size)
                or (launch_template.disk_gb is not None and template.disk_gb != launch_template.disk_gb)):
            operation.status = "unknown"
            operation.error_class = "invalid_launch_intent"
            operation.lease_owner = None
            operation.lease_expires_at = None
            await db.commit()
            return True
        if operation.action == "replace":
            await db.commit()
            replacement_error = await prepare_replacement(session_factory, ec2, operation_id, worker_id, claimed, launch_template)
            db.expire_all()
            operation, box, eligibility = await current_operation(db, operation_id, worker_id, claimed)
            if operation is None:
                await db.rollback()
                return False
            if replacement_error or eligibility:
                finish(operation, replacement_error or eligibility)
                await db.commit()
                return True
        instance = await db.scalar(
            select(DevBoxInstance).where(DevBoxInstance.box_id == box.id, DevBoxInstance.machine_generation == operation.machine_generation)
        )
        first_attempt = operation.progress == "admitted" and instance is None
        if instance is None:
            instance = DevBoxInstance(
                id=new_uuid(), box_id=box.id, user_id=box.user_id, org_id=box.org_id, deployment_id=box.deployment_id,
                machine_generation=operation.machine_generation, template_revision=box.template_revision,
                image_ref=template.image_ref, instance_size=template.instance_size, region=launch_template.region,
                provider_account_ref=launch_template.account_id,
                observed_state="unknown",
            )
            db.add(instance)
        if operation.progress == "admitted":
            operation.progress = "launch_intent"
        if not operation.provider_request_ref:
            operation.provider_request_ref = f"launch:{operation.provider_token}"
        await db.commit()

    tags = ownership_tags(box, operation)
    error = None
    observed = None
    try:
        observed = await asyncio.to_thread(inventory, ec2, operation, tags)
        if observed is None and first_attempt:
            async with session_factory() as db:
                _, _, eligibility = await current_operation(db, operation_id, worker_id, claimed)
                await db.rollback()
            if eligibility:
                raise ValueError("Launch admission changed before provider call")
            tag_list = [{"Key": key, "Value": value} for key, value in tags.items()]
            async with maintained_lease(session_factory, operation_id, worker_id, claimed, lease_seconds):
                await asyncio.to_thread(
                    ec2.run_instances,
                    ClientToken=operation.provider_token,
                    LaunchTemplate={"LaunchTemplateId": launch_template.template_id, "Version": launch_template.version},
                    MinCount=1, MaxCount=1,
                    TagSpecifications=[{"ResourceType": kind, "Tags": tag_list} for kind in ("instance", "volume")],
                )
            observed = await asyncio.to_thread(inventory, ec2, operation, tags)
    except ValueError:
        error = "ambiguous_inventory"
    except (OSError, BotoCoreError, ClientError):
        error = "provider_unknown"

    if observed and observed["State"]["Name"] == "running" and not error:
        error = await workspace(session_factory, ec2, operation_id, worker_id, claimed, observed, launch_template)

    ssm_online = False
    if observed and observed["State"]["Name"] == "running" and ssm is not None:
        try:
            response = await asyncio.to_thread(
                ssm.describe_instance_information, Filters=[{"Key": "InstanceIds", "Values": [observed["InstanceId"]]}]
            )
            ssm_online = any(
                item["InstanceId"] == observed["InstanceId"] and item["PingStatus"] == "Online"
                for item in response.get("InstanceInformationList", [])
            )
        except (OSError, BotoCoreError, ClientError):
            pass

    async with session_factory() as db:
        current, current_box, eligibility = await current_operation(db, operation_id, worker_id, claimed)
        if current is None:
            await db.rollback()
            return False
        if eligibility:
            observed = None
            error = eligibility
        current_instance = await db.scalar(
            select(DevBoxInstance).where(DevBoxInstance.box_id == current.box_id, DevBoxInstance.machine_generation == current.machine_generation)
        )
        if observed and not eligibility:
            current_instance.provider_instance_id = observed["InstanceId"]
            current_instance.provider_account_ref = launch_template.account_id
            current_instance.availability_zone = observed.get("Placement", {}).get("AvailabilityZone")
            current_instance.private_address = private_host_address(observed)
            current_instance.observed_state = observed["State"]["Name"]
            current.provider_request_ref = observed["InstanceId"]
            if not error:
                current.progress = "instance_observed"
            current_box.observed_state = current_instance.observed_state
            if current_instance.observed_state == "running":
                if not error:
                    current.status = "succeeded"
                    current_box.status = "running"
                current_instance.readiness_class = "machine_ssm_online" if ssm_online else "machine_running"
        if error or not observed:
            current.status = "unknown"
            current.error_class = error or "launch_not_observed"
        current.lease_owner = None
        current.lease_expires_at = None
        await db.commit()
    return True
