"""Finite capacity calls sequenced by the original authenticated issue agent.

The API owns credentials and journals; the agent owns waiting and its workload.
There is no background task, RPC worker, or replacement operation queue here.
"""

import asyncio
import json
import logging
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
from harness_jobs.execution import CallOutcome, OperationExecutor, read_call
from harness_jobs.execution_plan import admitted_steps, step_key
from harness_jobs.execution_rpc import ExecutionGrant
from harness_jobs.identity import OperationRefused, OperationState
from harness_jobs.leases import acquire, lock_lease, read_lease, renew
from harness_jobs.outbox import DispatchOutbox
from harness_jobs.store import OperationStore
from sqlalchemy import select
from superplane_executor.authority import VerifiedOperation
from superplane_executor.inventory import Finalizer
from superplane_executor.plan import Plan
from superplane_executor.provider import Provider, launch_overrides
from superplane_executor.skypilot import SkyPilot
from superplane_executor.workspace import (
    Workspace,
    MemberProjectionPending,
    member_revision_pending,
)

from app.adapters.operation_authority_source import GrantBackedAuthority
from app.config import settings
from app.database import async_session_factory
from app.models.deployment import Deployment
from app.services import deployment_operations
from app.services.capacity_submission import complete_submission
from app.services.controller_deployments import require_current_approval
from app.services.provisioning import ProvisioningUnavailable

LEASE_DURATION = timedelta(minutes=15)
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


def require_configured():
    from app.operation_activation import require_admission_enabled

    require_admission_enabled(execution_mode="issue-agent")
    if not all(
        (
            settings.superplane_direct_skypilot_url,
            settings.superplane_direct_skypilot_token_file,
            settings.superplane_management_api_server,
        )
    ):
        raise ProvisioningUnavailable(
            "original issue capacity execution is not configured"
        )


class IssueWorkspace(Workspace):
    """Reuse the maintained Kubernetes checks with the current Product session."""

    def __init__(self, context):
        super().__init__(
            settings.superplane_workspace_credentials_dir or "/unused",
            settings.superplane_management_api_server,
        )
        self.context = context

    async def verify(self, operation, target):
        if target.get("membership_credential") is None:
            return await super().verify(operation, target)
        deadline = min(
            datetime.now(UTC) + timedelta(seconds=60),
            operation.grant.lease.expires_at,
            Plan.operation_deadline(operation),
        )
        while True:
            try:
                return await super().verify(operation, target)
            except MemberProjectionPending:
                remaining = (deadline - datetime.now(UTC)).total_seconds()
                if remaining <= 0:
                    raise
                await asyncio.sleep(min(2, remaining))
                # Recheck the original issue, membership and lease; never turn a
                # revoked identity or an SSR refusal into a projection retry.
                await self.context.verify()
                if datetime.now(UTC) >= deadline:
                    raise
                operation, target = self.context.operation, self.context.target

    def objects(self, operation, target, plan):
        # Capacity accounting never adopts or reports agent-created workload UIDs.
        return ()

    def approved_workload(self, operation, target, plan):
        return super().objects(operation, target, plan)

    def require_dedicated_node_authority(self, target):
        from app.services.management_nodes import eligible

        if eligible(target) and getattr(self, "provider", None) is not None:
            return
        super().require_dedicated_node_authority(target)

    async def request(
        self, operation, target, method, path, *, body=None, headers=None
    ):
        # SelfSubjectReview is the existing namespace-member identity check,
        # expressed as POST by Kubernetes; it persists no workload or fleet object.
        identity_review = (
            target.get("membership_credential") is not None
            and method == "POST"
            and path == "/apis/authentication.k8s.io/v1/selfsubjectreviews"
            and body
            == {"apiVersion": "authentication.k8s.io/v1", "kind": "SelfSubjectReview"}
        )
        # The original issue worker owns workload changes. No other POST or
        # caller-supplied headers can use this observation adapter.
        if ((method != "GET" or body is not None) and not identity_review) or headers:
            raise OperationRefused("direct API Kubernetes access is observation-only")
        if target.get("membership_credential") is not None:
            from app.services.management_nodes import eligible, owned_read, require
            from urllib.parse import parse_qs, urlsplit

            require(eligible(self.context.target))
            if target != self.context.target:
                if {
                    k: v for k, v in target.items() if k != "membership_credential"
                } == {
                    k: v
                    for k, v in self.context.target.items()
                    if k != "membership_credential"
                } and member_revision_pending(
                    self.context.target.get("membership_credential"),
                    target.get("membership_credential"),
                ):
                    raise MemberProjectionPending(
                        "namespace credential projection is rotating"
                    )
                require(False)
            if identity_review:
                await self.context.verify()
                return await Workspace.request(
                    self, operation, target, method, path, body=body
                )
            provider = getattr(self, "provider", None)
            if path.startswith("/api/v1/nodes/"):
                require(provider is not None)
                return await owned_read(provider, path.removeprefix("/api/v1/nodes/"))
            if path.startswith("/api/v1/nodes?"):
                require(provider is not None)
                query = parse_qs(urlsplit(path).query)
                require(
                    query
                    == {
                        "labelSelector": [
                            "superplane.ai/capacity=" + provider.plan.cluster_name
                        ],
                        "limit": ["17"],
                    }
                )
                nodes = []
                for index in range(provider.plan.data["node_count"]):
                    managed = await provider.managed(index)
                    if managed:
                        observed = await owned_read(provider, managed["InstanceId"])
                        if observed.status_code == 200:
                            nodes.append(observed.json())
                return httpx.Response(200, json={"items": nodes, "metadata": {}})
            # This adapter never authenticates to management with the Product
            # role. Workload reads retain the projected namespace member token.
            await self.context.verify()
            namespace = "/namespaces/" + target["namespace"] + "/"
            require(
                namespace in path
                and ".." not in path
                and "%" not in path.split("?", 1)[0]
            )
            return await Workspace.request(self, operation, target, method, path)
        await self.context.verify()
        binding = target["registered_binding"]
        if target["endpoint"].rstrip("/") == self.management_endpoint:
            raise OperationRefused("registered target is the management API")
        session = await self.context.session()

        def credentials():
            from superplane_bootstrap.closed_cleanup_kube import token
            from superplane_executor.registered_readiness import pinned_context

            name = binding["cluster_arn"].rsplit("/", 1)[1]
            cluster = session.client(
                "eks", region_name=binding["region"]
            ).describe_cluster(name=name)["cluster"]
            if (
                cluster["arn"] != binding["cluster_arn"]
                or cluster["endpoint"] != binding["endpoint"]
                or cluster["status"] != "ACTIVE"
                or cluster["createdAt"]
                != datetime.fromisoformat(binding["cluster_created_at"])
            ):
                raise OperationRefused("registered cluster identity changed")
            return token(
                session, SimpleNamespace(region=binding["region"], cluster_name=name)
            ), pinned_context(cluster["certificateAuthority"]["data"])

        bearer, tls = await asyncio.to_thread(credentials)
        async with httpx.AsyncClient(
            verify=tls, trust_env=False, follow_redirects=False, timeout=10
        ) as client:
            result = await client.get(
                target["endpoint"].rstrip("/") + path,
                headers={"Authorization": "Bearer " + bearer},
            )
        if len(result.content) > 4 * 2**20:
            raise OperationRefused("workspace response too large")
        return result


class IssueProvider(Provider):
    async def session_for(self, operation, plan):
        session = await self.context.session()
        return session, session._superplane_role_arn


class IssueFinalizer(Finalizer):
    def token_for(self, operation):
        # A request-local carrier, never an issued bearer or an HTTP argument.
        # authenticate below rechecks the real original issue and live SQL lease.
        return "current-issue-request"

    async def capture_cleanup(self, operation, target, plan, assessment):
        # This finite plan already contains approved teardown. No second staged
        # teardown proposal is needed after its complete absence observation.
        return None


class Context:
    """Request-local composition over existing authority and durable records."""

    def __init__(self, request, db, intent):
        self.request, self.db, self.intent = request, db, intent
        self.owner = deployment_operations.composition(request)
        self.original = deployment_operations.stored_preview(intent)
        self.source = self.original
        self.issue = dict(getattr(request.state, "issue_admission", {}) or {})
        self.operation = self.target = self.record = self.runtime = None
        self._session = None

    async def verify(self, operation_id=None, expected=None, *, require_active=False):
        from app.adapters.operation_dispatch import verification_reads

        started = time.monotonic()
        outcome = "failed"
        try:
            # No answer survives this call. All admission, membership, approval,
            # lease and cancellation checks below still execute at every phase.
            with verification_reads():
                result = await self._verify(
                    operation_id, expected, require_active=require_active
                )
            outcome = "verified"
            return result
        finally:
            logger.info(
                "execution verification: stage=current_authority operation_id=%s duration_ms=%.1f outcome=%s",
                getattr(self.record, "operation_id", operation_id),
                (time.monotonic() - started) * 1000,
                outcome,
            )

    async def _verify(self, operation_id=None, expected=None, *, require_active=False):
        from superplane_executor.registered_target import require_current

        from app.services.compute_connection import from_operation
        from app.services.issue_admission import candidate

        if (
            not self.issue
            or self.original.request.parameters.get("registered_execution_mode")
            != "issue-agent"
        ):
            raise OperationRefused("original issue execution is required")
        await candidate(
            self.request,
            self.db,
            compute_connection=from_operation(self.original.request),
        )
        current = self.request.state.issue_admission
        if deployment_operations.stored_preview(self.intent) != self.source:
            raise OperationRefused("original deployment intent changed")
        if (
            any(
                current.get(key) != self.issue.get(key)
                for key in (
                    "subject",
                    "user_id",
                    "adp_org_id",
                    "product_run_id",
                    "org_id",
                    "workspace_id",
                    "compute_connection",
                )
            )
            or self.original.request.parameters.get("product_run_id")
            != current["product_run_id"]
        ):
            raise OperationRefused("original issue execution identity changed")
        principal = await GrantBackedAuthority(async_session_factory).resolve(
            org_id=str(self.intent.org_id),
            workspace_id=str(self.intent.workspace_id),
            permission="workspace:provision",
        )
        if principal is None or principal.subject != current["subject"]:
            raise OperationRefused("current workspace execution authority refused")
        async with self.owner.domain_connect() as domain:
            binding, member_target = await require_current(
                domain,
                self.original.request,
                org_id=str(self.intent.org_id),
                workspace_id=str(self.intent.workspace_id),
                with_membership=True,
            )
            registration = await domain.fetchrow(
                "SELECT * FROM controller_deployment_operations WHERE deployment_id=$1 AND org_id=$2 AND workspace_id=$3 "
                "ORDER BY CASE WHEN action='teardown' THEN 0 ELSE 1 END LIMIT 1",
                str(self.intent.id),
                str(self.intent.org_id),
                str(self.intent.workspace_id),
            )
        if registration is None:
            raise OperationRefused("original deployment admission unavailable")
        async with self.owner.operation_connect() as connection:
            record = await OperationStore().get(
                connection, principal, registration["operation_id"]
            )
            budget = await connection.fetchrow(
                "SELECT * FROM harness_approval_consumption WHERE operation_id=$1",
                registration["operation_id"],
            )
            cancelled = await connection.fetchval(
                "SELECT cancel_requested_at IS NOT NULL FROM harness_operations WHERE operation_id=$1",
                registration["operation_id"],
            )
            lease = await read_lease(
                connection, operation_id=registration["operation_id"]
            )
        approval_id = self.intent.controller_approval_id
        if (
            registration["action"] == "teardown"
            and record is not None
            and budget is not None
        ):
            from superplane_executor.cleanup_binding import source_for, validate
            from harness_jobs.identity import decode_payload

            teardown = record.admitted_request()
            async with (
                self.owner.domain_connect() as domain,
                self.owner.operation_connect() as shared,
            ):
                source = await source_for(
                    domain,
                    operation_connection=shared,
                    org_id=principal.org_id,
                    workspace_id=principal.workspace_id,
                    deployment_id=str(self.intent.id),
                    source_id=registration["source_operation_id"],
                )
                if decode_payload(source["request_payload"]) != self.source.request:
                    raise OperationRefused("teardown source changed")
                await validate(
                    domain,
                    source,
                    teardown,
                    operation_connection=shared,
                    approval_id=budget["approval_id"],
                    require_binding=True,
                )
            if (
                teardown.action != "teardown"
                or registration["plan_digest"] != record.plan_digest
                or registration["request_id"] != teardown.idempotency_key
                or registration["allocation_id"]
                != self.source.request.parameters["allocation_id"]
            ):
                raise OperationRefused("teardown registration changed")
            self.original = replace(self.source, request=teardown)
            approval_id = budget["approval_id"]
        if (
            record is None
            or budget is None
            or record.admitted_request() != self.original.request
            or budget["plan_digest"] != record.plan_digest
            or budget["approval_id"] != approval_id
            or (not record.is_terminal and budget["reservation_state"] != "confirmed")
            or (not record.is_terminal and cancelled)
        ):
            raise OperationRefused("original approval, budget or execution changed")
        self.terminal = record.is_terminal
        if require_active and self.terminal:
            raise OperationRefused("original execution is terminal")
        if not self.terminal:
            await require_current_approval(
                org_id=self.intent.org_id,
                workspace_id=self.intent.workspace_id,
                request=self.original.request,
                approval_id=approval_id,
            )
        if operation_id is not None and operation_id != record.operation_id:
            raise OperationRefused("execution operation identity differs")
        if self.operation is not None and not self.terminal:
            old = self.operation.grant.lease
            if (
                lease is None
                or lease.operation_id != old.operation_id
                or (lease.holder, lease.attempt_id, lease.fence_token)
                != (
                    old.holder,
                    old.attempt_id,
                    old.fence_token,
                )
            ):
                raise OperationRefused("original execution lease changed")
            async with (
                self.owner.operation_connect() as connection,
                connection.transaction(),
            ):
                if not await lock_lease(connection, lease):
                    raise OperationRefused("original execution lease expired")
        if lease is not None and lease.holder != principal.subject:
            raise OperationRefused("another executor owns this operation")
        self.principal, self.record, self.budget, self.lease = (
            principal,
            record,
            budget,
            lease,
        )
        self.target = {
            **self.original.deployment_target,
            "domain_org_id": str(self.intent.org_id),
            "namespace_uid": binding["namespace_uid"],
            "registered_binding": binding,
            **member_target,
        }
        if lease is not None:
            self.operation = VerifiedOperation(
                ExecutionGrant(principal, lease),
                record.job_id,
                record.plan_digest,
                record.request_payload,
                budget["reservation_state"],
                budget["max_resource_units"],
                budget["max_runtime_seconds"],
                budget["max_cost_micros"],
            )
            Plan.read(self.operation, self.target)
        return self.operation, self.target, principal.subject, self.issue

    async def authenticate(self, carrier):
        if carrier != "current-issue-request":
            raise OperationRefused("request-local inventory authority required")
        await self.verify()
        return self.operation.grant

    async def session(self):
        if self._session is None:
            from app.adapters.issue_provider_session import aws_session

            binding = self.target["registered_binding"]
            self._session = await aws_session(
                self.request,
                credential_id=binding["credential_reference_id"],
                account_id=binding["aws_account_id"],
                region=binding["region"],
                role_arn=binding["role_arn"],
            )
        return self._session

    async def deliver(self, envelope):
        # Existing outbox marks delivered only after this durable original-run
        # lease exists. This callback never submits provider work.
        if (
            envelope.operation_id != self.record.operation_id
            or envelope.request_payload != self.record.request_payload
        ):
            raise OperationRefused("direct delivery identity changed")
        async with self.owner.operation_connect() as connection:
            self.lease = await acquire(
                connection,
                operation_id=envelope.operation_id,
                holder=self.principal.subject,
                attempt_id=self.record.attempt_id,
                duration=LEASE_DURATION,
            )
        return True

    async def activate(self):
        await self.verify()
        if self.terminal:
            return
        async with self.owner.operation_connect() as connection:
            row = await connection.fetchrow(
                "SELECT delivered_at FROM harness_dispatch_outbox WHERE operation_id=$1",
                self.record.operation_id,
            )
            if row is None:
                raise OperationRefused("original dispatch journal unavailable")
            if row["delivered_at"] is None:
                await DispatchOutbox().drain_once(
                    connection, self, limit=1, operation_ids=(self.record.operation_id,)
                )
            row = await connection.fetchrow(
                "SELECT delivered_at FROM harness_dispatch_outbox WHERE operation_id=$1",
                self.record.operation_id,
            )
            if row is None or row["delivered_at"] is None:
                raise OperationRefused("direct delivery was not recorded")
            lease = await read_lease(connection, operation_id=self.record.operation_id)
            if lease is None or lease.holder != self.principal.subject:
                raise OperationRefused("original issue does not hold execution")
            self.lease = await renew(connection, lease, duration=LEASE_DURATION)
        await self.verify()
        self.runtime = OperationExecutor(
            self.operation.grant.lease, connect=self.owner.operation_connect
        )

    async def journal(self, *, source=False):
        async with self.owner.domain_connect() as connection:
            return [
                dict(row)
                for row in await connection.fetch(
                    "SELECT * FROM controller_provider_requests WHERE operation_id=$1 AND org_id=$2 AND workspace_id=$3 ORDER BY CASE WHEN operation_kind='launch' THEN 0 ELSE 1 END",
                    self.original.request.parameters.get(
                        "controller_source_operation_id", self.record.operation_id
                    )
                    if source
                    else self.record.operation_id,
                    str(self.intent.org_id),
                    str(self.intent.workspace_id),
                )
            ]


async def heartbeat(request, db, org_id, workspace_id, deployment_id, operation_id):
    """Renew this run's existing lease, without dispatching or observing providers.

    All workload kinds share this path. The runtime sends heartbeats independently
    of model calls, shell commands and workload monitoring. Approval, cancellation,
    source identity, fencing and the original runtime deadline still apply.
    """
    require_configured()
    if operation_id is None:
        raise OperationRefused("heartbeat requires the original operation identity")
    intent = await db.scalar(
        select(Deployment).where(
            Deployment.id == deployment_id,
            Deployment.org_id == org_id,
            Deployment.workspace_id == workspace_id,
        )
    )
    if intent is None:
        raise OperationRefused("deployment is not available in this workspace")
    context = Context(request, db, intent)
    await context.verify(operation_id=str(operation_id))
    if context.terminal:
        return {
            "operation_id": context.record.operation_id,
            "operation_state": context.record.state.value,
        }
    if context.lease is None:
        raise OperationRefused("heartbeat cannot start an execution")
    async with context.owner.operation_connect() as connection:
        lease = await renew(connection, context.lease, duration=LEASE_DURATION)
    logger.info(
        "execution heartbeat: operation_id=%s expires_at=%s runtime_deadline=%s",
        lease.operation_id,
        lease.expires_at.isoformat(),
        lease.runtime_deadline.isoformat(),
    )
    return {
        "operation_id": lease.operation_id,
        "operation_state": context.record.state.value,
        "lease_expires_at": lease.expires_at.isoformat(),
        "runtime_deadline": lease.runtime_deadline.isoformat(),
    }


async def execute(request, db, org_id, workspace_id, deployment_id, action=None):
    require_configured()
    intent = await db.scalar(
        select(Deployment).where(
            Deployment.id == deployment_id,
            Deployment.org_id == org_id,
            Deployment.workspace_id == workspace_id,
        )
    )
    if intent is None:
        raise OperationRefused("deployment is not available in this workspace")
    context = Context(request, db, intent)
    await context.activate()
    if context.terminal:
        return await terminal_report(context)
    if context.original.request.parameters.get("provider") == "nebius":
        from app.services.nebius_execution import execute as execute_nebius

        return await execute_nebius(context, action)
    if (
        context.original.request.parameters.get("registered_bootstrap")
        == "skypilot-hybrid"
    ):
        from app.services.aws_hybrid_execution import execute as execute_aws_hybrid

        return await execute_aws_hybrid(context, action)
    sky = SkyPilot(
        settings.superplane_direct_skypilot_url,
        settings.superplane_direct_skypilot_token_file,
        client=httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False),
    )
    provider = IssueProvider(
        sky=sky,
        workspace=IssueWorkspace(context),
        domain_pool=SimpleNamespace(acquire=context.owner.domain_connect),
        execution_pool=SimpleNamespace(acquire=context.owner.operation_connect),
    )
    provider.context = context
    provider.registry = context
    finalizer = IssueFinalizer(provider, context)
    plan = Plan.read(context.operation, context.target)
    try:
        # Serialize competing original-run HTTP calls; never resubmit an intent
        # whose SkyPilot reply was lost. The lock is not held across agent waits.
        async with context.owner.operation_connect() as lock:
            locked = await lock.fetchval(
                "SELECT pg_try_advisory_lock(hashtextextended($1,0))",
                "harness-provider-dispatch:" + context.record.operation_id,
            )
            if not locked:
                raise OperationRefused(
                    "original issue execution call is already active"
                )
            try:
                if action is not None:
                    await submit(context, provider, plan, action)
                rows = await context.journal()
                observations = []
                for row in rows:
                    if row["request_id"] is None:
                        observations.append(
                            {
                                "action": "down"
                                if row["operation_kind"] == "delete_cluster"
                                else row["operation_kind"],
                                "request_id": None,
                                "status": "UNKNOWN",
                            }
                        )
                        continue
                    status = await sky.status(row["request_id"])
                    observations.append(
                        {
                            "action": "down"
                            if row["operation_kind"] == "delete_cluster"
                            else row["operation_kind"],
                            "request_id": row["request_id"],
                            "status": status,
                        }
                    )
                    await observe(context, provider, plan, row, status)
                from app.services.failed_launch import reconcile_empty

                zero_failed = await reconcile_empty(
                    context, provider, finalizer, plan, rows, observations
                )
                if any(
                    item["status"] in {"SUCCEEDED", "FAILED", "CANCELLED"}
                    for item in observations
                ):
                    assessment = await finalizer(context.operation.grant, {})
                    if assessment is not None and assessment.may_mark_released:
                        from app.services.direct_settlement import settle

                        await settle(
                            context,
                            state=OperationState.FAILED
                            if zero_failed
                            else OperationState.SUCCEEDED,
                            detail="original failed launch cleaned up with verified empty allocation"
                            if zero_failed
                            else "direct capacity plan completed with verified allocation absence",
                        )
                known = await finalizer.known(
                    context.operation.grant.lease,
                    context.original.request.parameters["allocation_id"],
                )
                from superplane_executor.node_inventory import KIND, decode

                return {
                    "deployment_id": str(intent.id),
                    "operation_id": context.record.operation_id,
                    "cluster_name": plan.cluster_name,
                    "requests": observations,
                    "workload_kind": intent.workload_kind,
                    "operation_state": ("failed" if zero_failed else "succeeded")
                    if getattr(context, "settled", False)
                    else context.record.state.value,
                    "cleanup_confirmed": bool(getattr(context, "settled", False)),
                    "budget_released": bool(getattr(context, "budget_released", False)),
                    "target": {
                        key: context.target["registered_binding"][key]
                        for key in (
                            "cluster_arn",
                            "endpoint",
                            "namespace",
                            "region",
                            "credential_reference_id",
                            "role_arn",
                        )
                    },
                    "workload": provider.workspace.approved_workload(
                        context.operation, context.target, plan
                    ),
                    "nodes": [
                        decode(ref)
                        for ref, resource in known.items()
                        if resource.kind == KIND
                    ],
                }
            finally:
                await lock.execute(
                    "SELECT pg_advisory_unlock(hashtextextended($1,0))",
                    "harness-provider-dispatch:" + context.record.operation_id,
                )
    finally:
        await sky.aclose()


async def submit(context, provider, plan, action):
    if action not in {"launch", "down"}:
        raise OperationRefused("unsupported direct capacity action")
    kind = "delete_cluster" if action == "down" else "launch"
    rows = await context.journal()
    if any(row["operation_kind"] == kind for row in rows):
        return
    await context.verify()
    steps = admitted_steps(context.record)
    selected = next((step for step in steps if step.operation_kind == kind), None)
    if selected is None:
        raise OperationRefused("capacity action is not approved")
    if action == "down":
        launch = next((row for row in rows if row["operation_kind"] == "launch"), None)
        if launch is None or not launch["request_id"]:
            raise OperationRefused("original launch is unresolved; do not resubmit")
        if await provider.sky.status(launch["request_id"]) in {
            "PENDING",
            "WAITING",
            "RUNNING",
        }:
            raise OperationRefused(
                "original launch is still active; observe before teardown"
            )
    else:
        await provider.cloud(context.operation, plan)
        await provider.workspace.verify(context.operation, context.target)
        if await provider.instances(context.operation, plan):
            raise OperationRefused("original capacity already exists")
    key = step_key(context.record, selected)
    async with context.owner.operation_connect() as connection:
        if await read_call(connection, idempotency_key=key) is not None:
            raise OperationRefused(
                "provider intent already exists; original outcome is unresolved"
            )
    await complete_submission(
        lambda: submit_capacity(context, provider, plan, selected, action, key),
        deadline=min(
            context.operation.grant.lease.expires_at,
            plan.operation_deadline(context.operation),
        ),
    )


async def submit_capacity(context, provider, plan, selected, action, key):
    """Finish the original intent and handle before releasing request resources."""
    kind = "delete_cluster" if action == "down" else "launch"
    call = await context.runtime.record_intent(
        idempotency_key=key,
        provider=selected.provider,
        operation_kind=kind,
        target=selected.target,
    )
    if action == "launch":
        async with context.owner.domain_connect() as connection:
            inserted = await connection.fetchval(
                "INSERT INTO controller_capacity(org_id,workspace_id,cluster_name,state) VALUES($1,$2,$3,'creating') ON CONFLICT DO NOTHING RETURNING cluster_name",
                call.org_id,
                call.workspace_id,
                plan.cluster_name,
            )
        if inserted is None:
            raise OperationRefused("capacity journal already exists")
    await provider.remember(call, plan)
    await context.verify()
    if action == "launch":
        body = {
            "task": plan.task(context.operation),
            "cluster_name": plan.cluster_name,
            "retry_until_up": False,
            "down": True,
            "idle_minutes_to_autostop": 0,
            "env_vars": plan.request_environment,
        }
        overrides = launch_overrides(plan)
        if overrides is not None:
            body["override_skypilot_config"] = overrides
    else:
        body = {
            "cluster_name": plan.cluster_name,
            "purge": False,
            "env_vars": plan.request_environment,
        }
    request_id = await provider.sky.submit("/" + action, body)
    await provider.remember(call, plan, request_id)


async def observe(context, provider, plan, row, status):
    if status in {"PENDING", "WAITING", "RUNNING"}:
        return
    async with context.owner.operation_connect() as connection:
        call = await read_call(connection, idempotency_key=row["idempotency_key"])
    if call is None:
        raise OperationRefused("original provider intent unavailable")
    if call.stage.value == "intended":
        if status != "SUCCEEDED":
            # Failure can still leave resources. Preserve their owned inventory
            # so the original agent can stop and clean up without claiming that
            # launch succeeded or that its budget was unused.
            return
        instances = await provider.instances(context.operation, plan)
        if (
            row["operation_kind"] == "launch"
            and len(instances) != plan.data["node_count"]
        ):
            return
        if row["operation_kind"] == "delete_cluster" and instances:
            return
        await context.verify()
        await context.runtime.observe(
            idempotency_key=row["idempotency_key"],
            outcome=CallOutcome.SUCCEEDED,
            detail="exact SkyPilot request and AWS capacity observed",
            provider_ref=plan.resource_reference(
                "instance", instances[0]["InstanceId"], instances[0]["SuperplaneRegion"]
            )
            if row["operation_kind"] == "launch"
            else None,
        )


async def terminal_report(context):
    from app.services.direct_settlement import deliver

    budget_released = await deliver(context)
    async with context.owner.domain_connect() as connection:
        accounting = await connection.fetchval(
            "SELECT observation FROM controller_execution_accounting "
            "WHERE operation_id=$1 AND org_id::text=$2 AND workspace_id::text=$3",
            context.record.operation_id,
            context.record.org_id,
            context.record.workspace_id,
        )
    if isinstance(accounting, str):
        accounting = json.loads(accounting)
    accounting = accounting if isinstance(accounting, dict) else {}
    failed_launch = accounting.get(
        "aws_hybrid_execution"
        if context.original.request.parameters.get("provider") == "aws"
        else "nebius_execution",
        {},
    ).get("failed_launch_cleanup", {})
    rows = await context.journal()
    requests = []
    async with context.owner.operation_connect() as connection:
        for row in rows:
            call = await read_call(connection, idempotency_key=row["idempotency_key"])
            requests.append(
                {
                    "action": "down"
                    if row["operation_kind"] == "delete_cluster"
                    else row["operation_kind"],
                    "request_id": row["request_id"],
                    "status": "SUCCEEDED"
                    if call and call.outcome is CallOutcome.SUCCEEDED
                    else "FAILED"
                    if (
                        call
                        and call.outcome is CallOutcome.ABSENT
                        and row["operation_kind"] == "launch"
                        and (
                            row["request_id"] == failed_launch.get("request_id")
                            or (
                                context.record.state is OperationState.FAILED
                                and accounting.get("zero_resource_failure") is True
                            )
                        )
                    )
                    else "UNKNOWN",
                }
            )
    return {
        "deployment_id": str(context.intent.id),
        **(
            {"management_namespace": True}
            if context.target.get("membership_credential") is not None
            else {}
        ),
        "operation_id": context.record.operation_id,
        "operation_state": context.record.state.value,
        "budget_released": budget_released,
        "cleanup_confirmed": accounting.get("inventory_complete") is True
        and accounting.get("may_mark_released") is True,
        "cluster_name": rows[0]["cluster_name"] if rows else None,
        "requests": requests,
        "workload_kind": context.intent.workload_kind,
        "workload": [],
        "nodes": [],
        "target": {
            key: context.target["registered_binding"][key]
            for key in (
                "cluster_arn",
                "endpoint",
                "namespace",
                "region",
                "credential_reference_id",
                "role_arn",
            )
        },
    }
