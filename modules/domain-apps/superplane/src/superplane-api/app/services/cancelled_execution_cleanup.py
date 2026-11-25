"""Owner cancellation observes expired prejoin Nebius execution without mutations.

The original native recovery engine owns fencing, call reconciliation and terminal
receipts. This adapter supplies current human authority and fresh provider reads.
It deliberately refuses histories containing hybrid or workload mutations.
"""

import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
from harness_jobs.execution import CallOutcome
from harness_jobs.recovery_grant import RecoveryGrant, lock_recovery_grant
from superplane_executor.authority import VerifiedOperation
from superplane_executor.deployment_registry import require_deployment_registration
from superplane_executor.inventory import Finalizer
from superplane_executor.plan import Plan
from superplane_executor.provider_inventory import ProviderInventory
from superplane_executor.recovery import ScopedRecovery
from superplane_executor.recovery_inventory import _ClaimFinalizer
from superplane_executor.registered_target import require_current
from superplane_executor.skypilot import SkyPilot

from app.adapters.operation_authority_source import GrantBackedAuthority
from app.adapters.product_aws_session import trusted_origin
from app.config import settings
from app.database import async_session_factory
from app.services.compute_connection import from_operation
from app.services.nebius_execution import IssueNebiusProvider, NebiusFinalizer, require


def consent_metadata(values, descriptor):
    require(isinstance(values, list), "Current compute consent unavailable")
    matches = [
        v
        for v in values
        if isinstance(v, dict) and v.get("id") == descriptor["credential_id"]
    ]
    require(len(matches) == 1, "Current owner compute connection unavailable")
    value = matches[0]
    require(
        value.get("scope") == "user"
        and value.get("service") == "nebius"
        and value.get("credential_type") == "config_file"
        and value.get("agent_consent") is True
        and isinstance(value.get("scopes"), dict)
        and value["scopes"].get("nebius_tenant_id") == descriptor["tenant_id"],
        "Current owner compute consent refused",
    )
    if value.get("expires_at") is not None:
        expiry = datetime.fromisoformat(value["expires_at"].replace("Z", "+00:00"))
        require(
            expiry.tzinfo is not None and expiry > datetime.now(UTC),
            "Compute consent expired",
        )
    # Gateway deletion expires the row before attempting secret deletion. No
    # secret is requested and a visible pending-deletion row cannot authorize us.


class OwnerContext:
    def __init__(self, request, owner, intent, original, principal, operation_id):
        self.request, self.owner, self.intent = request, owner, intent
        self.original, self.principal, self.operation_id = (
            original,
            principal,
            operation_id,
        )
        self.operation = self.target = None
        self.provider = None

    async def consent(self):
        token = self.request.headers.get("authorization", "")
        require(
            token.startswith("Bearer ") and bool(token[7:].strip()),
            "Owner bearer required",
        )
        descriptor = from_operation(self.original.request)
        require(descriptor is not None, "Nebius connection unavailable")
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=10
        ) as client:
            async with client.stream(
                "GET",
                trusted_origin(settings.adp_gateway_public_url) + "/auth/credentials",
                params={"scope": "user"},
                headers={"Authorization": token},
            ) as response:
                require(response.status_code == 200, "Current owner consent refused")
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    raw.extend(chunk)
                    require(len(raw) <= 2**20, "Compute metadata response oversized")
        consent_metadata(json.loads(raw), descriptor)

    async def current(self):
        actor = await GrantBackedAuthority(async_session_factory).resolve(
            org_id=self.principal.org_id,
            workspace_id=self.principal.workspace_id,
            permission="workspace:recover",
        )
        require(actor == self.principal, "Current owner recovery grant revoked")
        await self.consent()
        return actor

    async def resolve_recovery(self, lease):
        # External reads recheck current owner authority before and after I/O.
        # Internal plan/claim resolution does not repeat that network exchange.
        actor = self.principal
        require(lease.operation_id == self.operation_id, "Different cleanup operation")
        grant = RecoveryGrant(actor, lease)
        async with (
            self.owner.operation_connect() as connection,
            connection.transaction(),
        ):
            require(
                await lock_recovery_grant(connection, grant),
                "Cleanup claim expired or replaced",
            )
            row = await connection.fetchrow(
                "SELECT o.job_id,o.plan_digest,o.request_payload,a.reservation_state,"
                "a.max_resource_units,a.max_runtime_seconds,a.max_cost_micros "
                "FROM harness_operations o JOIN harness_approval_consumption a USING(operation_id) "
                "WHERE o.operation_id=$1 AND o.org_id=$2 AND o.workspace_id=$3 "
                "AND o.cancel_requested_at IS NOT NULL AND a.requester=$4 "
                "AND a.org_id=o.org_id AND a.workspace_id=o.workspace_id AND a.plan_digest=o.plan_digest "
                "AND a.reservation_state IN ('confirmed','retained','released')",
                lease.operation_id,
                actor.org_id,
                actor.workspace_id,
                actor.subject,
            )
        require(row is not None, "Original owner cancellation admission unavailable")
        operation = VerifiedOperation(grant, **dict(row))
        require(
            operation.request == self.original.request,
            "Original cleanup request changed",
        )
        async with (
            self.owner.domain_connect() as domain,
            self.owner.operation_connect() as shared,
        ):
            await require_deployment_registration(
                domain, operation, operation_connection=shared
            )
            binding = await require_current(
                domain,
                operation.request,
                org_id=actor.org_id,
                workspace_id=actor.workspace_id,
            )
            target = await domain.fetchrow(
                "SELECT w.id::text AS workspace_id,w.org_id::text AS domain_org_id,"
                "w.namespace_name AS namespace,c.id::text AS cluster_id,c.eks_cluster_arn AS cluster_arn,c.endpoint "
                "FROM workspaces w JOIN clusters c ON c.id=w.cluster_id AND c.org_id=w.org_id "
                "WHERE w.id::text=$1 AND w.org_id::text=$2",
                actor.workspace_id,
                actor.org_id,
            )
        require(target is not None, "Original cleanup target unavailable")
        self.operation, self.target = (
            operation,
            {**dict(target), "registered_binding": binding},
        )
        await self.prejoin_only()
        return operation

    async def verify(self, *args, **kwargs):
        require(self.operation is not None, "Recovery claim required")
        await self.current()
        await self.resolve_recovery(self.operation.grant.lease)
        return self.operation, self.target, None, None

    async def prejoin_only(self):
        async with self.owner.operation_connect() as connection:
            calls = await connection.fetch(
                "SELECT * FROM harness_provider_call_intent WHERE operation_id=$1 ORDER BY created_at,idempotency_key",
                self.operation_id,
            )
            require(
                [c["operation_kind"] for c in calls] == ["launch", "delete_cluster"],
                "Hybrid cleanup requires its existing execution owner",
            )
            require(
                all(c["provider"] == "nebius" for c in calls),
                "Different cleanup provider",
            )
            foreign_resources = await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM harness_allocation_resource WHERE org_id=$1 AND workspace_id=$2 "
                "AND allocation_id=$3 AND (provider<>'nebius' OR kind NOT IN ('instance','volume','gpu_cluster','security_group')))",
                self.principal.org_id,
                self.principal.workspace_id,
                self.original.request.parameters["allocation_id"],
            )
            require(
                not foreign_resources,
                "Hybrid resource history requires original cleanup",
            )
        async with self.owner.domain_connect() as connection:
            rows = await connection.fetch(
                "SELECT * FROM controller_provider_requests WHERE operation_id=$1 ORDER BY CASE WHEN operation_kind='launch' THEN 0 ELSE 1 END",
                self.operation_id,
            )
            effects = await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM controller_workload_submissions WHERE operation_id=$1 "
                "OR (org_id=$2 AND workspace_id=$3 AND allocation_id=$4))",
                self.operation_id,
                self.principal.org_id,
                self.principal.workspace_id,
                self.original.request.parameters["allocation_id"],
            )
        require(not effects and len(rows) == len(calls), "Cleanup history incomplete")
        for call, row in zip(calls, rows):
            require(
                all(
                    row[k] == call[k]
                    for k in (
                        "idempotency_key",
                        "operation_id",
                        "org_id",
                        "workspace_id",
                        "operation_kind",
                    )
                )
                and row["cluster_name"] == call["target"]
                and bool(row["request_id"]),
                "Original request history changed",
            )
        if self.provider is not None:
            await self.provider.load()
            require(
                not any(
                    self.provider.meta.get(k) for k in ("activations", "nodes", "steps")
                ),
                "Hybrid effects require original cleanup",
            )
        return rows

    async def inventory(self, lease, allocation_id):
        await self.resolve_recovery(lease)

        class Inventory(ProviderInventory):
            discover = NebiusFinalizer.discover
            observe = NebiusFinalizer.observe

        async def context(claim):
            operation = await self.resolve_recovery(claim)
            return operation, self.target, Plan.read(operation, self.target)

        result = await Inventory(provider=self.provider, context=context).snapshot(
            lease, allocation_id, "owner-cancellation"
        )
        require(result["complete"] is True)
        await self.current()
        return result["resources"]

    async def observe(self, lease, key, provider, kind, target):
        await self.current()
        await self.resolve_recovery(lease)
        rows = await self.prejoin_only()
        require(provider == "nebius" and kind in {"launch", "delete_cluster"})
        selected = next((r for r in rows if r["idempotency_key"] == key), None)
        require(selected is not None and selected["cluster_name"] == target)
        # Both terminal request statuses and fresh provider inventory are needed:
        # empty inventory cannot prove that a still-running launch has finished.
        launch, down = [await self.provider.sky.status(r["request_id"]) for r in rows]
        require(
            launch in {"FAILED", "CANCELLED"}
            and down in {"SUCCEEDED", "FAILED", "CANCELLED"},
            "Original provider requests unresolved",
        )
        observed = await self.provider.inventory(fresh=True)
        require(
            not any(observed[k] for k in self.provider.kinds),
            "Owned provider resources remain",
        )
        await self.current()
        await self.resolve_recovery(lease)
        absent = kind == "launch" or down in {"FAILED", "CANCELLED"}
        return (
            CallOutcome.ABSENT if absent else CallOutcome.SUCCEEDED,
            "Terminal prejoin provider requests; fresh owned inventory absent",
            None if absent else selected["request_id"],
        )


async def observe_cancelled(request, owner, intent, original, operation_id):
    """Optional recovery after normal cancellation commits; never submit effects."""
    principal = await GrantBackedAuthority(async_session_factory).resolve(
        org_id=str(intent.org_id),
        workspace_id=str(intent.workspace_id),
        permission="workspace:recover",
    )
    if principal is None:
        return
    if (
        original.request.parameters.get("provider") != "nebius"
        or original.request.parameters.get("registered_execution_mode") != "issue-agent"
    ):
        return
    context = OwnerContext(request, owner, intent, original, principal, operation_id)
    await context.current()
    pools = SimpleNamespace(
        domain_pool=SimpleNamespace(acquire=owner.domain_connect),
        execution_pool=SimpleNamespace(acquire=owner.operation_connect),
    )
    # The engine validates the exact expired paid operation before taking a claim.
    recovery = ScopedRecovery(
        pools, principal=principal, operation_id=operation_id, ledger=owner.ledger
    )
    original_operation = await recovery._paid_operation()
    if original_operation is None:
        await recovery.deliver_pending()
        return
    require(
        original_operation.request == original.request,
        "Original cleanup request changed",
    )
    async with owner.operation_connect() as connection:
        eligible = await connection.fetchval(
            "SELECT EXISTS(SELECT 1 FROM harness_operations o JOIN harness_approval_consumption a USING(operation_id) "
            "WHERE o.operation_id=$1 AND o.org_id=$2 AND o.workspace_id=$3 AND o.cancel_requested_at IS NOT NULL "
            "AND a.requester=$4 AND a.org_id=o.org_id AND a.workspace_id=o.workspace_id)",
            operation_id,
            principal.org_id,
            principal.workspace_id,
            principal.subject,
        )
    require(eligible, "Original owner cancellation required")
    context.operation = original_operation
    await context.prejoin_only()
    async with owner.domain_connect() as connection:
        target = await connection.fetchrow(
            "SELECT w.id::text AS workspace_id,w.org_id::text AS domain_org_id,w.namespace_name AS namespace,"
            "c.id::text AS cluster_id,c.eks_cluster_arn AS cluster_arn,c.endpoint FROM workspaces w "
            "JOIN clusters c ON c.id=w.cluster_id AND c.org_id=w.org_id WHERE w.id::text=$1 AND w.org_id::text=$2",
            principal.workspace_id,
            principal.org_id,
        )
    require(target is not None)
    plan = Plan.read(original_operation, dict(target))
    sky = SkyPilot(
        settings.superplane_direct_skypilot_url,
        settings.superplane_direct_skypilot_token_file,
        client=httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False),
    )
    try:
        provider = IssueNebiusProvider(context, sky, plan)
        context.provider = provider
        await context.prejoin_only()

        class ClaimFinalizer(_ClaimFinalizer):
            async def listing_providers(self, operation):
                return ("nebius", "aws")

            async def accounting_with_costs(
                self, operation, target, calls, assessment=None
            ):
                return {
                    **self.accounting(operation, calls, assessment),
                    "nebius_execution": provider.meta,
                    # Absence now does not prove the absence of historical spend.
                    "release_permitted": False,
                }

        async def finalize(lease):
            finalizer = ClaimFinalizer(provider, context, lease)
            operation, _, _ = await finalizer.context(lease.operation_id)
            assessment = await Finalizer.__call__(finalizer, operation.grant, None)
            require(
                assessment is not None and finalizer.payload is not None,
                "Complete cleanup inventory unavailable",
            )
            await context.current()
            await context.resolve_recovery(lease)
            return finalizer.payload

        recovery.provider, recovery.observe_claim = provider, context.observe
        recovery.finalize, recovery.ledger = finalize, owner.ledger
        results = await recovery.run(limit=1)
        for result in results:
            logging.getLogger(__name__).info(
                "Owner cancellation recovery operation_id=%s action=%s detail=%s",
                operation_id,
                result.action,
                result.detail,
            )
    finally:
        await sky.aclose()
