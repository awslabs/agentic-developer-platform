"""Resume opt-in post-verdict issue completion after the engine commits."""

import json
import logging
import time

from sqlalchemy import and_, case, or_, select

from .devlake_completion_service import ClosureWrite, close_one, preview
from .evaluation_issue_provider import EvaluationIssueProvider
from .models import OrchestrationAcceptedPlan, OrchestrationCompletionCursor, OrchestrationDecision, OrchestrationFlow, OrchestrationNode
from .repository_evaluation import _ProviderBudget
from .repository_evaluation_diagnostics import ACTOR
from .repository_evaluation_provider import RepositoryEvidenceProvider

logger = logging.getLogger(__name__)
MAX_PLANS = 2
PLAN_TIMEOUT_SECONDS = 10


class _BoundedProvider:
    def __init__(self, provider, deadline):
        self.provider = provider
        self.deadline = deadline

    async def _call(self, method, *args, **kwargs):
        async with _ProviderBudget(seconds=max(0, self.deadline - time.monotonic())):
            return await getattr(self.provider, method)(*args, **kwargs)

    async def request(self, *args, **kwargs):
        return await self._call("request", *args, **kwargs)

    async def credentials(self, *args, **kwargs):
        return await self._call("credentials", *args, **kwargs)

    async def repository(self, *args, **kwargs):
        return await self._call("repository", *args, **kwargs)


async def run_completion_pass(factory):
    completed = 0
    errors = 0
    async with factory() as discovery:
        cursor = await discovery.get(OrchestrationCompletionCursor, 1, with_for_update=True)
        if cursor is None:
            raise ValueError("post-verdict completion cursor migration is required")
        after_cursor = (
            or_(
                OrchestrationAcceptedPlan.created_at > cursor.plan_created_at,
                and_(OrchestrationAcceptedPlan.created_at == cursor.plan_created_at, OrchestrationAcceptedPlan.id > cursor.plan_id),
            )
            if cursor.plan_created_at is not None and cursor.plan_id is not None
            else None
        )
        plans = list(
            await discovery.scalars(
                select(OrchestrationAcceptedPlan)
                .join(
                    OrchestrationFlow,
                    and_(OrchestrationFlow.id == OrchestrationAcceptedPlan.flow_id, OrchestrationFlow.org_id == OrchestrationAcceptedPlan.org_id),
                )
                .join(
                    OrchestrationNode,
                    and_(
                        OrchestrationNode.flow_id == OrchestrationAcceptedPlan.flow_id, OrchestrationNode.org_id == OrchestrationAcceptedPlan.org_id
                    ),
                )
                .where(
                    OrchestrationAcceptedPlan.superseded_at.is_(None),
                    OrchestrationAcceptedPlan.plan_document["post_verdict_completion"].as_string().is_not(None),
                    OrchestrationFlow.execution_paused.is_(False),
                    OrchestrationFlow.state.in_(("pending", "running")),
                    OrchestrationNode.state == "passed",
                    OrchestrationAcceptedPlan.plan_document["post_verdict_completion"]["closure_address"].as_string()
                    == (
                        OrchestrationFlow.slug
                        + "/"
                        + OrchestrationNode.epic_ref
                        + "/"
                        + OrchestrationNode.wave_ref
                        + "/"
                        + OrchestrationNode.node_ref
                    ),
                )
                .order_by(
                    case((after_cursor, 0), else_=1) if after_cursor is not None else OrchestrationAcceptedPlan.created_at,
                    OrchestrationAcceptedPlan.created_at,
                    OrchestrationAcceptedPlan.id,
                )
                .limit(MAX_PLANS + 1)
            )
        )
        candidates = [
            (plan.org_id, plan.flow_id)
            for plan in plans
            if isinstance(plan.plan_document, dict) and plan.plan_document.get("post_verdict_completion") is not None
        ]
        if candidates:
            cursor.plan_created_at = plans[min(len(candidates), MAX_PLANS) - 1].created_at
            cursor.plan_id = plans[min(len(candidates), MAX_PLANS) - 1].id
        await discovery.commit()
    if len(candidates) > MAX_PLANS:
        logger.info("post-verdict completion backlog will be revisited on the next pass")
    for org_id, flow_id in candidates[:MAX_PLANS]:
        async with factory() as session:
            try:
                plan = await session.scalar(
                    select(OrchestrationAcceptedPlan).where(
                        OrchestrationAcceptedPlan.org_id == org_id,
                        OrchestrationAcceptedPlan.flow_id == flow_id,
                        OrchestrationAcceptedPlan.superseded_at.is_(None),
                    )
                )
                if plan is None or not isinstance(plan.plan_document, dict) or plan.plan_document.get("post_verdict_completion") is None:
                    continue
                contract = plan.plan_document["post_verdict_completion"]
                flow = await session.scalar(select(OrchestrationFlow).where(OrchestrationFlow.id == flow_id, OrchestrationFlow.org_id == org_id))
                if flow is None or flow.execution_paused or flow.state not in {"pending", "running"}:
                    raise ValueError("post-verdict flow is not current")
                address = contract["closure_address"]
                if not isinstance(address, str) or not address.startswith(flow.slug + "/") or len(address.split("/")) != 4:
                    raise ValueError("post-verdict node address differs from flow")
                _, epic_ref, wave_ref, node_ref = address.split("/")
                node = await session.scalar(
                    select(OrchestrationNode).where(
                        OrchestrationNode.org_id == org_id,
                        OrchestrationNode.flow_id == flow_id,
                        OrchestrationNode.epic_ref == epic_ref,
                        OrchestrationNode.wave_ref == wave_ref,
                        OrchestrationNode.node_ref == node_ref,
                        OrchestrationNode.state == "passed",
                    )
                )
                if node is None:
                    continue
                decision = await session.scalar(
                    select(OrchestrationDecision)
                    .where(
                        OrchestrationDecision.org_id == org_id,
                        OrchestrationDecision.flow_id == flow_id,
                        OrchestrationDecision.node_id == node.id,
                        OrchestrationDecision.kind == "result_observed",
                        OrchestrationDecision.actor_id == ACTOR,
                        OrchestrationDecision.actor_kind == "service",
                    )
                    .order_by(OrchestrationDecision.created_at.desc(), OrchestrationDecision.id.desc())
                    .limit(1)
                )
                if decision is None or len(decision.reason or "") > 512 * 1024:
                    raise ValueError("post-verdict decision is missing")
                payload = json.loads(decision.reason)
                workflow = payload["receipt"]["workflows"][0]
                body = ClosureWrite(
                    node_id=node.id,
                    decision_id=decision.id,
                    plan_hash=plan.plan_hash,
                    selected={key: workflow[key] for key in ("workflow_path", "source_revision", "definition_revision", "run_id", "run_attempt")},
                    issue_number=1,
                )
                deadline = time.monotonic() + PLAN_TIMEOUT_SECONDS
                reader = _BoundedProvider(RepositoryEvidenceProvider(), deadline)
                writer = _BoundedProvider(EvaluationIssueProvider(), deadline)
                verified = await preview(session, org_id, flow_id, body, provider=reader, require_service=True)
                for target in verified["accepted_issue_bindings"]:
                    body = body.model_copy(update={"issue_number": target["issue_number"]})
                    outcome = await close_one(session, org_id, flow_id, body, read_provider=reader, write_provider=writer, service_completion=True)
                    if outcome["status"] == "closed":
                        completed += 1
            except Exception:
                await session.rollback()
                errors += 1
                logger.exception("post-verdict service completion refused; committed engine progress remains intact")
    return {"completed": completed, "errors": errors}
