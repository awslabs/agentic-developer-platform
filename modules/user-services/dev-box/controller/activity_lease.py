"""Durable, budgeted renewal of the same owner-approved host; never mint a new run."""

import asyncio
import hashlib
import json
import logging
import shlex
from datetime import UTC, datetime, timedelta

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from sqlalchemy import select

from src.agentauth.chat_crew_run import CrewRunConflictError
from src.cloud_desktop.capacity import check_capacity
from src.cloud_desktop.host_identity import current_host
from src.cloud_desktop.lease_capacity import utc
from src.cloud_desktop.policy import policy_for_update
from src.shared.models.base import new_uuid
from src.shared.models.dev_box import DevBox, DevBoxAccessSession, DevBoxInstance, DevBoxOperation, DevBoxPolicy

from controller.state import owned_instance
from controller.usage import tags_for

logger = logging.getLogger(__name__)


def inactivity_deadline(box, policy):
    latest = max(utc(box.last_activity_at or box.created_at), utc(box.assistant_activity_at or box.created_at))
    return latest + timedelta(minutes=policy.idle_stop_minutes)


async def binding(db, box, now):
    if (box is None or box.status != "running" or box.desired_state != "running" or box.observed_state != "running"
            or box.auth_readiness != "ready" or not box.lease_expires_at or utc(box.lease_expires_at) <= now):
        return None
    if await db.scalar(select(DevBoxOperation.id).where(
        DevBoxOperation.box_id == box.id, DevBoxOperation.status.in_(("pending", "unknown")),
    )):
        return None
    instance = await db.scalar(select(DevBoxInstance).where(
        DevBoxInstance.box_id == box.id, DevBoxInstance.machine_generation == box.machine_generation,
        DevBoxInstance.observed_state == "running", DevBoxInstance.readiness_class == "crew_ready",
    ))
    access = await db.scalar(select(DevBoxAccessSession).where(
        DevBoxAccessSession.box_id == box.id, DevBoxAccessSession.machine_generation == box.machine_generation,
        DevBoxAccessSession.user_id == box.user_id, DevBoxAccessSession.org_id == box.org_id,
        DevBoxAccessSession.deployment_id == box.deployment_id, DevBoxAccessSession.terminated_at.is_(None),
        DevBoxAccessSession.expires_at > now,
    ))
    if instance is None or access is None or not access.provider_session_ref:
        return None
    if await current_host(db, box_id=box.id, generation=box.machine_generation,
                          provider_instance_id=instance.provider_instance_id, user_id=box.user_id,
                          org_id=box.org_id, deployment_id=box.deployment_id, run_id=access.provider_session_ref) is None:
        return None
    return instance, access


def matches(box, instance, access, intent):
    return (box.lease_renewal == intent and intent.get("state") == "pending"
            and intent.get("generation") == box.machine_generation
            and intent.get("instance_ref") == instance.provider_instance_id
            and intent.get("run_id") == access.provider_session_ref
            and intent.get("from") == int(utc(box.lease_expires_at).timestamp()))


def intent_allowed(policy, box, intent, now):
    return (policy.lease_mode == "inactivity" and policy.idle_stop_minutes
            and inactivity_deadline(box, policy) > now
            and intent["expires_at"] <= int(inactivity_deadline(box, policy).timestamp())
            and intent["expires_at"] - intent["prepared_at"] <= min(policy.max_lease_minutes, 1440) * 60)


async def renew_activity_lease(session_factory, ec2, ssm, store, box_id, *, now=None):
    fixed_now = now
    def clock():
        return fixed_now or datetime.now(UTC)
    now = clock()
    if store is None or ssm is None:
        return False
    # Read scope first, then use exactly the deployment -> policy -> box lock order
    # used by new admissions. No SSM wait happens while holding these locks.
    async with session_factory() as db:
        scope = await db.get(DevBox, box_id)
        if scope is None:
            return False
        org, deployment = scope.org_id, scope.deployment_id
    async with session_factory() as db:
        try:
            policy = await policy_for_update(db, org, deployment)
        except HTTPException:
            return False
        box = await db.scalar(select(DevBox).where(DevBox.id == box_id).with_for_update())
        if policy.lease_mode != "inactivity" or box is None or inactivity_deadline(box, policy) <= now:
            return False
        live = await binding(db, box, now)
        if live is None:
            return False
        instance, access = live
        intent = box.lease_renewal
        if not intent or intent.get("state") != "pending":
            window = timedelta(minutes=min(policy.max_lease_minutes, 1440))
            if utc(box.lease_expires_at) - now > window / 2:
                return False
            expiry = min(now + window, inactivity_deadline(box, policy)).replace(microsecond=0)
            if expiry <= utc(box.lease_expires_at):
                return False
            try:
                await check_capacity(db, policy, deployment, new_box=False, admitted=True,
                                     box_id=box.id, lease_expiry=expiry, now=now)
            except HTTPException as error:
                detail = error.detail if isinstance(error.detail, str) else error.detail.get("code", "capacity_reached")
                box.lease_renewal = {"state": "refused", "expires_at": 0, "reason": str(detail)[:160]}
                await db.commit()
                return False
            intent = {"id": new_uuid(), "state": "pending", "box_id": box.id, "tenant_id": box.org_id,
                      "user_id": box.user_id, "instance_ref": instance.provider_instance_id,
                      "run_id": access.provider_session_ref, "generation": box.machine_generation,
                      "from": int(utc(box.lease_expires_at).timestamp()), "expires_at": int(expiry.timestamp()),
                      "prepared_at": int(now.timestamp()), "window_seconds": int(window.total_seconds())}
            box.lease_renewal = intent
            await db.commit()  # Reserve BEFORE any external capability can be extended.
        elif not matches(box, instance, access, intent):
            return False
        else:
            try:
                await check_capacity(db, policy, deployment, new_box=False, admitted=True, box_id=box.id,
                                     lease_expiry=datetime.fromtimestamp(intent["expires_at"], UTC), now=now)
            except HTTPException:
                return False  # Keep the already committed reservation until it expires/fences.

    # Each attempt re-observes the same owned instance, including resumed commands.
    try:
        observed = await asyncio.to_thread(owned_instance, ec2, intent["instance_ref"], tags_for(box, box.machine_generation))
        if observed.get("State", {}).get("Name") != "running":
            return False
    except (ValueError, BotoCoreError, ClientError):
        return False
    command_id = intent.get("command_id")
    if not command_id:
        async with session_factory() as db:
            now = clock()
            try:
                policy = await policy_for_update(db, org, deployment)
            except HTTPException:
                return False
            box = await db.scalar(select(DevBox).where(DevBox.id == box_id).with_for_update())
            live = await binding(db, box, now)
            if live is None or not matches(box, *live, intent) or not intent_allowed(policy, box, intent, now):
                return False
            command = shlex.join(["python3", "-I", "/opt/adp/crew/renew_crew_lease.py", "--renewal-json", json.dumps(intent)])
            try:
                response = await asyncio.to_thread(ssm.send_command, InstanceIds=[intent["instance_ref"]],
                                                  DocumentName="AWS-RunShellScript", TimeoutSeconds=60,
                                                  Parameters={"commands": [command]}, Comment="ADP lease " + intent["id"])
            except (BotoCoreError, ClientError):
                return False  # A replay can only apply the same idempotent root receipt.
            box.lease_renewal = {**intent, "command_id": response["Command"]["CommandId"]}
            await db.commit()
        return False
    try:
        result = await asyncio.to_thread(ssm.get_command_invocation, CommandId=command_id, InstanceId=intent["instance_ref"])
    except (BotoCoreError, ClientError):
        return False
    if result.get("Status") != "Success":
        return False
    expected = {"renewal_id": intent["id"], "run_id_sha256": hashlib.sha256(intent["run_id"].encode()).hexdigest(),
                "generation": intent["generation"], "expires_at": intent["expires_at"]}
    try:
        if json.loads(result.get("StandardOutputContent", "")) != expected:
            return False
    except ValueError:
        return False
    async with session_factory() as db:
        now = clock()
        try:
            policy = await policy_for_update(db, org, deployment)
        except HTTPException:
            return False
        box = await db.scalar(select(DevBox).where(DevBox.id == box_id).with_for_update())
        live = await binding(db, box, now)
        if live is None or not matches(box, *live, intent) or not intent_allowed(policy, box, intent, now):
            return False
        instance, access = live
        try:
            await check_capacity(db, policy, deployment, new_box=False, admitted=True, box_id=box.id,
                                 lease_expiry=datetime.fromtimestamp(intent["expires_at"], UTC), now=now)
        except HTTPException:
            return False
        try:
            await asyncio.to_thread(store.renew_for_lease, tenant_id=box.org_id, user_id=box.user_id,
                                    session_id=box.id, lease_generation=box.machine_generation,
                                    target_ref=instance.provider_instance_id, run_id=access.provider_session_ref,
                                    lease_expires_at=intent["expires_at"], deployment_id=box.deployment_id, now=int(now.timestamp()))
        except (CrewRunConflictError, BotoCoreError, ClientError):
            return False
        expiry = datetime.fromtimestamp(intent["expires_at"], UTC)
        access.expires_at = expiry
        box.lease_expires_at = expiry
        box.lease_renewal = None
        await db.commit()
        return True


async def renew_activity_leases(session_factory, ec2, ssm, store, deployment):
    async with session_factory() as db:
        ids = list((await db.scalars(select(DevBox.id).join(DevBoxPolicy, (
            (DevBoxPolicy.org_id == DevBox.org_id) & (DevBoxPolicy.deployment_id == DevBox.deployment_id)
        )).where(DevBox.deployment_id == deployment, DevBox.status == "running", DevBox.desired_state == "running",
                 DevBoxPolicy.lease_mode == "inactivity", DevBoxPolicy.enabled.is_(True)))).all())
    for box_id in ids:
        try:
            await renew_activity_lease(session_factory, ec2, ssm, store, box_id)
        except Exception:
            logger.exception("Dev Box lease renewal incomplete: box=%s", box_id)
