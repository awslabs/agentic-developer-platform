"""Account supervision to the delivery allowance using verified Task receipts."""

from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy import func, select
from starlette.concurrency import run_in_threadpool

from .models import OrchestrationFlow
from .supervisor_models import SupervisorCheck


async def settled_cost(db, *, org_id, flow_slug):
    return Decimal(
        str(
            await db.scalar(
                select(func.coalesce(func.sum(SupervisorCheck.charged_usd), 0))
                .join(
                    OrchestrationFlow,
                    OrchestrationFlow.id == SupervisorCheck.flow_id,
                )
                .where(
                    SupervisorCheck.org_id == org_id,
                    OrchestrationFlow.org_id == org_id,
                    OrchestrationFlow.slug == flow_slug,
                    SupervisorCheck.cost_settled.is_(True),
                )
            )
        )
    )


async def settle_checks(db, flow):
    from src.agentauth.task_admission_routes import get_admission
    from src.agentauth.task_budget_settlement import settle_task_admission

    from .flow_budget import flow_reservation_target, get_flow_reservations
    from .policy_admission import load_in_force_policy

    admission = await load_in_force_policy(db, org_id=flow.org_id, flow_id=flow.id)
    if admission.policy is None:
        return
    rows = list(
        await db.scalars(
            select(SupervisorCheck)
            .where(
                SupervisorCheck.org_id == flow.org_id,
                SupervisorCheck.flow_id == flow.id,
                SupervisorCheck.completed_at.is_not(None),
                SupervisorCheck.reservation_released.is_(False),
            )
            .order_by(SupervisorCheck.created_at.asc())
            .limit(100)
        )
    )
    repository = get_admission().repository
    for check in rows:
        if not check.cost_settled:
            if check.task_id is None and check.status == "cancelled":
                check.charged_usd, check.cost_settled = Decimal(0), True
            elif check.task_id:
                task = await run_in_threadpool(repository.read_task, check.task_id)
                if not task or task.get("scope") != {"tenant": flow.org_id, "canonical_principal": "human:" + check.owner_id}:
                    continue

                class Capture:
                    amount = None

                    async def settle_admission(self, receipt, *, actual_usd):
                        self.amount = Decimal(actual_usd)

                capture = Capture()
                identity = SimpleNamespace(
                    task_id=check.task_id,
                    invocation_id=task["invocation_id"],
                    generation=int(task["generation"]),
                    runtime_attempt_id=task.get("runtime_attempt_id"),
                )
                if not await settle_task_admission(repository, identity, budget=capture):
                    continue
                if capture.amount is None or not capture.amount.is_finite() or capture.amount < 0:
                    continue
                check.charged_usd, check.cost_settled = capture.amount, True
            if not check.cost_settled:
                continue
        # Persist accounted spend before releasing its upper-bound reservation.
        # Repetition repairs a lost Redis ACK without dropping accounted dollars.
        await db.commit()
        target = flow_reservation_target(org_id=flow.org_id, flow_id=flow.id, policy=admission.policy, settled_usd=Decimal(0))
        await get_flow_reservations().reconcile("supervisor:" + check.id, Decimal(0), [target], require_ack=True)

        check.reservation_released = True
        await db.commit()
