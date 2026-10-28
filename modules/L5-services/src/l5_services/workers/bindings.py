"""Consume setup envelopes without trusting queue data as provider authority."""

from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import or_, select, update

from l5_services.api.bindings import BindingStore
from l5_services.models.setup import SetupIntent, SetupWork


async def execute_setup_work(sessions, envelope, authorize, *, now=None):
    now = now or datetime.now(UTC)
    if (not isinstance(envelope, dict) or set(envelope) != {"schema_version", "work_id", "generation"}
            or envelope["schema_version"] != "1.0" or not isinstance(envelope["work_id"], str)
            or not isinstance(envelope["generation"], int)):
        return False
    async with sessions() as session:
        work = await session.scalar(select(SetupWork).where(SetupWork.work_id == envelope["work_id"]))
        if work is None or work.generation != envelope["generation"]:
            return False
        claimed = await session.execute(update(SetupWork).where(
            SetupWork.tenant_id == work.tenant_id, SetupWork.work_id == work.work_id,
            SetupWork.generation == envelope["generation"],
            SetupWork.completed_at.is_(None), SetupWork.blocked_at.is_(None),
            or_(SetupWork.lease_until.is_(None), SetupWork.lease_until <= now),
        ).values(lease_until=now + timedelta(minutes=5)),
            execution_options={"synchronize_session": False})
        await session.commit()
        if claimed.rowcount != 1:
            return False
        intent = await session.get(SetupIntent, (work.tenant_id, work.operation_id))
        store = BindingStore(session, intent.tenant_id, intent.product_id, intent.project_id, intent.service_id)
        await store.operation(intent.operation_id)
        if intent.service_id == "finops":
            operation = await store.operation(intent.operation_id)
            operation.state = "blocked"
            operation.gaps = ["native_unqualified"]
            work.blocked_at = now
            work.last_error = "native_unqualified"
            await session.commit()
            return False
        try:
            verified, provider = await authorize(intent)
        except HTTPException as error:
            if error.status_code in {401, 403, 404, 409, 410}:
                work.blocked_at = now
                work.last_error = "setup_authority_denied"
                await session.commit()
                return False
            raise
        if intent.request["action"] == "create":
            await store.finish_create(intent.operation_id, verified, provider)
        elif intent.request["action"] == "link":
            try:
                result = await store.finish_link(intent.operation_id, verified, provider)
            except HTTPException as error:
                if intent.service_id != "well_architected" or error.status_code != 404:
                    raise
                operation = await store.operation(intent.operation_id)
                if operation.state != "blocked":
                    operation.state = "blocked"
                    operation.gaps = ["native_profile_claim_denied"]
                    operation.revision += 1
                work.blocked_at = now
                work.last_error = operation.gaps[0]
                await session.commit()
                return False
            if intent.service_id == "well_architected" and result.state == "blocked":
                work.blocked_at = now
                work.last_error = result.gaps[0]
                await session.commit()
                return False
        else:
            try:
                await store.finish_control(intent.operation_id, verified, provider)
            except HTTPException as error:
                if error.status_code != 409:
                    raise
                work.blocked_at = now
                work.last_error = "stale_binding_generation"
                await session.commit()
                return False
        return True
