"""Usage service implementing IUsageService interface."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pricing_policy import PricingDecision
from src.orchestration.dispatch import GraphAttribution
from src.shared.interfaces.usage import IUsageService
from src.shared.models.usage import UsageLog
from src.shared.schemas.auth import TokenContext
from src.usage.config import AggregationInterval, get_usage_config
from src.usage.schemas import (
    UsageByModelResponse,
    UsageByOrganizationResponse,
    UsageTimelineEntry,
    UsageTimelineResponse,
)


class UsageService(IUsageService):
    """
    Service for recording and querying usage data.

    Implements the IUsageService interface and provides:
    - Request logging
    - Usage aggregation queries
    - Time-series data generation
    """

    def __init__(self, db: AsyncSession):
        """
        Initialize usage service.

        Args:
            db: Database session
        """
        self.db = db
        self.config = get_usage_config()

    async def log_request(
        self,
        context: TokenContext,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: Decimal | float,
        latency_ms: int,
        status_code: int,
        request_id: str | None = None,
        bedrock_account_id: str | None = None,
        agent_run_id: str | None = None,
        cache_read_input_tokens: int | None = None,
        cache_creation_input_tokens: int | None = None,
        client_tool: str | None = None,
        pricing_decision: "PricingDecision | None" = None,
        reservation_usage_known: bool = False,
        provider_request_id: str | None = None,
        destination_region: str | None = None,
        commit: bool = True,
        settlement_already_claimed: bool = False,
        harness: str | None = None,
        conversation_id: str | None = None,
        origin: str | None = None,
        conversation_title: str | None = None,
        owner_user_id: str | None = None,
    ) -> None:
        """
        Log a Bedrock API request.

        Args:
            context: Token context with user/org information
            model: Model name/ID
            input_tokens: Number of input tokens
            output_tokens: Number of output tokens
            cost_usd: Cost in USD
            latency_ms: Request latency in milliseconds
            status_code: HTTP status code
            request_id: Optional request ID
            bedrock_account_id: Optional Bedrock account ID used
            agent_run_id: Optional agent run/invocation ID (issue #1616)
            cache_read_input_tokens: Prompt-cache read tokens, or None when the
                provider did not report the counter (issue #4180). Pass None
                rather than 0 for "unreported" — the distinction is what makes
                the cache hit-rate query meaningful.
            cache_creation_input_tokens: Prompt-cache write tokens, same
                None-means-unreported contract.
            client_tool: Normalised client tool that made the request (issue
                #4398), from ``src/proxy/client_tool.py``. Pass None for "not
                captured" — never a placeholder like "unknown". The column is
                not back-fillable, so None is the honest value for an
                unrecognised client and must stay distinguishable from a real
                tool name.
            pricing_decision: The one internally-computed pricing decision used
                for this request's settlement. It is persisted, never re-read;
                None means the pricing revision was not captured.
        """
        scope = context._project_attribution
        if scope and (scope.tenant_id != context.attributed_org_id or (agent_run_id and scope.run_id != agent_run_id)):
            raise ValueError("Project usage attribution does not match the request")
        log_entry = UsageLog(
            timestamp=context._budget_request_timestamp,
            # Issue #4132: usage_logs is an ATTRIBUTION surface — a hosted run
            # must land on the tenant that triggered it, not on __platform__.
            # Never context.org_id (authenticated-only, authorization's field).
            org_id=context.attributed_org_id,
            department_id=context.department_id,
            team_id=context.team_id,
            user_id=context.user_id,
            root_human_id=(
                getattr(context, "_crew_root_human_id", None)
                if agent_run_id and agent_run_id == getattr(context, "_crew_root_run_id", None)
                else None
            ),
            account_type=context.account_type,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd if isinstance(cost_usd, Decimal) else Decimal(str(cost_usd)),
            latency_ms=latency_ms,
            status_code=status_code,
            request_id=request_id,
            provider_request_id=provider_request_id,
            destination_region=destination_region,
            bedrock_account_id=bedrock_account_id,
            agent_run_id=agent_run_id or (context._project_attribution.run_id if context._project_attribution else None),
            product_id=context._project_attribution.product_id if context._project_attribution else None,
            project_id=context._project_attribution.project_id if context._project_attribution else None,
            flow_id=context._project_attribution.flow_id if context._project_attribution else None,
            cache_read_input_tokens=cache_read_input_tokens,
            cache_creation_input_tokens=cache_creation_input_tokens,
            client_tool=client_tool,
            # #9024: conversation identity (NULL = not captured)
            harness=harness,
            conversation_id=conversation_id,
            origin=origin,
            conversation_title=conversation_title,
            owner_user_id=owner_user_id,
            # Issue #4898: the graph node this call is attributable to. Resolved
            # from the request's own verified context — see `_graph_address_for`.
            graph_address=self._graph_address_for(context, agent_run_id),
            **self._persona_evidence_for(context, agent_run_id),
            **self._pricing_revision_for(pricing_decision),
        )

        if isinstance(pricing_decision, PricingDecision) and request_id and not settlement_already_claimed:
            from src.budget.settlement import settle_priced_usage

            fresh = await settle_priced_usage(
                self.db, context=context, request_id=request_id, decision=pricing_decision, reservation_usage_known=reservation_usage_known
            )
            if not fresh:
                # The tracker can win the receipt before this gateway writes its
                # diagnostic row. Serialize gateway replays on the shared receipt,
                # and suppress only a row that actually already exists.
                from src.shared.models.budget import BudgetSettlementReceipt

                await self.db.execute(
                    select(BudgetSettlementReceipt)
                    .where(
                        BudgetSettlementReceipt.org_id == context.attributed_org_id,
                        BudgetSettlementReceipt.request_id == request_id,
                    )
                    .with_for_update()
                )
                existing = await self.db.execute(
                    select(UsageLog.id)
                    .where(
                        UsageLog.org_id == context.attributed_org_id,
                        UsageLog.user_id == context.user_id,
                        UsageLog.request_id == request_id,
                    )
                    .limit(1)
                )
                if existing.scalar_one_or_none() is not None:
                    await self.db.commit()
                    return
        self.db.add(log_entry)
        if commit:
            await self.db.commit()
        else:
            await self.db.flush()

    @staticmethod
    def _persona_evidence_for(context: TokenContext, agent_run_id: str | None) -> dict[str, str | None]:
        """Return protected PMM evidence, or an all-NULL atomic projection.

        The cross-checks make it impossible to persist a snapshot beside a row
        for another tenant or run.  The helper cannot raise: both proxy callers
        intentionally swallow logging failures, so an enrichment exception
        would silently drop metered spend.
        """
        names = {
            "model_decision": None,
            "model_decision_id": None,
            "approving_human_id": None,
            "persona_key": None,
            "compatibility_class": None,
            "harness_contract_revision": None,
            "root_invocation_id": None,
            "chain_id": None,
            "preference_owner_kind": None,
            "preference_owner_id": None,
            "model_policy_snapshot_digest": None,
            "model_policy_revision": None,
            "model_catalogue_revision": None,
            "requested_model_id": None,
            "resolved_model_id": None,
            "resolution_source": None,
            "runtime_posture": None,
            "posture_revision": None,
        }
        attribution = getattr(context, "_persona_usage_attribution", None)
        try:
            from src.usage.persona_attribution import PersonaUsageAttribution

            if not isinstance(attribution, PersonaUsageAttribution):
                return names
            if attribution.tenant_id != context.attributed_org_id:
                return names
            if agent_run_id and attribution.invocation_id != agent_run_id:
                return names
            proposal = {
                "requested_model_id": attribution.requested_model_id,
                "resolved_model_id": attribution.resolved_model_id,
                "resolution_source": attribution.resolution_source,
                "runtime_posture": attribution.runtime_posture,
                "posture_revision": attribution.posture_revision,
            }
            if proposal != {
                "requested_model_id": None,
                "resolved_model_id": None,
                "resolution_source": None,
                "runtime_posture": None,
                "posture_revision": None,
            } and not (
                (attribution.requested_model_id is None or (isinstance(attribution.requested_model_id, str) and bool(attribution.requested_model_id)))
                and isinstance(attribution.resolved_model_id, str)
                and bool(attribution.resolved_model_id)
                and attribution.resolution_source in {"explicit-direct", "principal-mapping", "system-default"}
                and attribution.runtime_posture in {"disabled", "report_only", "enforcing"}
                and type(attribution.posture_revision) is int
                and attribution.posture_revision >= 1
            ):
                proposal = {key: None for key in proposal}
            return {
                "model_decision": json.loads(attribution.model_decision_json) if attribution.model_decision_json else None,
                "model_decision_id": attribution.model_decision_id,
                "approving_human_id": attribution.approving_human_id,
                "persona_key": attribution.persona_key,
                "compatibility_class": attribution.compatibility_class,
                "harness_contract_revision": attribution.harness_contract_revision,
                "root_invocation_id": attribution.root_invocation_id,
                "chain_id": attribution.chain_id,
                "preference_owner_kind": attribution.principal_kind,
                "preference_owner_id": attribution.principal_id,
                "model_policy_snapshot_digest": attribution.snapshot_digest,
                "model_policy_revision": attribution.policy_revision,
                "model_catalogue_revision": attribution.catalogue_revision,
                **proposal,
            }
        except (AttributeError, TypeError, ValueError):
            return names

    @staticmethod
    def _pricing_revision_for(decision: "PricingDecision | None") -> dict[str, str | int | None]:
        """Project one internally-computed pricing identity atomically.

        Database and bundled decisions have deliberately different shapes.  A
        malformed or incomplete object writes all NULLs rather than mixing a
        generation from one decision with a snapshot from another, or implying
        that the active pricing revision applied when none was captured.
        """
        empty: dict[str, str | int | None] = {
            "pricing_confidence": None,
            "pricing_estimate_reasons": None,
            "pricing_decision": None,
            "pricing_source_kind": None,
            "pricing_generation_id": None,
            "pricing_pointer_revision": None,
            "pricing_snapshot_version": None,
            "pricing_policy_version": None,
        }
        try:
            if decision.confidence not in {"verified", "estimated"}:
                return empty
            source = decision.source_kind
            generation = decision.generation_id
            pointer = decision.pointer_revision
            snapshot = decision.snapshot_version
            policy = decision.policy_version
            if type(policy) is not int or policy < 1 or not isinstance(snapshot, str) or not snapshot:
                return empty
            if source == "database":
                if type(generation) is not int or generation < 1 or type(pointer) is not int or pointer < 1:
                    return empty
            elif source == "bundled_snapshot":
                if generation is not None or pointer is not None:
                    return empty
            else:
                return empty
            return {
                "pricing_confidence": decision.confidence,
                "pricing_estimate_reasons": json.dumps(list(decision.estimate_reasons)),
                "pricing_decision": decision.to_dict(),
                "pricing_source_kind": source,
                "pricing_generation_id": generation,
                "pricing_pointer_revision": pointer,
                "pricing_snapshot_version": snapshot,
                "pricing_policy_version": policy,
            }
        except (AttributeError, TypeError, ValueError):
            return empty

    @staticmethod
    def _graph_address_for(context: TokenContext, agent_run_id: str | None) -> str | None:
        """This request's verified graph address, or None for "unattributable".

        Issue #4898. This is the write side of the orchestration cost story: every
        reader (`orchestration/cost.py`, `deviation.py`, the policy spend
        observations) groups `usage_logs` by `graph_address`, and with nothing
        writing it every flow reported `unknown` / `no_usage_rows` — correct, since
        no attribution had been measured, but not a usable cost answer.

        The value comes only from `context._graph_attribution`, a pydantic private
        attribute that `AgentModelIdentityMiddleware` sets after protected or
        shared-run assignment verification against live SQL. Nothing caller-supplied
        reaches this: not `X-Agent-RunId`, not `X-Agent-OrgId`, not a body field,
        not a hypothetical `X-Graph-Address`, and not caller-written reporting
        hints that also contain an address. Private attributes cannot be populated from
        constructor input, so there is no injection path to validate away.

        Two properties this function must have, both load-bearing:

        1. **It cannot raise.** Both production callers wrap `log_request` in a
           broad `except Exception` that logs a warning and moves on, so an
           exception raised here would not surface as an error — it would silently
           drop the entire usage row, leaving real spend unmetered with an HTTP
           200 and no alarm. Hence `getattr` with a default, an `isinstance`
           narrowing that is safe on every possible value, and no parsing,
           indexing, length check or coercion of any kind. Enrichment failing must
           degrade to a NULL address, never to a lost row. (No length check is
           needed either: `slug` is 128 chars and the three refs 64 each, so a
           composed address cannot exceed 323 against a 512-char column.)
        2. **Absent means NULL, never a placeholder.** Matching `client_tool` and
           `bedrock_account_id` on this table: NULL reads as "not attributable",
           which is the truth for human/CLI/chat traffic, for a coordinator owning
           no single node, and for every historical row. A fabricated or guessed
           address would land real money in some node's total.

        `agent_run_id` is cross-checked rather than trusted. When the row's run id
        is present and disagrees with the invocation the assignment was verified
        for, the address is withheld: storing both would persist a self-
        contradictory row that a reader could not reconcile. An absent
        `agent_run_id` is not a disagreement — attribution stands on the verified
        assignment, which is the stronger evidence, not on the run id.
        """
        attribution = getattr(context, "_graph_attribution", None)
        # `isinstance`, not `is not None`: it is the one check that both narrows the
        # value to the verified type AND cannot raise on any other shape. An
        # attribute read on an unexpected object would raise here, and — because
        # both callers swallow — would drop the entire usage row rather than
        # surface. Anything that is not a GraphAttribution built inside
        # authenticated worker middleware is simply not attribution.
        if not isinstance(attribution, GraphAttribution):
            return None
        if agent_run_id and agent_run_id != attribution.run_id:
            return None
        return attribution.address or None

    async def query_logs(
        self,
        org_id: str,
        filters: dict[str, Any] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """
        Query usage logs with filtering.

        Args:
            org_id: Organization ID to filter by
            filters: Additional filter conditions
            limit: Maximum number of results
            offset: Offset for pagination

        Returns:
            List of usage log entries as dictionaries
        """
        filters = filters or {}

        query = select(UsageLog).where(UsageLog.org_id == org_id)

        # Apply filters
        conditions = self._build_filter_conditions(org_id, filters)
        if conditions:
            query = query.where(and_(*conditions))

        # Apply pagination and ordering
        query = query.order_by(UsageLog.timestamp.desc()).offset(offset).limit(limit)

        result = await self.db.execute(query)
        logs = result.scalars().all()

        return [
            {
                "id": log.id,
                "timestamp": log.timestamp.isoformat(),
                "org_id": log.org_id,
                "department_id": log.department_id,
                "team_id": log.team_id,
                "user_id": log.user_id,
                "root_human_id": log.root_human_id,
                "account_type": log.account_type,
                "model": log.model,
                "input_tokens": log.input_tokens,
                "output_tokens": log.output_tokens,
                "cost_usd": float(log.cost_usd),
                "latency_ms": log.latency_ms,
                "status_code": log.status_code,
                "request_id": log.request_id,
                "bedrock_account_id": log.bedrock_account_id,
            }
            for log in logs
        ]

    async def get_usage_summary(
        self,
        org_id: str,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """
        Get usage summary for an organization.

        Args:
            org_id: Organization ID
            filters: Additional filter conditions

        Returns:
            Dictionary with usage summary metrics
        """
        filters = filters or {}

        # Set default time range to last 30 days if not specified
        start_date = filters.get("start_date", datetime.now(UTC) - timedelta(days=30))
        end_date = filters.get("end_date", datetime.now(UTC))

        conditions = [
            UsageLog.org_id == org_id,
            UsageLog.timestamp >= start_date,
            UsageLog.timestamp <= end_date,
        ]

        # Add additional filters
        additional_conditions = self._build_filter_conditions(org_id, filters)
        conditions.extend(additional_conditions)

        # Aggregate query
        query = select(
            func.count(UsageLog.id).label("total_requests"),
            func.sum(UsageLog.input_tokens).label("total_input_tokens"),
            func.sum(UsageLog.output_tokens).label("total_output_tokens"),
            func.sum(UsageLog.cost_usd).label("total_cost_usd"),
            func.avg(UsageLog.latency_ms).label("average_latency_ms"),
            func.count(distinct(UsageLog.user_id)).label("unique_users"),
            func.count(distinct(UsageLog.model)).label("unique_models"),
        ).where(and_(*conditions))

        result = await self.db.execute(query)
        row = result.one()

        # Count errors (status >= 400)
        error_conditions = conditions + [UsageLog.status_code >= 400]
        error_query = select(func.count(UsageLog.id)).where(and_(*error_conditions))
        error_result = await self.db.execute(error_query)
        error_count = error_result.scalar_one()

        # Count successful requests
        success_conditions = conditions + [UsageLog.status_code < 400]
        success_query = select(func.count(UsageLog.id)).where(and_(*success_conditions))
        success_result = await self.db.execute(success_query)
        success_count = success_result.scalar_one()

        total_requests = row.total_requests or 0
        error_rate = (error_count / total_requests * 100) if total_requests > 0 else 0

        return {
            "org_id": org_id,
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "total_requests": total_requests,
            "successful_requests": success_count,
            "failed_requests": error_count,
            "total_input_tokens": row.total_input_tokens or 0,
            "total_output_tokens": row.total_output_tokens or 0,
            "total_tokens": (row.total_input_tokens or 0) + (row.total_output_tokens or 0),
            "total_cost_usd": float(row.total_cost_usd or 0),
            "average_latency_ms": float(row.average_latency_ms or 0),
            "error_rate_percent": error_rate,
            "unique_users": row.unique_users or 0,
            "unique_models": row.unique_models or 0,
        }

    async def get_usage_by_organization(
        self,
        org_ids: list[str] | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> list[UsageByOrganizationResponse]:
        """
        Get usage aggregated by organization.

        Args:
            org_ids: Optional list of org IDs to filter by
            start_date: Start of time range
            end_date: End of time range

        Returns:
            List of usage data per organization
        """
        if start_date is None:
            start_date = datetime.now(UTC) - timedelta(days=30)
        if end_date is None:
            end_date = datetime.now(UTC)

        conditions = [
            UsageLog.timestamp >= start_date,
            UsageLog.timestamp <= end_date,
        ]

        if org_ids:
            conditions.append(UsageLog.org_id.in_(org_ids))

        query = (
            select(
                UsageLog.org_id,
                func.count(UsageLog.id).label("total_requests"),
                func.sum(UsageLog.input_tokens + UsageLog.output_tokens).label("total_tokens"),
                func.sum(UsageLog.cost_usd).label("total_cost_usd"),
                func.avg(UsageLog.latency_ms).label("average_latency_ms"),
            )
            .where(and_(*conditions))
            .group_by(UsageLog.org_id)
        )

        result = await self.db.execute(query)
        rows = result.all()

        responses = []
        for row in rows:
            # Calculate error rate
            error_conditions = conditions + [
                UsageLog.org_id == row.org_id,
                UsageLog.status_code >= 400,
            ]
            error_query = select(func.count(UsageLog.id)).where(and_(*error_conditions))
            error_result = await self.db.execute(error_query)
            error_count = error_result.scalar_one()
            error_rate = (error_count / row.total_requests * 100) if row.total_requests > 0 else 0

            responses.append(
                UsageByOrganizationResponse(
                    org_id=row.org_id,
                    org_name=None,  # Would need to join with organizations table
                    total_requests=row.total_requests,
                    total_tokens=row.total_tokens or 0,
                    total_cost_usd=Decimal(str(row.total_cost_usd or 0)),
                    average_latency_ms=float(row.average_latency_ms or 0),
                    error_rate_percent=error_rate,
                    period_start=start_date,
                    period_end=end_date,
                )
            )

        return responses

    async def get_usage_by_model(
        self,
        org_id: str | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> list[UsageByModelResponse]:
        """
        Get usage aggregated by model.

        Args:
            org_id: Optional organization ID to filter by
            start_date: Start of time range
            end_date: End of time range

        Returns:
            List of usage data per model
        """
        if start_date is None:
            start_date = datetime.now(UTC) - timedelta(days=30)
        if end_date is None:
            end_date = datetime.now(UTC)

        conditions = [
            UsageLog.timestamp >= start_date,
            UsageLog.timestamp <= end_date,
        ]

        if org_id:
            conditions.append(UsageLog.org_id == org_id)

        query = (
            select(
                UsageLog.model,
                func.count(UsageLog.id).label("total_requests"),
                func.sum(UsageLog.input_tokens).label("total_input_tokens"),
                func.sum(UsageLog.output_tokens).label("total_output_tokens"),
                func.sum(UsageLog.cost_usd).label("total_cost_usd"),
                func.avg(UsageLog.latency_ms).label("average_latency_ms"),
            )
            .where(and_(*conditions))
            .group_by(UsageLog.model)
            .order_by(func.count(UsageLog.id).desc())
        )

        result = await self.db.execute(query)
        rows = result.all()

        responses = []
        for row in rows:
            # Calculate error rate
            error_conditions = conditions + [
                UsageLog.model == row.model,
                UsageLog.status_code >= 400,
            ]
            error_query = select(func.count(UsageLog.id)).where(and_(*error_conditions))
            error_result = await self.db.execute(error_query)
            error_count = error_result.scalar_one()
            error_rate = (error_count / row.total_requests * 100) if row.total_requests > 0 else 0

            responses.append(
                UsageByModelResponse(
                    model=row.model,
                    total_requests=row.total_requests,
                    total_input_tokens=row.total_input_tokens or 0,
                    total_output_tokens=row.total_output_tokens or 0,
                    total_tokens=(row.total_input_tokens or 0) + (row.total_output_tokens or 0),
                    total_cost_usd=Decimal(str(row.total_cost_usd or 0)),
                    average_latency_ms=float(row.average_latency_ms or 0),
                    error_rate_percent=error_rate,
                )
            )

        return responses

    async def get_usage_timeline(
        self,
        org_id: str | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        interval: AggregationInterval = AggregationInterval.DAILY,
    ) -> UsageTimelineResponse:
        """
        Get usage data as a time series.

        Args:
            org_id: Optional organization ID to filter by
            start_date: Start of time range
            end_date: End of time range
            interval: Aggregation interval

        Returns:
            Usage timeline data
        """
        if start_date is None:
            start_date = datetime.now(UTC) - timedelta(days=30)
        if end_date is None:
            end_date = datetime.now(UTC)

        conditions = [
            UsageLog.timestamp >= start_date,
            UsageLog.timestamp <= end_date,
        ]

        if org_id:
            conditions.append(UsageLog.org_id == org_id)

        # Determine truncation based on interval
        if interval == AggregationInterval.HOURLY:
            trunc_func = func.date_trunc("hour", UsageLog.timestamp)
        elif interval == AggregationInterval.DAILY:
            trunc_func = func.date_trunc("day", UsageLog.timestamp)
        elif interval == AggregationInterval.WEEKLY:
            trunc_func = func.date_trunc("week", UsageLog.timestamp)
        else:  # MONTHLY
            trunc_func = func.date_trunc("month", UsageLog.timestamp)

        query = (
            select(
                trunc_func.label("period"),
                func.count(UsageLog.id).label("total_requests"),
                func.sum(UsageLog.input_tokens + UsageLog.output_tokens).label("total_tokens"),
                func.sum(UsageLog.cost_usd).label("total_cost_usd"),
                func.avg(UsageLog.latency_ms).label("average_latency_ms"),
                func.count(UsageLog.id).filter(UsageLog.status_code >= 400).label("error_count"),
            )
            .where(and_(*conditions))
            .group_by(trunc_func)
            .order_by(trunc_func)
        )

        result = await self.db.execute(query)
        rows = result.all()

        data = [
            UsageTimelineEntry(
                timestamp=row.period,
                interval=interval,
                total_requests=row.total_requests,
                total_tokens=row.total_tokens or 0,
                total_cost_usd=Decimal(str(row.total_cost_usd or 0)),
                average_latency_ms=float(row.average_latency_ms or 0),
                error_count=row.error_count or 0,
            )
            for row in rows
        ]

        return UsageTimelineResponse(
            org_id=org_id,
            start_date=start_date,
            end_date=end_date,
            interval=interval,
            data=data,
        )

    async def get_usage_by_user(
        self,
        org_id: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """
        Get usage aggregated by user.

        Args:
            org_id: Organization ID
            start_date: Start of time range
            end_date: End of time range
            limit: Maximum number of users to return

        Returns:
            List of usage data per user
        """
        if start_date is None:
            start_date = datetime.now(UTC) - timedelta(days=30)
        if end_date is None:
            end_date = datetime.now(UTC)

        query = (
            select(
                UsageLog.user_id,
                UsageLog.account_type,
                func.count(UsageLog.id).label("total_requests"),
                func.sum(UsageLog.input_tokens + UsageLog.output_tokens).label("total_tokens"),
                func.sum(UsageLog.cost_usd).label("total_cost_usd"),
                func.max(UsageLog.timestamp).label("last_request_at"),
            )
            .where(
                and_(
                    UsageLog.org_id == org_id,
                    UsageLog.timestamp >= start_date,
                    UsageLog.timestamp <= end_date,
                )
            )
            .group_by(UsageLog.user_id, UsageLog.account_type)
            .order_by(func.sum(UsageLog.cost_usd).desc())
            .limit(limit)
        )

        result = await self.db.execute(query)
        rows = result.all()

        return [
            {
                "user_id": row.user_id,
                "account_type": row.account_type,
                "total_requests": row.total_requests,
                "total_tokens": row.total_tokens or 0,
                "total_cost_usd": float(row.total_cost_usd or 0),
                "last_request_at": row.last_request_at.isoformat() if row.last_request_at else None,
            }
            for row in rows
        ]

    async def get_usage_by_department(
        self,
        org_id: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """
        Get usage aggregated by department.

        Args:
            org_id: Organization ID
            start_date: Start of time range
            end_date: End of time range

        Returns:
            List of usage data per department
        """
        if start_date is None:
            start_date = datetime.now(UTC) - timedelta(days=30)
        if end_date is None:
            end_date = datetime.now(UTC)

        query = (
            select(
                UsageLog.department_id,
                func.count(UsageLog.id).label("total_requests"),
                func.sum(UsageLog.input_tokens + UsageLog.output_tokens).label("total_tokens"),
                func.sum(UsageLog.cost_usd).label("total_cost_usd"),
                func.count(distinct(UsageLog.user_id)).label("unique_users"),
            )
            .where(
                and_(
                    UsageLog.org_id == org_id,
                    UsageLog.timestamp >= start_date,
                    UsageLog.timestamp <= end_date,
                )
            )
            .group_by(UsageLog.department_id)
            .order_by(func.sum(UsageLog.cost_usd).desc())
        )

        result = await self.db.execute(query)
        rows = result.all()

        return [
            {
                "department_id": row.department_id,
                "total_requests": row.total_requests,
                "total_tokens": row.total_tokens or 0,
                "total_cost_usd": float(row.total_cost_usd or 0),
                "unique_users": row.unique_users,
            }
            for row in rows
        ]

    def _build_filter_conditions(self, org_id: str, filters: dict[str, Any]) -> list:
        """
        Build SQLAlchemy filter conditions.

        Args:
            org_id: Organization ID
            filters: Filter dictionary

        Returns:
            List of filter conditions
        """
        conditions = []

        if "department_id" in filters:
            conditions.append(UsageLog.department_id == filters["department_id"])

        if "team_id" in filters:
            conditions.append(UsageLog.team_id == filters["team_id"])

        if "user_id" in filters:
            conditions.append(UsageLog.user_id == filters["user_id"])

        if "start_date" in filters:
            conditions.append(UsageLog.timestamp >= filters["start_date"])

        if "end_date" in filters:
            conditions.append(UsageLog.timestamp <= filters["end_date"])

        if "model" in filters:
            conditions.append(UsageLog.model == filters["model"])

        if "status_code" in filters:
            conditions.append(UsageLog.status_code == filters["status_code"])

        if "min_latency_ms" in filters:
            conditions.append(UsageLog.latency_ms >= filters["min_latency_ms"])

        if "max_latency_ms" in filters:
            conditions.append(UsageLog.latency_ms <= filters["max_latency_ms"])

        if "account_type" in filters:
            conditions.append(UsageLog.account_type == filters["account_type"])

        if "bedrock_account_id" in filters:
            conditions.append(UsageLog.bedrock_account_id == filters["bedrock_account_id"])

        return conditions
