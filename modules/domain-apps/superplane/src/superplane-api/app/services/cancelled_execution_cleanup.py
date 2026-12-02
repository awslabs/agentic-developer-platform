"""Owner cancellation observes expired registered execution without mutations.

The original native recovery engine owns fencing, call reconciliation and terminal
receipts. This adapter supplies current human authority and fresh provider reads.
It reuses the provider finalizers for completed/resolved histories and refuses
unfinished hybrid or workload effects requiring execution authority.
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
from harness_jobs.execution import CallOutcome
from harness_jobs.execution_plan import (
    PlanProgress,
    confirmed_plan_progress,
    admitted_steps,
    step_key,
)
from harness_jobs.store import OperationStore, stored_outcome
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
    def __init__(
        self, request, owner, intent, original, principal, operation_id, db=None
    ):
        self.db = db
        self.request, self.owner, self.intent = request, owner, intent
        self.original, self.principal, self.operation_id = (
            original,
            principal,
            operation_id,
        )
        self.operation = self.target = None
        self.provider = None
        self._session = None
        self._terminal_statuses = {}

    async def consent(self):
        token = self.request.headers.get("authorization", "")
        require(
            token.startswith("Bearer ") and bool(token[7:].strip()),
            "Owner bearer required",
        )
        descriptor = from_operation(self.original.request)
        if descriptor is None:
            from app.adapters.owner_cleanup_aws import metadata

            await metadata(self.request, await self.binding())
            return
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

    async def binding(self):
        async with self.owner.domain_connect() as connection:
            return await require_current(
                connection,
                self.original.request,
                org_id=self.principal.org_id,
                workspace_id=self.principal.workspace_id,
            )

    async def session(self):
        from app.adapters.owner_cleanup_aws import session

        if self._session is None:
            self._session = await session(self.request, await self.binding())
        return self._session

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
            binding, member_target = await require_current(
                domain,
                operation.request,
                org_id=actor.org_id,
                workspace_id=actor.workspace_id,
                with_membership=True,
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
            {**dict(target), "registered_binding": binding, **member_target},
        )
        await self.history()
        return operation

    async def verify(self, *args, **kwargs):
        require(self.operation is not None, "Recovery claim required")
        await self.current()
        await self.resolve_recovery(self.operation.grant.lease)
        return self.operation, self.target, None, None

    async def history(self):
        async with self.owner.operation_connect() as connection:
            self.record = await OperationStore().get(
                connection, self.principal, self.operation_id
            )
            require(self.record is not None, "Original operation unavailable")
            calls = await connection.fetch(
                "SELECT * FROM harness_provider_call_intent WHERE operation_id=$1 ORDER BY created_at,idempotency_key",
                self.operation_id,
            )
            self.call_outcomes = {
                call["idempotency_key"]: stored_outcome(call["outcome"])
                for call in calls
            }
            progress = await confirmed_plan_progress(connection, self.operation_id)
            expected = {
                step_key(self.record, step): step
                for step in admitted_steps(self.record)
            }
            for call in calls:
                step = expected.get(call["idempotency_key"])
                require(
                    step is not None
                    and (step.provider, step.operation_kind, step.target)
                    == (call["provider"], call["operation_kind"], call["target"]),
                    "Original effect descriptor changed",
                )
            complete = progress in {
                PlanProgress.COMPLETE,
                PlanProgress.RESOLVED_FAILURE,
            }
            observed_hybrid = any(
                call["operation_kind"].startswith(
                    ("wireguard-gateway-", "join-node-", "finalize-node-")
                )
                and self.call_outcomes[call["idempotency_key"]] == "succeeded"
                for call in calls
            )
            if not complete:
                require(
                    calls
                    and calls[0]["operation_kind"] == "launch"
                    and all(
                        c["operation_kind"] in {"launch", "delete_cluster"}
                        or c["operation_kind"].startswith("wireguard-node-")
                        or (
                            observed_hybrid
                            and c["operation_kind"].startswith(
                                ("join-node-", "finalize-node-")
                            )
                        )
                        or self.call_outcomes[c["idempotency_key"]]
                        in {"succeeded", "failed", "absent"}
                        for c in calls
                    ),
                    "Unfinished hybrid effects require original cleanup",
                )
                foreign = await connection.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM harness_allocation_resource WHERE org_id=$1 AND workspace_id=$2 "
                    "AND allocation_id=$3 AND kind IN ('hybrid_activation','kubernetes_node','gateway_binding','workspace_object'))",
                    self.principal.org_id,
                    self.principal.workspace_id,
                    self.original.request.parameters["allocation_id"],
                )
                require(
                    not foreign or observed_hybrid,
                    "Unfinished hybrid resources require original cleanup",
                )
        async with self.owner.domain_connect() as connection:
            journal = await connection.fetch(
                "SELECT * FROM controller_provider_requests WHERE operation_id=$1",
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
        require(
            not effects and len(journal) == len(calls), "Cleanup history incomplete"
        )
        bykey = {r["idempotency_key"]: r for r in journal}
        rows = []
        for call in calls:
            row = bykey.get(call["idempotency_key"])
            require(
                row is not None
                and all(
                    row[k] == call[k]
                    for k in (
                        "operation_id",
                        "org_id",
                        "workspace_id",
                        "operation_kind",
                    )
                )
                and row["cluster_name"] == call["target"]
                and (
                    bool(row["request_id"])
                    or (
                        len(calls) == 1
                        and call["operation_kind"] == "launch"
                        and (
                            call["stage"] == "intended"
                            or (
                                call["stage"] == "reconciled"
                                and stored_outcome(call["outcome"]) == "absent"
                            )
                        )
                    )
                ),
                "Original request history changed",
            )
            rows.append(row)
        if self.provider is not None:
            await self.provider.load()
            if not complete and not observed_hybrid:
                require(
                    not self.provider.meta.get("activations")
                    and not self.provider.meta.get("nodes")
                    and all(
                        k.startswith("wireguard-node-")
                        for k in self.provider.meta.get("steps", {})
                    ),
                    "Unfinished hybrid effects require original cleanup",
                )
        return rows

    async def journal(self):
        return await self.history()

    async def unobserved_join_nodes_absent(self):
        rows = await self.history()
        if not any(
            row["operation_kind"].startswith("join-node-")
            and not self.provider.meta.get("nodes", {})
            .get(row["operation_kind"].rsplit("-", 1)[1], {})
            .get("uid")
            for row in rows
        ):
            return
        # hybrid_node.managed_id and IssueNebiusProvider.observe_node bind the
        # nodeadm node name to its mi-* SSM identity. Once an activation has
        # disappeared, only a complete unfiltered Node list with no possible
        # managed node can prove an unrecorded name absent. Never infer this
        # from missing SSM records or an operator's local deletion receipt.
        response = await self.provider.workspace.request(
            self.operation, self.target, "GET", "/api/v1/nodes?limit=500"
        )
        require(
            response.status_code == 200, "Complete target Node inventory unavailable"
        )
        body = response.json()
        metadata = body.get("metadata")
        nodes = body.get("items")
        require(
            body.get("kind") == "NodeList"
            and body.get("apiVersion") == "v1"
            and isinstance(metadata, dict)
            and isinstance(metadata.get("resourceVersion"), str)
            and bool(metadata["resourceVersion"])
            and not metadata.get("continue")
            and metadata.get("remainingItemCount") in {None, 0}
            and isinstance(nodes, list),
            "Complete target Node inventory unavailable",
        )
        names = set()
        for node in nodes:
            meta = node.get("metadata") if isinstance(node, dict) else None
            require(isinstance(meta, dict), "Target Node metadata unavailable")
            name, uid, labels = (
                meta.get("name"),
                meta.get("uid"),
                meta.get("labels", {}),
            )
            require(
                isinstance(name, str)
                and bool(name)
                and isinstance(uid, str)
                and bool(uid)
                and name not in names
                and isinstance(labels, dict)
                and not name.startswith("mi-")
                and labels.get("eks.amazonaws.com/compute-type") != "hybrid",
                "Unobserved managed Node absence unresolved",
            )
            names.add(name)

    async def inventory(self, lease, allocation_id):
        await self.resolve_recovery(lease)

        class Inventory(ProviderInventory):
            discover = NebiusFinalizer.discover

            async def observe(self, operation, target, plan, resource):
                from harness_jobs.inventory import ResourceObservation, ResourcePresence
                from app.adapters.owner_gateway_cleanup import observed_cleanup

                result = await NebiusFinalizer.observe(
                    self, operation, target, plan, resource
                )
                if (
                    resource.kind == "gateway_binding"
                    and result.presence is not ResourcePresence.ABSENT
                ):
                    if await observed_cleanup(self.provider, resource):
                        return ResourceObservation(
                            ResourcePresence.ABSENT,
                            resource.provider_reference,
                            "Exact original gateway cleanup command succeeded",
                            detail="Real SSM command parameters and invocation verified",
                        )
                return result

        async def context(claim):
            operation = await self.resolve_recovery(claim)
            return operation, self.target, Plan.read(operation, self.target)

        result = await Inventory(provider=self.provider, context=context).snapshot(
            lease, allocation_id, "owner-cancellation"
        )
        require(result["complete"] is True)
        await self.unobserved_join_nodes_absent()
        await self.current()
        if self._session is not None:
            from app.adapters.owner_cleanup_aws import metadata

            await metadata(self.request, await self.binding())
        return result["resources"]

    async def observe(self, lease, key, provider, kind, target):
        await self.current()
        await self.resolve_recovery(lease)
        rows = await self.history()
        selected = next((r for r in rows if r["idempotency_key"] == key), None)
        require(selected is not None and selected["cluster_name"] == target)
        from app.services.nebius_execution import status_for

        statuses = {}
        for row in rows:
            identity = (row["idempotency_key"], row["request_id"])
            status = self._terminal_statuses.get(identity)
            if status is None:
                durable = self.call_outcomes.get(row["idempotency_key"])
                if durable in {"succeeded", "failed", "absent"}:
                    status = {
                        "succeeded": "SUCCEEDED",
                        "failed": "FAILED",
                        "absent": "ABSENT",
                    }[durable]
                elif row["operation_kind"] in {"launch", "delete_cluster"}:
                    if not row["request_id"]:
                        require(
                            len(rows) == 1 and row["operation_kind"] == "launch",
                            "Original launch history is not isolated",
                        )
                        await self.provider.backend.identity()
                        await self.provider.sky.cluster_requests_absent(target)
                        status = None
                    else:
                        status = await self.provider.sky.status_observation(
                            row["request_id"]
                        )
                    if status is None:
                        status = "REQUEST_ABSENT"
                else:
                    from superplane_executor.nebius_backend import (
                        SCRIPT_DIGESTS,
                        SCOPE_FIELDS,
                    )

                    handle = (
                        self.provider.meta.get("steps", {})
                        .get(row["operation_kind"], {})
                        .get("handle", {})
                    )
                    if (
                        row["operation_kind"].startswith("wireguard-node-")
                        and handle.get("script_sha256")
                        != SCRIPT_DIGESTS["hybrid_wireguard"]
                    ):
                        self.provider.backend._handle(handle, historical_read=True)
                        require(
                            all(
                                handle[k] == self.provider.scope[k]
                                for k in SCOPE_FIELDS
                            )
                            and handle["script"] == "hybrid_wireguard"
                            and handle["action"] == "add"
                            and handle["request_id"] == row["request_id"]
                            and handle["instance_id"]
                            == self.provider.allocated(
                                int(row["operation_kind"].rsplit("-", 1)[1])
                            ),
                            "Historical node request binding changed",
                        )
                        status = await self.provider.sky.status_observation(
                            handle["request_id"]
                        )
                        require(
                            status in {None, "FAILED", "CANCELLED"},
                            "Historical node request is not absent or failed",
                        )
                        status = "REQUEST_ABSENT" if status is None else status
                    else:
                        status = (await status_for(self.provider, row))[0]
                    if status == "NOT_FOUND" and row["operation_kind"].startswith(
                        "wireguard-node-"
                    ):
                        # The maintained hybrid status endpoint has already
                        # validated the complete original handle, including its
                        # scope and script digest. This is request absence only;
                        # fresh full compute absence is still required below.
                        status = "REQUEST_ABSENT"
                # Terminal request outcomes are immutable. Cache only within
                # this owner request; every observation still checks the lease,
                # consent and fresh inventory before persisting an outcome.
                if status in {"SUCCEEDED", "FAILED", "CANCELLED", "ABSENT"}:
                    self._terminal_statuses[identity] = status
            statuses[row["operation_kind"]] = status
        require(
            all(
                v in {"SUCCEEDED", "FAILED", "CANCELLED", "ABSENT", "REQUEST_ABSENT"}
                for v in statuses.values()
            ),
            "Original provider requests unresolved",
        )
        if kind == "launch":
            require(
                statuses[kind] in {"FAILED", "CANCELLED", "ABSENT", "REQUEST_ABSENT"},
                "Successful launch requires original resource membership",
            )
        observed = await self.provider.inventory(fresh=True)
        require(
            not any(observed[k] for k in self.provider.kinds),
            "Owned provider resources remain",
        )
        if kind.startswith("join-node-"):
            require(
                self.call_outcomes.get(key) in {"succeeded", "failed", "absent"}
                or statuses[kind] == "FAILED",
                "Original join is not terminal failed",
            )
            resources = await self.inventory(
                lease, self.original.request.parameters["allocation_id"]
            )
            require(
                bool(resources)
                and all(item["presence"] == "absent" for item in resources),
                "Original join dependencies remain unresolved",
            )
        await self.current()
        await self.resolve_recovery(lease)
        absent = statuses[kind] in {"FAILED", "CANCELLED", "ABSENT", "REQUEST_ABSENT"}
        return (
            CallOutcome.ABSENT if absent else CallOutcome.SUCCEEDED,
            "Original provider request "
            + statuses[kind]
            + "; fresh owned compute inventory absent",
            # Finalize and deletion request IDs do not name created resources,
            # matching the original execution observer.
            None
            if absent or kind == "delete_cluster" or kind.startswith("finalize-node-")
            else selected["request_id"],
        )


async def observe_cancelled(request, owner, intent, original, operation_id, *, db=None):
    """Optional recovery after normal cancellation commits; never submit effects."""
    principal = await GrantBackedAuthority(async_session_factory).resolve(
        org_id=str(intent.org_id),
        workspace_id=str(intent.workspace_id),
        permission="workspace:recover",
    )
    if principal is None:
        return
    if (
        original.request.parameters.get("provider") not in {"nebius", "aws"}
        or original.request.parameters.get("registered_execution_mode") != "issue-agent"
    ):
        return
    context = OwnerContext(request, owner, intent, original, principal, operation_id, db)
    await context.current()
    pools = SimpleNamespace(
        domain_pool=SimpleNamespace(acquire=owner.domain_connect),
        execution_pool=SimpleNamespace(acquire=owner.operation_connect),
    )
    # The engine validates the exact expired paid operation before taking a claim.
    recovery = ScopedRecovery(
        pools,
        principal=principal,
        operation_id=operation_id,
        ledger=owner.ledger,
        # A complete AWS inventory includes repeated current-authority reads.
        # Keep its observation claim finite without changing launch authority.
        claim_duration=timedelta(minutes=5),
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
    async with owner.operation_connect() as connection:
        has_calls = await connection.fetchval(
            "SELECT EXISTS(SELECT 1 FROM harness_provider_call_intent WHERE operation_id=$1)",
            operation_id,
        )
    if not has_calls:
        # The native engine reclaims only an expired original lease and checks
        # both stores for effects under its new fence. This releases the claim,
        # not inventory or money; a subsequent cancellation settles the hold.
        # Keep provider observers unset so a racing call cannot enter this path.
        await context.current()
        await recovery.run(limit=1)
        return
    context.operation = original_operation
    await context.history()
    async with owner.domain_connect() as connection:
        target = await connection.fetchrow(
            "SELECT w.id::text AS workspace_id,w.org_id::text AS domain_org_id,w.namespace_name AS namespace,"
            "c.id::text AS cluster_id,c.eks_cluster_arn AS cluster_arn,c.endpoint FROM workspaces w "
            "JOIN clusters c ON c.id=w.cluster_id AND c.org_id=w.org_id WHERE w.id::text=$1 AND w.org_id::text=$2",
            principal.workspace_id,
            principal.org_id,
        )
    require(target is not None)
    context.target = {**dict(target), "registered_binding": await context.binding()}
    plan = Plan.read(original_operation, context.target)
    require(plan.hybrid is not None, "Owner cleanup requires original hybrid layout")
    sky = SkyPilot(
        settings.superplane_direct_skypilot_url,
        settings.superplane_direct_skypilot_token_file,
        client=httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False),
    )
    try:
        from app.services.aws_hybrid_execution import (
            IssueAWSHybridProvider,
            IssueNativeAWSProvider,
        )

        base = (
            IssueNebiusProvider
            if plan.data.get("compute_connection")
            else IssueNativeAWSProvider
            if plan.native_aws
            else IssueAWSHybridProvider
        )

        class ReadProvider(base):
            async def inventory(self, *, fresh=False, **kwargs):
                if plan.native_aws and self.backend.selected is None:
                    from app.adapters.owner_cleanup_aws_inventory import (
                        absent_inventory,
                    )

                    require(
                        not self.meta.get("retention")
                        and not self.meta.get("allocated_instance_ids")
                        and not self.meta.get("activations")
                        and not self.meta.get("nodes"),
                        "Unplaced native allocation retains resource identities",
                    )
                    async with context.owner.operation_connect() as connection:
                        known = await connection.fetchval(
                            "SELECT EXISTS(SELECT 1 FROM harness_allocation_resource WHERE org_id=$1 AND workspace_id=$2 AND allocation_id=$3)",
                            context.principal.org_id,
                            context.principal.workspace_id,
                            context.original.request.parameters["allocation_id"],
                        )
                    require(not known, "Unplaced native allocation retains inventory")
                    await context.current()
                    await context.resolve_recovery(context.operation.grant.lease)
                    self.observation = await absent_inventory(
                        await context.session(), self.scope, plan.cluster_name
                    )
                    await context.current()
                    await context.resolve_recovery(context.operation.grant.lease)
                    return self.observation
                return await super().inventory(fresh=fresh, **kwargs)

            async def aws(self, service, method, **arguments):
                require(
                    (service, method)
                    in {
                        ("ssm", "describe_activations"),
                        ("ssm", "describe_instance_information"),
                        ("ssm", "get_command_invocation"),
                        ("ssm", "list_commands"),
                        ("eks", "describe_cluster"),
                    },
                    "Recovery provider mutation refused",
                )
                return await super().aws(service, method, **arguments)

        provider = ReadProvider(context, sky, plan)
        context.provider = provider
        await context.history()

        class ClaimFinalizer(_ClaimFinalizer):
            async def listing_providers(self, operation):
                return tuple(dict.fromkeys((provider.compute_provider, "aws")))

            async def accounting_with_costs(
                self, operation, target, calls, assessment=None
            ):
                return {
                    **self.accounting(operation, calls, assessment),
                    provider.metadata_key: provider.meta,
                    # Absence now does not prove the absence of historical spend.
                    "release_permitted": False,
                }

        async def finalize(lease):
            finalizer = ClaimFinalizer(provider, context, lease)
            operation, _, _ = await finalizer.context(lease.operation_id)
            assessment = await Finalizer.__call__(finalizer, operation.grant, None)
            require(
                assessment is not None
                and assessment.may_mark_released
                and finalizer.payload is not None,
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
        from app.services.management_nodes import close

        try:
            await close(context)
        finally:
            await sky.aclose()
