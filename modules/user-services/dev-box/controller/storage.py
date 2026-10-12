"""Create and reattach one attributed workspace disk across machine generations."""

import asyncio
import hashlib

from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import select
from src.shared.models.base import new_uuid
from src.shared.models.dev_box import DevBoxInstance, DevBoxOperation, DevBoxResource

from controller.fencing import current, maintained_lease, require_access_fenced


def disk_token(box_id):
    return hashlib.sha256(f"dev-box-workspace:{box_id}".encode()).hexdigest()


def volume_tags(box, resource):
    return {
        "adp:component": "dev-box", "adp:deployment-id": box.deployment_id,
        "adp:owner-id": box.user_id, "adp:box-id": box.id,
        "adp:generation": str(resource.machine_generation),
        "adp:workspace": "persistent",
    }


def observed_volume(ec2, box, resource, zone, kms_key):
    tags = volume_tags(box, resource)
    filters = [{"Name": f"tag:{key}", "Values": [value]} for key, value in tags.items()]
    if resource.provider_resource_id.startswith("vol-"):
        response = ec2.describe_volumes(VolumeIds=[resource.provider_resource_id])
    else:
        response = ec2.describe_volumes(Filters=filters)
    volumes = response.get("Volumes", [])
    if len(volumes) > 1:
        raise ValueError("Multiple workspace volumes match one logical box")
    if not volumes:
        return None
    volume = volumes[0]
    actual = {tag["Key"]: tag["Value"] for tag in volume.get("Tags", [])}
    if (any(actual.get(key) != value for key, value in tags.items())
            or not volume.get("Encrypted") or volume.get("KmsKeyId") != kms_key
            or volume.get("Size") != resource.size_gb or volume.get("AvailabilityZone") != zone
            or (resource.provider_resource_id.startswith("vol-") and volume.get("VolumeId") != resource.provider_resource_id)):
        raise ValueError("Workspace disk ownership or encryption does not match intent")
    return volume


async def workspace(session_factory, ec2, operation_id, worker_id, lease_generation, instance, launch_template, *, allow_create=True):
    if launch_template.disk_gb is None:
        return None if allow_create else "workspace_policy_missing"
    if not launch_template.kms_key_arn or not instance.get("Placement", {}).get("AvailabilityZone"):
        return "workspace_policy_missing"
    async with session_factory() as db:
        operation, box, error = await current(db, operation_id, worker_id, lease_generation)
        if error:
            await db.rollback()
            return error
        resources = list(await db.scalars(select(DevBoxResource).where(
            DevBoxResource.box_id == box.id, DevBoxResource.resource_kind == "workspace_disk",
        ).limit(2).with_for_update()))
        if len(resources) > 1:
            await db.rollback()
            return "workspace_inventory_ambiguous"
        resource = resources[0] if resources else None
        if resource is None:
            if not allow_create:
                await db.rollback()
                return "workspace_missing"
            resource = DevBoxResource(
                id=new_uuid(), box_id=box.id, user_id=box.user_id, org_id=box.org_id,
                deployment_id=box.deployment_id, machine_generation=box.machine_generation,
                resource_kind="workspace_disk", provider_resource_id=f"intent:{disk_token(box.id)}",
                size_gb=launch_template.disk_gb, encrypted=True, retention_state="retained", deletion_state="unknown",
            )
            db.add(resource)
        if resource.size_gb != launch_template.disk_gb or resource.encrypted is not True or resource.retention_state != "retained":
            await db.rollback()
            return "workspace_policy_mismatch"
        first_attachment = operation.progress != "attachment_intent"
        if operation.progress not in ("attachment_intent", "volume_intent"):
            operation.progress = "volume_intent"
        await db.commit()

    zone = instance["Placement"]["AvailabilityZone"]
    try:
        volume = await asyncio.to_thread(observed_volume, ec2, box, resource, zone, launch_template.kms_key_arn)
        if volume is None and allow_create:
            tag_list = [{"Key": key, "Value": value} for key, value in volume_tags(box, resource).items()]
            async with maintained_lease(session_factory, operation_id, worker_id, lease_generation):
                await asyncio.to_thread(
                    ec2.create_volume, AvailabilityZone=zone, Size=resource.size_gb, Encrypted=True,
                    KmsKeyId=launch_template.kms_key_arn, ClientToken=disk_token(box.id),
                    TagSpecifications=[{"ResourceType": "volume", "Tags": tag_list}],
                )
            volume = await asyncio.to_thread(observed_volume, ec2, box, resource, zone, launch_template.kms_key_arn)
        if volume is None:
            return "workspace_not_observed"
        async with session_factory() as db:
            _, _, error = await current(db, operation_id, worker_id, lease_generation)
            if error:
                await db.rollback()
                return error
            recorded = await db.get(DevBoxResource, resource.id)
            recorded.provider_resource_id = volume["VolumeId"]
            recorded.deletion_state = "present"
            await db.commit()
        attachments = volume.get("Attachments", [])
        if len(attachments) == 1 and attachments[0].get("InstanceId") == instance["InstanceId"] and attachments[0].get("State") == "attached":
            return None
        if attachments or volume.get("State") != "available":
            return "workspace_attached_elsewhere"
        if not first_attachment:
            return "attachment_not_observed"
        async with session_factory() as db:
            _, _, error = await current(db, operation_id, worker_id, lease_generation)
            if error:
                await db.rollback()
                return error
            operation = await db.get(DevBoxOperation, operation_id)
            operation.progress = "attachment_intent"
            await db.commit()
        async with maintained_lease(session_factory, operation_id, worker_id, lease_generation):
            await asyncio.to_thread(ec2.attach_volume, VolumeId=volume["VolumeId"], InstanceId=instance["InstanceId"], Device="/dev/xvdf")
        volume = await asyncio.to_thread(observed_volume, ec2, box, resource, zone, launch_template.kms_key_arn)
        if volume and len(volume.get("Attachments", [])) == 1 and volume["Attachments"][0].get("InstanceId") == instance["InstanceId"] and volume["Attachments"][0].get("State") == "attached":
            return None
        return "attachment_not_observed"
    except ValueError:
        return "workspace_ownership_mismatch"
    except (OSError, BotoCoreError, ClientError):
        return "workspace_provider_unknown"


async def prepare_replacement(session_factory, ec2, operation_id, worker_id, lease_generation, launch_template, *, fence=None):
    async with session_factory() as db:
        operation, box, error = await current(db, operation_id, worker_id, lease_generation)
        if error:
            await db.rollback()
            return error

        previous = await db.scalar(select(DevBoxInstance).where(
            DevBoxInstance.box_id == box.id, DevBoxInstance.machine_generation == box.machine_generation - 1,
        ))
        disks = list(await db.scalars(select(DevBoxResource).where(
            DevBoxResource.box_id == box.id, DevBoxResource.resource_kind == "workspace_disk",
        ).limit(2)))
        if len(disks) > 1:
            await db.rollback()
            return "workspace_inventory_ambiguous"
        disk = disks[0] if disks else None
        if (not previous or not previous.provider_instance_id or previous.observed_state != "stopped"
                or disk is None or disk.encrypted is not True or disk.retention_state != "retained"):
            await db.rollback()
            return "replacement_not_stopped_or_missing_workspace"
        error = await require_access_fenced(box, "replace", fence)
        if error:
            await db.rollback()
            return error
        first_detach = operation.progress != "detach_intent"
        await db.commit()
    if launch_template.disk_gb is None or not launch_template.kms_key_arn or not previous.availability_zone:
        return "workspace_policy_missing"
    try:
        response = await asyncio.to_thread(ec2.describe_instances, InstanceIds=[previous.provider_instance_id])
        instances = [item for group in response.get("Reservations", []) for item in group.get("Instances", [])]
        old_tags = {"adp:component": "dev-box", "adp:deployment-id": box.deployment_id,
                    "adp:owner-id": box.user_id, "adp:box-id": box.id,
                    "adp:generation": str(previous.machine_generation)}
        if len(instances) != 1 or instances[0].get("InstanceId") != previous.provider_instance_id or instances[0]["State"]["Name"] != "stopped":
            return "replacement_old_instance_unverified"
        actual_tags = {item["Key"]: item["Value"] for item in instances[0].get("Tags", [])}
        if any(actual_tags.get(key) != value for key, value in old_tags.items()):
            return "replacement_old_instance_unverified"
        volume = await asyncio.to_thread(observed_volume, ec2, box, disk, previous.availability_zone, launch_template.kms_key_arn)
        if volume is None:
            return "workspace_not_observed"
        attachments = volume.get("Attachments", [])
        if not attachments and volume.get("State") == "available":
            async with session_factory() as db:
                operation, _, error = await current(db, operation_id, worker_id, lease_generation)
                if error:
                    await db.rollback()
                    return error
                operation.progress = "admitted"
                await db.commit()
            return None
        if len(attachments) != 1 or attachments[0].get("InstanceId") != previous.provider_instance_id:
            return "workspace_attached_elsewhere"
        if not first_detach:
            return "detach_not_observed"
        async with session_factory() as db:
            operation, _, error = await current(db, operation_id, worker_id, lease_generation)
            if error:
                await db.rollback()
                return error
            operation.progress = "detach_intent"
            await db.commit()
        async with maintained_lease(session_factory, operation_id, worker_id, lease_generation):
            await asyncio.to_thread(ec2.detach_volume, VolumeId=volume["VolumeId"], InstanceId=previous.provider_instance_id)
        return await prepare_replacement(session_factory, ec2, operation_id, worker_id, lease_generation, launch_template, fence=fence)
    except ValueError:
        return "workspace_ownership_mismatch"
    except (OSError, BotoCoreError, ClientError):
        return "workspace_provider_unknown"
