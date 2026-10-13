"""Attest a pending host enrollment through owned EC2 and SSM observations."""

import asyncio
from datetime import UTC, datetime, timedelta

from botocore.exceptions import ClientError
from sqlalchemy import select

from src.cloud_desktop.host_identity import current_host
from src.shared.models.dev_box import (
    DevBox,
    DevBoxAccessSession,
    DevBoxDevice,
    DevBoxInstance,
)

from controller.launch import ownership_tags
from controller.state import owned_instance

ATTESTATION_TIMEOUT_SECONDS = 30
ATTESTATION_POLL_SECONDS = 1


async def attest_host(ec2, ssm, box, instance, device):
    try:
        observed = await asyncio.to_thread(
            owned_instance,
            ec2,
            instance.provider_instance_id,
            ownership_tags(box, box),
        )
    except ValueError:
        return False
    if observed.get("State", {}).get("Name") != "running":
        return False
    command = await asyncio.to_thread(
        ssm.send_command,
        InstanceIds=[instance.provider_instance_id],
        DocumentName="AWS-RunShellScript",
        Parameters={
            "commands": [
                "sha256sum /run/adp/dev-box-enrollment /run/adp/dev-box-public-key"
            ]
        },
        CloudWatchOutputConfig={"CloudWatchOutputEnabled": False},
    )
    try:
        async with asyncio.timeout(ATTESTATION_TIMEOUT_SECONDS):
            while True:
                try:
                    result = await asyncio.to_thread(
                        ssm.get_command_invocation,
                        CommandId=command["Command"]["CommandId"],
                        InstanceId=instance.provider_instance_id,
                    )
                except ClientError as exc:
                    if (
                        exc.response.get("Error", {}).get("Code")
                        != "InvocationDoesNotExist"
                    ):
                        raise
                else:
                    if result.get("Status") not in {"Pending", "InProgress", "Delayed"}:
                        break
                await asyncio.sleep(ATTESTATION_POLL_SECONDS)
    except TimeoutError:
        return False
    lines = result.get("StandardOutputContent", "").splitlines()
    if result.get("Status") != "Success" or lines != [
        f"{device.enrollment_digest}  /run/adp/dev-box-enrollment",
        f"{device.public_key_digest}  /run/adp/dev-box-public-key",
    ]:
        return False
    return True


async def reconcile_enrollment(session_factory, ec2, ssm, store, device_id):
    async with session_factory() as db:
        pending = await db.get(DevBoxDevice, device_id)
        if pending is None:
            return None
        box = await db.scalar(
            select(DevBox).where(DevBox.id == pending.box_id).with_for_update()
        )
        if box is None:
            return None
        device = await db.scalar(
            select(DevBoxDevice)
            .where(DevBoxDevice.id == device_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            device is None
            or device.box_id != box.id
            or device.enrollment_consumed_at
            or device.revoked_at
        ):
            return None
        now = datetime.now(UTC)
        expiry = device.enrollment_expires_at
        if (
            not expiry
            or expiry.replace(tzinfo=expiry.tzinfo or UTC) <= now
            or not device.enrollment_digest
        ):
            return None
        recorded = await db.get(DevBoxInstance, device.instance_id)
        if recorded is None or not recorded.provider_instance_id:
            return None
        instance = await current_host(
            db,
            box_id=box.id,
            generation=device.machine_generation,
            provider_instance_id=recorded.provider_instance_id,
            user_id=device.user_id,
            org_id=device.org_id,
            deployment_id=device.deployment_id,
        )
        if instance is None or instance.id != device.instance_id:
            return None
        if not await attest_host(ec2, ssm, box, instance, device):
            return None
        await db.refresh(device)
        now = datetime.now(UTC)
        expiry = device.enrollment_expires_at
        if (
            device.revoked_at
            or device.enrollment_consumed_at
            or not expiry
            or expiry.replace(tzinfo=expiry.tzinfo or UTC) <= now
            or await current_host(
                db,
                box_id=box.id,
                generation=device.machine_generation,
                provider_instance_id=recorded.provider_instance_id,
                user_id=device.user_id,
                org_id=device.org_id,
                deployment_id=device.deployment_id,
            )
            is None
        ):
            return None
        lease_expiry = int((now + timedelta(minutes=5)).timestamp())
        run_id = await asyncio.to_thread(
            store.mint,
            tenant_id=box.org_id,
            user_id=box.user_id,
            session_id=box.id,
            lease_generation=box.machine_generation,
            lease_expires_at=lease_expiry,
            target_kind="ec2-instance",
            target_ref=instance.provider_instance_id,
            deployment_id=box.deployment_id,
            now=int(now.timestamp()),
        )
        device.enrollment_consumed_at = now
        box.auth_readiness = "ready"
        db.add(
            DevBoxAccessSession(
                box_id=box.id,
                user_id=box.user_id,
                org_id=box.org_id,
                deployment_id=box.deployment_id,
                machine_generation=box.machine_generation,
                device_id=device.id,
                provider_session_ref=run_id,
                expires_at=now + timedelta(minutes=5),
            )
        )
        try:
            await db.commit()
        except Exception:
            await db.rollback()
            await asyncio.to_thread(
                store.revoke_for_lease,
                tenant_id=box.org_id,
                session_id=box.id,
                lease_generation=box.machine_generation,
                expected_run_id=run_id,
            )
            raise
        return run_id


async def renew_host_run(session_factory, ec2, ssm, store, access_session_id):
    async with session_factory() as db:
        existing = await db.get(DevBoxAccessSession, access_session_id)
        if existing is None:
            return False
        box = await db.scalar(
            select(DevBox).where(DevBox.id == existing.box_id).with_for_update()
        )
        if box is None:
            return False
        session = await db.scalar(
            select(DevBoxAccessSession)
            .where(
                DevBoxAccessSession.id == access_session_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if session is None or session.terminated_at or not session.provider_session_ref:
            return False
        now = datetime.now(UTC)
        expiry = session.expires_at.replace(tzinfo=session.expires_at.tzinfo or UTC)
        if expiry <= now or expiry > now + timedelta(seconds=90):
            return False
        device = await db.get(DevBoxDevice, session.device_id)
        if device is None or device.revoked_at or not device.enrollment_consumed_at:
            return False
        instance = await db.get(DevBoxInstance, device.instance_id)
        if instance is None or not instance.provider_instance_id:
            return False
        current = await current_host(
            db,
            box_id=box.id,
            generation=session.machine_generation,
            provider_instance_id=instance.provider_instance_id,
            user_id=box.user_id,
            org_id=box.org_id,
            deployment_id=box.deployment_id,
            run_id=session.provider_session_ref,
        )
        if (
            current is None
            or current.id != device.instance_id
            or not await attest_host(ec2, ssm, box, current, device)
        ):
            return False
        now = datetime.now(UTC)
        if (
            expiry <= now
            or await current_host(
                db,
                box_id=box.id,
                generation=session.machine_generation,
                provider_instance_id=instance.provider_instance_id,
                user_id=box.user_id,
                org_id=box.org_id,
                deployment_id=box.deployment_id,
                run_id=session.provider_session_ref,
            )
            is None
        ):
            return False
        new_expiry = now + timedelta(minutes=5)
        await asyncio.to_thread(
            store.renew_for_lease,
            tenant_id=box.org_id,
            user_id=box.user_id,
            session_id=box.id,
            lease_generation=box.machine_generation,
            target_ref=current.provider_instance_id,
            run_id=session.provider_session_ref,
            lease_expires_at=int(new_expiry.timestamp()),
            now=int(now.timestamp()),
        )
        session.expires_at = new_expiry
        await db.commit()
        return True
