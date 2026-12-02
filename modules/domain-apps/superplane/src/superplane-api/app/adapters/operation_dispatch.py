"""Deliver admitted domain outbox rows to the protected ADP operation producer."""

import asyncio
import contextvars
import copy
import json
import logging
import re
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import urlsplit

import botocore.session
import httpx
from asyncpg.exceptions import UndefinedTableError
from harness_jobs.identity import (
    REQUIRED_PERMISSION,
    ResolvedPrincipal,
    decode_payload,
    payload_digest,
)
from harness_jobs.outbox import DispatchOutbox
from harness_jobs.recovery import request_cancellation

from app.adapters.iam_signing import signed_headers
from app.operation_activation import dispatch_enabled

logger = logging.getLogger(__name__)
PREFIX = "/internal/v1/controller-execution"

# One current verification can traverse the same identity/issue readers several
# times. Reuse only identical upstream reads within that verification; a later
# phase (including the final provider-effect check) always starts empty.
_verification_reads = contextvars.ContextVar(
    "superplane_verification_reads", default=None
)
_VERIFICATION_ROUTES = frozenset({"/issue-admission", "/current-identity"})


@contextmanager
def verification_reads():
    scope = SimpleNamespace(owner=asyncio.current_task(), active=True, answers={})
    token = _verification_reads.set(scope)
    try:
        yield
    finally:
        scope.active = False
        scope.answers.clear()
        _verification_reads.reset(token)


# Candidate selection reads only the shared authority. Domain registration and
# budget remain independent owner reads before dispatch; Gateway rechecks both
# current authority and lease eligibility before queue publication.
#
# Was (2026-11-17): neither branch below checked the lease's own attempts
# ceiling, unlike harness_jobs.leases.grant()'s acquisition path, which
# refuses once attempts>=max_attempts (ATTEMPTS_EXHAUSTED). This recovery
# sweep bypasses grant() and dispatches straight to Gateway's HTTP producer,
# so an operation whose lease was already at its ceiling (confirmed live:
# 6eac3a5a at attempts=4/max_attempts=5, holder unset) would still be
# resent on recover_once's very next sweep -- unbounded, since this path
# never increments attempts either. No existing test exercised attempts
# here at all, confirming the ceiling was never actually enforced on this
# path. Excluding an exhausted lease here does not end its recovery (that
# still needs a real decision elsewhere), but it stops this sweep from
# resending something recover_once's own completion contract already
# considers to have run out of permitted tries.
_RECOVERABLE = """
SELECT o.*, a.approval_id, a.reservation_id, a.reservation_state,
       a.max_resource_units, a.max_runtime_seconds, a.max_cost_micros,
       CASE WHEN l.holder IS NULL THEN 'execution' ELSE 'recovery' END AS mode
FROM harness_operations o
JOIN harness_approval_consumption a ON a.operation_id=o.operation_id
 AND a.org_id=o.org_id AND a.workspace_id=o.workspace_id AND a.plan_digest=o.plan_digest
JOIN harness_dispatch_outbox b ON b.operation_id=o.operation_id
LEFT JOIN harness_operation_leases l ON l.operation_id=o.operation_id
WHERE a.reservation_state IN ('confirmed','retained','released')
 AND COALESCE(o.request_payload::jsonb->'parameters'->>'registered_execution_mode','') <> 'issue-agent'
 AND l.closed_at IS NULL
 AND (l.attempts IS NULL OR l.max_attempts IS NULL OR l.attempts<l.max_attempts)
 AND ((l.holder IS NOT NULL AND (l.expires_at<=clock_timestamp()
                               OR l.runtime_deadline<=clock_timestamp()))
      OR (l.holder IS NULL AND b.delivered_at IS NOT NULL
          AND b.abandoned_at IS NULL AND o.state IN ('pending','running')
          AND o.cancel_requested_at IS NULL AND NOT o.cleanup_required
          AND a.reservation_state='confirmed'))
"""


class ProducerRefusedError(Exception):
    """The registered producer explicitly denied this request."""


def _dispatch_receipt_problems(data, request, policy):
    """Names of every check a `/dispatch` receipt fails; empty when it is valid.

    Same acceptance rule as before -- a receipt is accepted only when this is
    empty -- but each failed check is named so a rejection is diagnosable.
    """
    if not isinstance(data, dict):
        return ["receipt_not_object"]
    problems = [
        f"{key}_mismatch" for key, value in request.items() if data.get(key) != value
    ]
    if data.get("version") != 1:
        problems.append("version")
    if data.get("domain_org_id") != request["org_id"]:
        problems.append("domain_org_id")
    if data.get("adp_org_id") != policy.adp_org_id:
        problems.append("adp_org_id")
    if data.get("status") != "pending":
        problems.append(f"status={data.get('status')!r}")
    invocation_id = data.get("invocation_id")
    if not isinstance(invocation_id, str) or not invocation_id:
        problems.append("invocation_id")
    elif data.get("principal") != invocation_id + "#1":
        problems.append("principal")
    try:
        deadline = datetime.fromisoformat(data["not_after"])
    except (KeyError, ValueError, TypeError):
        problems.append("not_after_unparseable")
    else:
        if deadline.tzinfo is None:
            problems.append("not_after_naive")
        elif deadline <= datetime.now(UTC):
            problems.append("not_after_expired")
    return problems


class ProducerTransport:
    """API workload IAM identity only; execution tokens are never producer inputs."""

    def __init__(self, endpoint, region, *, session=None, client=None):
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("operation producer requires an explicit HTTPS endpoint")
        match = re.fullmatch(
            r"[a-z0-9]+\.execute-api\.([a-z0-9-]+)\.amazonaws\.com(?:\.cn)?",
            parsed.hostname,
        )
        self.region = region or (match.group(1) if match else "")
        if not self.region:
            raise ValueError("operation producer requires an explicit signing region")
        self.endpoint = endpoint.rstrip("/")
        self.session = session or botocore.session.get_session()
        self.client = client or httpx.AsyncClient(
            timeout=10, follow_redirects=False, trust_env=False
        )

    def _headers(self, url, encoded):
        credentials = self.session.get_credentials()
        if credentials is None:
            raise RuntimeError("operation producer IAM identity unavailable")
        return signed_headers(credentials, url, encoded, self.region)

    def can_sign(self):
        return bool(
            self._headers(self.endpoint + PREFIX + "/current-identity", b"{}").get(
                "Authorization"
            )
        )

    async def post(self, route, payload, *, distinguish_denial=False):
        url = self.endpoint + PREFIX + route
        encoded = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()
        scope = _verification_reads.get()
        reads = (
            scope.answers
            if scope is not None
            and scope.active
            and scope.owner is asyncio.current_task()
            and route in _VERIFICATION_ROUTES
            else None
        )
        key = (self, route, encoded, distinguish_denial)
        if reads is not None and key in reads:
            return copy.deepcopy(reads[key])
        started = time.monotonic()
        outcome = "failed"
        try:
            headers = await asyncio.to_thread(self._headers, url, encoded)
            response = await self.client.post(url, content=encoded, headers=headers)
            outcome = str(response.status_code)
        finally:
            if reads is not None:
                logger.info(
                    "execution verification upstream: stage=%s duration_ms=%.1f outcome=%s",
                    route,
                    (time.monotonic() - started) * 1000,
                    outcome,
                )
        if distinguish_denial and response.status_code == 403:
            raise ProducerRefusedError("operation producer refused")
        if response.status_code != 200 or len(response.content) > 65536:
            # TEMPORARY diagnostic (2026-11-19): this collapsed every non-200
            # status (401/403/409/429/500/503/...) and an oversized body into
            # one RuntimeError with no status code or body, which is why
            # recover_once's "operation producer refused or unavailable" gave
            # no signal at all about what the gateway's /dispatch actually
            # said. Log the real status and a bounded body excerpt; the raised
            # exception is unchanged. Remove once root-caused.
            logger.warning(
                "operation producer post refused: route=%s status_code=%s body_len=%s body_excerpt=%r",
                route,
                response.status_code,
                len(response.content),
                b"<redacted issue admission>"
                if route == "/issue-admission"
                else response.content[:2000],
            )
            raise RuntimeError("operation producer refused or unavailable")
        value = response.json()
        if not isinstance(value, dict):
            raise RuntimeError("operation producer response is invalid")
        if reads is not None:
            reads[key] = copy.deepcopy(value)
        return value

    async def aclose(self):
        await self.client.aclose()


class OperationDispatcher:
    # A dispatched attempt needs real wall-clock time to run its full sequence
    # (pod schedule, bootstrap, task/acquire, do work) before it can be judged
    # stuck. Without a floor here, recover_once's 5s loop interval republishes
    # a fresh attempt for the same operation on every single pass while an
    # earlier attempt is still outstanding -- observed in production
    # (2026-11-15/16) as both unbounded SQS queue growth (hundreds of duplicate
    # messages within an hour) and, once a worker actually reached /bootstrap,
    # a losing race against its own operation's next republished attempt. This
    # is a per-process, best-effort throttle: it bounds how often any single
    # operation is retried, not a durable claim or a correctness guarantee.
    RECOVERY_COOLDOWN_SECONDS = 90

    def __init__(
        self,
        connect,
        transport,
        *,
        domain_connect=None,
        policy_for=None,
        interval=5,
        enabled=True,
        settlement_delivery=None,
        result_delivery=None,
    ):
        self.connect, self.transport, self.policy_for = connect, transport, policy_for
        self.domain_connect = domain_connect
        self.outbox = DispatchOutbox()
        if type(enabled) is not bool:
            raise ValueError("operation dispatch enabled must be a boolean")
        self.enabled = enabled
        self.interval = interval
        self.settlement_delivery = settlement_delivery
        self.result_delivery = result_delivery
        self._task = None
        self._settlement_task = None
        self._recovery_cursor = ""
        self._dispatch_cursor = ""
        self._recent_recovery_dispatch: dict[str, float] = {}

    def _recently_dispatched(self, operation_id: str) -> bool:
        last = self._recent_recovery_dispatch.get(operation_id)
        if last is None:
            return False
        if time.monotonic() - last >= self.RECOVERY_COOLDOWN_SECONDS:
            del self._recent_recovery_dispatch[operation_id]
            return False
        return True

    def _mark_dispatched(self, operation_id: str) -> None:
        self._recent_recovery_dispatch[operation_id] = time.monotonic()
        # Bounded: a long-running process must not grow this dict without limit
        # as distinct operations churn through recovery over days of uptime.
        if len(self._recent_recovery_dispatch) > 1000:
            oldest = min(
                self._recent_recovery_dispatch, key=self._recent_recovery_dispatch.get
            )
            del self._recent_recovery_dispatch[oldest]
            # #10264 diagnostic: this eviction was completely silent, so a dict
            # that is actually hitting the 1000-entry cap -- one of the three
            # hypotheses #10264 asks to distinguish between live -- left no
            # trace that it had. If `evicted` below is ever the SAME operation
            # id this process just marked (i.e. this process's own dict somehow
            # exceeds 1000 live operations), or this line recurs often in a dev
            # environment that should not plausibly have 1000 distinct
            # recoverable operations, that is this hypothesis confirmed live.
            logger.warning(
                "Operation recovery cooldown entry evicted (1000-entry cap): "
                "operation_id=%s dict_size=%s",
                oldest,
                len(self._recent_recovery_dispatch) + 1,
            )

    async def _policy(self, org_id):
        if self.policy_for is not None:
            return self.policy_for(org_id)
        # Organization transport identity is canonical installed state, not a
        # workspace lifecycle profile. Workload-only installations use it too.
        async with self.domain_connect() as connection:
            adp_org_id = await connection.fetchval(
                "SELECT adp_org_id FROM organizations WHERE id::text=$1", org_id
            )
        if not adp_org_id:
            raise RuntimeError("operation organization binding unavailable")
        return SimpleNamespace(adp_org_id=adp_org_id)

    async def _domain_registration(self, row):
        workspace, _reason = await self._domain_registration_with_reason(row)
        return workspace

    async def _domain_registration_with_reason(self, row):
        """`(workspace, None)` when registered, else `(None, reason)`.

        The reason exists only for logging. Every caller that gates dispatch on
        registration used to see a bare ``None`` -- indistinguishable between "no
        domain database configured", "the workspace row is missing" and "the
        workspace exists but does not name this operation" -- so an operation held
        back here forever left nothing in the logs saying which.
        """
        if self.domain_connect is None:
            return None, "no domain database configured"
        async with self.domain_connect() as connection:
            workspace = await connection.fetchrow(
                "SELECT w.*, d.adp_org_id FROM workspaces w "
                "JOIN organizations d ON d.id=w.org_id "
                "WHERE w.id::text=$1 AND w.org_id::text=$2",
                row["workspace_id"],
                row["org_id"],
            )
            if workspace is None:
                return None, "workspace not found for organization"
            if (
                row["action"] == "provision"
                and workspace["provisioning_operation_id"] == row["operation_id"]
            ) or (
                row["action"] == "teardown"
                and workspace["teardown_operation_id"] == row["operation_id"]
            ):
                return workspace, None
            if (
                row["action"] == "provision"
                and decode_payload(row["request_payload"]).parameters.get(
                    "lifecycle_phase"
                )
                == "prepare-partial-apply"
                and workspace["status"] == "Provisioning"
                and workspace["cluster_id"] is None
                and not workspace["is_default"]
                and await connection.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM workspace_partial_apply_preparations "
                    "WHERE operation_id=$1 AND org_id=$2 AND workspace_id=$3 AND plan_digest=$4 AND source_operation_id=$5)",
                    row["operation_id"],
                    row["org_id"],
                    row["workspace_id"],
                    row["plan_digest"],
                    workspace["provisioning_operation_id"],
                )
            ):
                return workspace, None
            if await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM controller_deployment_operations cd "
                "JOIN deployments d ON d.id::text=cd.deployment_id "
                "AND d.org_id::text=cd.org_id AND d.workspace_id::text=cd.workspace_id "
                "WHERE cd.operation_id=$1 AND cd.org_id=$2 AND cd.workspace_id=$3 AND cd.action=$4)",
                row["operation_id"],
                row["org_id"],
                row["workspace_id"],
                row["action"],
            ):
                return workspace, None
            if (
                workspace["status"] in ("Active", "active")
                and not workspace["is_default"]
                and await connection.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM workspace_lifecycle_control_operations "
                    "WHERE operation_id=$1 AND org_id=$2 AND workspace_id=$3 AND plan_digest=$4 "
                    "AND source_bootstrap_operation_id=$5 AND phase='prepare-retirement-access')",
                    row["operation_id"],
                    row["org_id"],
                    row["workspace_id"],
                    row["plan_digest"],
                    workspace["provisioning_operation_id"],
                )
            ):
                return workspace, None
        # `.get` because this string is diagnostic only: a reason must never be
        # the thing that raises.
        return None, (
            f"workspace does not name this {row['action']} operation "
            f"(status={workspace.get('status')}, "
            f"provisioning_operation_id={workspace.get('provisioning_operation_id')}, "
            f"teardown_operation_id={workspace.get('teardown_operation_id')})"
        )

    async def _budget_current(self, row):
        async with self.domain_connect() as connection:
            reservation = await connection.fetchrow(
                "SELECT * FROM operation_budget_reservations WHERE reservation_id=$1",
                row["reservation_id"],
            )
        return (
            reservation is not None
            and all(
                reservation[key] == row[key]
                for key in (
                    "job_id",
                    "attempt_id",
                    "org_id",
                    "workspace_id",
                    "max_resource_units",
                    "max_runtime_seconds",
                    "max_cost_micros",
                )
            )
            and reservation["state"]
            in (
                ("confirmed",)
                if row["mode"] == "execution"
                else ("confirmed", "retained", "released")
            )
        )

    async def _approval_expiry(self, row):
        """The expiry currently governing `row`'s bound approval, or `None`.

        The original `operation_approvals` row's `expires_at` is never edited once
        written (`operation_approvals.py`'s own comment: "the old approval row and
        expiry are never edited") -- a fresh decision is recorded as a new
        `operation_reauthorizations` row instead (`dispatch_recovery.py`'s resume
        flow). So the most recent accepted, unrevoked reauthorization for this
        operation supersedes the original when one exists; same precedence gateway's
        `domain_operation_approval._current_approval` already applies for the live
        admission path. `None` means no approval record was found at all, which this
        caller treats as "nothing to compare against" rather than "expired" -- an
        operation that reached dispatch at all already passed that gate once.

        Opens its own connection, matching every other per-row check here
        (`_domain_registration`, `_budget_current`, ...): nothing in this loop holds
        the reread connection open past the reread itself.

        `operation_approvals`/`operation_reauthorizations` are superplane-api's own
        SQLAlchemy models, not part of `harness_jobs`' shared schema (`schema.py`
        never creates them) -- confirmed by several existing PostgreSQL test
        fixtures in this suite (e.g. `test_controller_deployment_postgres.py`'s
        `runtime.publish`, `test_staged_cleanup_postgres.py`) that admit directly
        against `harness_jobs.admission` and never create either table at all. A
        missing table and a missing row answer this exact question the same way --
        "nothing to compare the operation's approval against" -- so both are treated
        identically rather than as two cases, one of which this fix would otherwise
        turn into an unhandled error on every recovery pass in those environments.
        """
        try:
            async with self.connect() as connection:
                reauth = await connection.fetchrow(
                    "SELECT expires_at FROM operation_reauthorizations "
                    "WHERE operation_id=$1 AND org_id=$2 AND workspace_id=$3 "
                    "AND result='allowed-once' AND NOT revoked "
                    "ORDER BY created_at DESC LIMIT 1",
                    row["operation_id"],
                    row["org_id"],
                    row["workspace_id"],
                )
                if reauth is not None:
                    return reauth["expires_at"]
                original = await connection.fetchrow(
                    "SELECT expires_at FROM operation_approvals WHERE approval_id=$1",
                    row["approval_id"],
                )
                if original is not None:
                    return original["expires_at"]
                # Child approvals are explicit derivations, not new human rows.
                # The normal sweep excludes issue-agent operations; retain the
                # correct boundary for callers inspecting their original expiry.
                child = await connection.fetchrow(
                    "SELECT LEAST(c.expires_at,p.deadline,a.expires_at) AS expires_at "
                    "FROM capacity_allocations c JOIN capacity_requests p "
                    "ON p.id=c.capacity_request_id AND p.org_id=c.org_id "
                    "AND p.workspace_id=c.workspace_id AND p.requester=c.requester "
                    "JOIN operation_approvals a ON a.approval_id=p.approval_id "
                    "AND a.org_id=p.org_id AND a.workspace_id=p.workspace_id "
                    "AND a.requester=p.requester AND a.plan_digest=p.plan_digest "
                    "WHERE c.id=$1 AND c.org_id=$2 AND c.workspace_id=$3 "
                    "AND c.request_digest=$4",
                    row["approval_id"],
                    row["org_id"],
                    row["workspace_id"],
                    row["plan_digest"],
                )
                return child["expires_at"] if child is not None else None
        except UndefinedTableError:
            return None

    async def _stop_expired_approval(self, row, expires_at):
        """Request cancellation for an operation whose bound approval has expired.

        Reuses `cancel_requested_at` -- recovery's own existing first-class
        mechanism (#5527) for "stop running this operation" -- through
        `request_cancellation`, rather than inventing a second one. The actor is the
        system, not a human: no one approved stopping retries on an operation whose
        human approval already lapsed, and none needs to, because this writes a
        request to stop, not a grant to spend. `request_cancellation`'s own
        `cancel_requested_at IS NULL` guard makes a second call against an
        already-flagged operation a no-op and return `False`, which is what lets the
        caller log the distinct ERROR line exactly once per operation instead of
        every 90s cooldown cycle the way the existing WARNING does.
        """
        principal = ResolvedPrincipal(
            row["org_id"],
            row["workspace_id"],
            "system:recover_once",
            frozenset({REQUIRED_PERMISSION}),
        )
        async with self.connect() as connection:
            return await request_cancellation(
                connection,
                operation_id=row["operation_id"],
                principal=principal,
                reason=f"approval expired before admission (expires_at={expires_at.isoformat()})",
            )

    async def _registration(self, row):
        request = decode_payload(row["request_payload"])
        if request.parameters.get("lifecycle_phase") == "prepare-partial-apply":
            from workspace_provisioning.partial_apply_request import registration_values

            if row.get("mode") == "recovery":
                from workspace_provisioning.partial_apply_recovery_registration import (
                    registration_values,
                )

            async with self.connect() as connection, self.domain_connect() as domain:
                await registration_values(
                    connection,
                    domain,
                    operation_id=row["operation_id"],
                    org_id=row["org_id"],
                    workspace_id=row["workspace_id"],
                )
            return True
        if request.parameters.get("lifecycle_phase") == "prepare-retirement-access":
            from workspace_provisioning.control_registry import registration_values

            async with (
                self.connect() as connection,
                self.domain_connect() as domain_connection,
            ):
                registered = await domain_connection.fetchrow(
                    "SELECT * FROM workspace_lifecycle_control_operations "
                    "WHERE operation_id=$1 AND org_id=$2 AND workspace_id=$3",
                    row["operation_id"],
                    row["org_id"],
                    row["workspace_id"],
                )
                if registered is None:
                    return False
                values = await registration_values(
                    connection,
                    domain_connection=domain_connection,
                    operation_id=row["operation_id"],
                    org_id=row["org_id"],
                    workspace_id=row["workspace_id"],
                    source_bootstrap_operation_id=registered[
                        "source_bootstrap_operation_id"
                    ],
                    request_id=registered["request_id"],
                )
            return all(registered[key] == value for key, value in values.items())
        deployment_id = request.parameters.get("controller_deployment_id")
        if deployment_id is None:
            return True
        from superplane_executor.deployment_registry import registration_values

        async with self.connect() as connection, self.domain_connect() as domain:
            values = await registration_values(
                domain,
                operation_connection=connection,
                operation_id=row["operation_id"],
                org_id=row["org_id"],
                workspace_id=row["workspace_id"],
                deployment_id=deployment_id,
            )
            registered = await domain.fetchrow(
                "SELECT * FROM controller_deployment_operations WHERE operation_id=$1",
                row["operation_id"],
            )
        return registered is not None and all(
            registered[key] == value for key, value in values.items()
        )

    async def verify_run(self, **identity):
        policy = await self._policy(identity["org_id"])
        data = await self.transport.post(
            "/verify-run", {"domain": "superplane", **identity}
        )
        if data.get("adp_org_id") != policy.adp_org_id:
            return None
        return data

    async def ready(self, org_id):
        try:
            policy = await self._policy(org_id)
            data = await self.transport.post(
                "/producer-readiness", {"domain": "superplane", "org_id": org_id}
            )
            return (
                data.get("version") == 1
                and data.get("ready") is True
                and data.get("domain") == "superplane"
                and data.get("org_id") == org_id
                and data.get("domain_org_id") == org_id
                and data.get("adp_org_id") == policy.adp_org_id
            )
        except Exception:
            return False

    async def binding_ready(self, org_id, expected):
        """A fresh installed-worker read is required before each lifecycle admission."""
        from datetime import UTC, datetime, timedelta

        if not self.enabled or not dispatch_enabled():
            return False
        try:
            policy = await self._policy(org_id)
            proof = await self.transport.post(
                "/binding-proof",
                {
                    "domain": "superplane",
                    "org_id": org_id,
                    **(
                        {"worker_mode": expected["worker_mode"]}
                        if "worker_mode" in expected
                        else {}
                    ),
                    **({"state": expected["state"]} if "state" in expected else {}),
                },
            )
            checked_at = datetime.fromisoformat(proof["checked_at"])
            now = datetime.now(UTC)
            return (
                proof.get("version") == 1
                and proof.get("installed") is True
                and proof.get("domain") == "superplane"
                and proof.get("org_id") == org_id
                and proof.get("adp_org_id") == policy.adp_org_id
                and checked_at.tzinfo is not None
                and now - timedelta(seconds=60) <= checked_at <= now
                and all(proof.get(key) == value for key, value in expected.items())
            )
        except Exception:
            return False

    async def _lifecycle_ready(self, row):
        from workspace_provisioning.artifacts import native_lifecycle_phase
        from workspace_provisioning.runtime_config import LifecycleRefused

        parameters = decode_payload(row["request_payload"]).parameters
        try:
            phase = native_lifecycle_phase(parameters)
        except LifecycleRefused:
            return False
        if phase is None:
            return True
        from app.operation_activation import (
            expected_lifecycle_binding,
            require_admission_enabled,
        )
        from app.services.provisioning import ProvisioningUnavailable

        try:
            require_admission_enabled(lifecycle=True)
            expected = expected_lifecycle_binding()
        except ProvisioningUnavailable:
            return False
        return await self.binding_ready(row["org_id"], expected)

    async def deliver(self, envelope):
        if not self.enabled or not dispatch_enabled():
            return False
        # Re-read the durable registration after claim. Creation admission commits
        # independently; a lost API transaction must not dispatch an orphan request.
        async with self.connect() as connection:
            row = await connection.fetchrow(
                "SELECT * FROM harness_operations WHERE operation_id=$1",
                envelope.operation_id,
            )
        if (
            row is not None
            and decode_payload(row["request_payload"]).parameters.get(
                "registered_execution_mode"
            )
            == "issue-agent"
        ):
            # The original authenticated issue invocation performs finite API calls.
            # Never dispatch a second worker, including stale queued envelopes.
            return False
        if row is None or row["state"] not in {"pending", "running"}:
            logger.warning(
                "Operation delivery refused (operation not pending/running): "
                "operation_id=%s state=%s",
                envelope.operation_id,
                None if row is None else row["state"],
            )
            return False
        binding, reason = await self._domain_registration_with_reason(row)
        if binding is None:
            logger.warning(
                "Operation delivery refused (no domain registration): "
                "operation_id=%s reason=%s",
                envelope.operation_id,
                reason,
            )
            return False
        mismatched = [
            name
            for name in (
                "operation_id",
                "job_id",
                "attempt_id",
                "org_id",
                "workspace_id",
                "action",
                "request_payload",
            )
            if row[name] != getattr(envelope, name)
        ]
        if mismatched:
            logger.warning(
                "Operation delivery refused (outbox envelope differs from operation "
                "record): operation_id=%s fields=%s",
                envelope.operation_id,
                ",".join(mismatched),
            )
            return False
        if payload_digest(decode_payload(row["request_payload"])) != row["plan_digest"]:
            logger.warning(
                "Operation delivery refused (payload digest mismatch): operation_id=%s",
                envelope.operation_id,
            )
            return False
        if not await self._registration(row):
            logger.warning(
                "Operation delivery refused (registration check failed): operation_id=%s",
                envelope.operation_id,
            )
            return False
        if not await self._lifecycle_ready(row):
            logger.warning(
                "Operation delivery refused (lifecycle not ready): operation_id=%s",
                envelope.operation_id,
            )
            return False
        policy = await self._policy(envelope.org_id)
        if policy.adp_org_id != binding["adp_org_id"]:
            logger.warning(
                "Operation delivery refused (policy/binding org mismatch): "
                "operation_id=%s policy_adp_org_id=%s binding_adp_org_id=%s",
                envelope.operation_id,
                policy.adp_org_id,
                binding["adp_org_id"],
            )
            return False
        request = {
            "domain": "superplane",
            "mode": "execution",
            **{
                key: getattr(envelope, key)
                for key in (
                    "operation_id",
                    "job_id",
                    "attempt_id",
                    "org_id",
                    "workspace_id",
                )
            },
        }
        return await self._dispatch(request, policy)

    async def _dispatch(self, request, policy):
        if not self.enabled or not dispatch_enabled():
            return False
        data = await self.transport.post("/dispatch", request)
        rejected = _dispatch_receipt_problems(data, request, policy)
        if rejected:
            logger.warning(
                "Operation dispatch receipt rejected: operation_id=%s mode=%s "
                "invocation_id=%s problems=%s",
                request["operation_id"],
                request["mode"],
                data.get("invocation_id") if isinstance(data, dict) else None,
                ",".join(rejected),
            )
            return False
        # The gateway's invocation id is the worker's identity: its bootstrap and
        # lease acquisition are logged gateway-side as principal `<invocation_id>#1`.
        # Logging the pairing here is what lets an operation that was dispatched but
        # never acquired a lease be traced to the worker refusal that stopped it.
        logger.info(
            "Operation dispatched: operation_id=%s mode=%s invocation_id=%s "
            "not_after=%s",
            request["operation_id"],
            request["mode"],
            data["invocation_id"],
            data["not_after"],
        )
        return True

    async def recover_once(self, *, limit=10):
        """Resume paid tasks from durable leases without changing admission IDs.

        There is no local completion flag: a lost reply or process restart must
        resend until the shared lease advances. Gateway deduplicates the exact
        generation before queue publication. The cursor bounds each pass and keeps
        one persistently unavailable operation from starving later candidates.
        """
        if not self.enabled or not dispatch_enabled():
            return ()
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("recovery batch must contain between 1 and 100 tasks")
        async with self.connect() as connection:
            rows = await connection.fetch(
                _RECOVERABLE
                + " AND o.operation_id>$1 ORDER BY o.operation_id LIMIT $2",
                self._recovery_cursor,
                limit,
            )
        self._recovery_cursor = rows[-1]["operation_id"] if len(rows) == limit else ""
        delivered = []
        for candidate in rows:
            # TEMPORARY diagnostic (2026-11-19): every `continue` below used to
            # be completely silent -- no log line, no reason -- so a candidate
            # that fails the SAME check on every single pass (confirmed live:
            # operation ef35aaa2-1138-5b07-acbb-41c0e9bbe1ba, which matches
            # every _RECOVERABLE column directly in the DB yet never appeared
            # in the exception-level "dispatch deferred" log added earlier)
            # left no trace of which gate it was stuck behind. Log the
            # operation_id and the specific reason at each skip point; no
            # control flow changes. Remove once root-caused.
            if self._recently_dispatched(candidate["operation_id"]):
                # #10264 diagnostic: `dispatcher_id`/`marked_seconds_ago` are
                # what let a live capture tell the three hypotheses apart --
                # (1) multiple independent instances: `dispatcher_id` differs
                # across log lines for the SAME operation_id, or
                # `marked_seconds_ago` resets to near-zero right after this
                # process logged a cooldown-skip near the 90s boundary, which
                # it should not if this process is the only one marking it;
                # (2) the 1000-entry cap: watch for an "entry evicted" line
                # (added alongside this one) racing this operation's own mark;
                # (3) `cleanup_required` is read straight from this candidate
                # row (no extra query) so it is visible on every single skip
                # line, not just at the point this fix's own carve-out reads
                # it later. If `marked_seconds_ago` ever exceeds
                # RECOVERY_COOLDOWN_SECONDS for this operation_id on this same
                # `dispatcher_id`, this cooldown mechanism itself is broken --
                # not yet reproduced in any test here, so this is instrumented
                # rather than guess-fixed.
                logger.warning(
                    "Operation recovery skipped (recently dispatched cooldown): "
                    "operation_id=%s dispatcher_id=%s marked_seconds_ago=%.1f "
                    "cleanup_required=%s",
                    candidate["operation_id"],
                    id(self),
                    time.monotonic()
                    - self._recent_recovery_dispatch.get(
                        candidate["operation_id"], time.monotonic()
                    ),
                    candidate["cleanup_required"],
                )
                continue
            # #10264: mark the cooldown the moment we decide to work this
            # candidate, not after it clears every gate below. The old call
            # site -- immediately before `self._dispatch(...)` -- left every
            # gate between here and there (the reread, digest check, approval
            # expiry, domain registration, budget, registration, lifecycle
            # readiness, policy/org match) completely uncovered: a candidate
            # that fails any one of them the SAME way on every pass (a `continue`
            # or a raised exception) never reached the old call site, so it was
            # never cooled down and was re-attempted on literally every 5s
            # `_run()` tick instead of at most once per 90s -- confirmed live as
            # a cluster of operation IDs logging "Operation recovery dispatch
            # deferred" on every single poll pass. Marking here applies the same
            # 90s ceiling to every outcome (success, a gate's `continue`, or an
            # exception) uniformly, which is what the cooldown's own docstring
            # ("bounds how often any single operation is retried") already
            # promised.
            self._mark_dispatched(candidate["operation_id"])
            try:
                # No DB lock spans the HTTP call. Gateway independently locks and
                # verifies current lease eligibility before any task is published.
                async with self.connect() as connection:
                    row = await connection.fetchrow(
                        _RECOVERABLE + " AND o.operation_id=$1",
                        candidate["operation_id"],
                    )
                if row is None:
                    logger.warning(
                        "Operation recovery skipped (reread found no eligible row): operation_id=%s",
                        candidate["operation_id"],
                    )
                    continue
                if (
                    payload_digest(decode_payload(row["request_payload"]))
                    != row["plan_digest"]
                ):
                    logger.warning(
                        "Operation recovery skipped (payload digest mismatch): operation_id=%s",
                        candidate["operation_id"],
                    )
                    continue
                # `cleanup_required` rows are deliberately excluded here (same boundary
                # as `test_cancelled_released_budget_still_gets_observation_recovery`,
                # pre-existing): that flag means a prior attempt may have had a real
                # provider effect, and this operation must still be recovered to
                # observe/settle it even after cancellation was already requested by
                # another path -- that redispatch is not the forever-retry this fix
                # (#10260 Gap 1) is about, and stopping it here would silently strand
                # an operation that still needs reconciling.
                expires_at = (
                    None
                    if row["cleanup_required"]
                    else await self._approval_expiry(row)
                )
                # Same boundary as `harness_jobs.approval.evaluate_approval` step (4):
                # `<=` against an aware now, so an approval expiring exactly now is
                # expired. Only the expiry step is applied, deliberately: the rest of
                # that function (approver authority, envelope, binding) needs a live
                # human principal this sweep does not have, and stopping on any of
                # those here would be broader than this fix (#10260 Gap 1) intends.
                if expires_at is not None and expires_at <= datetime.now(UTC):
                    # Distinct from every WARNING above: those are transient gates a
                    # later pass may clear (#10254). This one never will -- the human
                    # approval behind this operation is gone, every redispatch the
                    # gateway would receive is refused on it (#10260 Gap 1), and
                    # retrying regardless is what backed up the shared dispatch queue
                    # to 284 messages behind a maxReplicaCount=1 worker. ERROR, and
                    # only on the pass that actually requests cancellation, so this
                    # does not blend into the 90s-cooldown noise it exists to cut.
                    if await self._stop_expired_approval(row, expires_at):
                        logger.error(
                            "Operation recovery stopped (approval expired before "
                            "admission): operation_id=%s approval_expires_at=%s",
                            candidate["operation_id"],
                            expires_at,
                        )
                    continue
                binding = await self._domain_registration(row)
                if binding is None:
                    logger.warning(
                        "Operation recovery skipped (no domain registration): operation_id=%s",
                        candidate["operation_id"],
                    )
                    continue
                if not await self._budget_current(row):
                    logger.warning(
                        "Operation recovery skipped (budget not current): operation_id=%s",
                        candidate["operation_id"],
                    )
                    continue
                if not await self._registration(row):
                    logger.warning(
                        "Operation recovery skipped (registration check failed): operation_id=%s",
                        candidate["operation_id"],
                    )
                    continue
                if not await self._lifecycle_ready(row):
                    logger.warning(
                        "Operation recovery skipped (lifecycle not ready): operation_id=%s",
                        candidate["operation_id"],
                    )
                    continue
                policy = await self._policy(row["org_id"])
                if policy.adp_org_id != binding["adp_org_id"]:
                    logger.warning(
                        "Operation recovery skipped (policy/binding org mismatch): operation_id=%s "
                        "policy_adp_org_id=%s binding_adp_org_id=%s",
                        candidate["operation_id"],
                        policy.adp_org_id,
                        binding["adp_org_id"],
                    )
                    continue
                request = {
                    "domain": "superplane",
                    "mode": row["mode"],
                    **{
                        key: row[key]
                        for key in (
                            "operation_id",
                            "job_id",
                            "attempt_id",
                            "org_id",
                            "workspace_id",
                        )
                    },
                }
                if await self._dispatch(request, policy):
                    delivered.append(row["operation_id"])
            except asyncio.CancelledError:
                raise
            except Exception:
                # TEMPORARY diagnostic (2026-11-19): this used to swallow the
                # exception completely (exc_info=False, no type, no message),
                # so a candidate that fails the SAME way on every single pass
                # -- confirmed live: operation ac9b4e4c-5b87-5aa1-9257-
                # 7202defd6652 sat here deferring once per pass for ~6 hours
                # straight -- left no trace of why. Log the operation_id and
                # the real exception; the retry behavior (defer, try again
                # next pass) is unchanged. Remove once root-caused.
                # #10264: retry behavior itself changed from "every pass" to
                # "every pass, but no sooner than the 90s cooldown now
                # guarantees" -- see the comment at this candidate's
                # `_mark_dispatched` call above. `dispatcher_id` is logged so a
                # live capture spanning multiple `superplane-api` replicas (the
                # deployment runs 2 -- see `deploy/deployment.yaml` -- each with
                # its own independent in-process cooldown dict and its own 5s
                # loop) can tell whether a "retried every ~5s" operation is one
                # instance ignoring its own cooldown (a real bug) or two
                # instances each correctly honoring a 90s cooldown on their own,
                # independent schedules (expected, interleaved in a combined log
                # view, and not fixable in-process -- see the module-level note
                # near `RECOVERY_COOLDOWN_SECONDS`).
                logger.warning(
                    "Operation recovery dispatch deferred: operation_id=%s dispatcher_id=%s",
                    candidate["operation_id"],
                    id(self),
                    exc_info=True,
                )
        return tuple(delivered)

    async def drain_once(self):
        if not self.enabled or not dispatch_enabled():
            return ()
        async with self.connect() as connection:
            rows = await connection.fetch(
                "SELECT o.* FROM harness_dispatch_outbox b "
                "JOIN harness_operations o ON o.operation_id=b.operation_id "
                "AND o.org_id=b.org_id AND o.workspace_id=b.workspace_id "
                "WHERE b.delivered_at IS NULL AND b.abandoned_at IS NULL "
                "AND COALESCE(o.request_payload::jsonb->'parameters'->>'registered_execution_mode','') <> 'issue-agent' "
                "AND (b.claimed_until IS NULL OR b.claimed_until<now()) "
                "AND o.operation_id>$1 ORDER BY o.operation_id LIMIT 100",
                self._dispatch_cursor,
            )
            self._dispatch_cursor = rows[-1]["operation_id"] if len(rows) == 100 else ""
            eligible = []
            for row in rows:
                workspace, reason = await self._domain_registration_with_reason(row)
                if workspace is None:
                    # A row filtered out here is never claimed, so it never gets an
                    # attempt, a `last_error` or a lease: without this line it is
                    # invisible except by querying the outbox directly. It repeats
                    # every pass while the row stays ineligible, by design -- the
                    # repetition is what says "still stuck" rather than "stuck once".
                    logger.warning(
                        "Operation dispatch outbox row not eligible (no domain "
                        "registration): operation_id=%s action=%s workspace_id=%s "
                        "reason=%s",
                        row["operation_id"],
                        row["action"],
                        row["workspace_id"],
                        reason,
                    )
                    continue
                eligible.append(row["operation_id"])
            report = await self.outbox.drain_once(
                connection,
                self,
                limit=10,
                operation_ids=tuple(eligible),
            )
            handled = getattr(report, "handled", 0)
            if eligible or handled:
                logger.info(
                    "Operation dispatch outbox pass: candidates=%s eligible=%s "
                    "delivered=%s failed=%s exhausted=%s",
                    len(rows),
                    len(eligible),
                    getattr(report, "delivered", None),
                    getattr(report, "failed", None),
                    getattr(report, "exhausted", None),
                )
            if eligible and not handled:
                await self._log_unclaimable(connection, eligible)
            return report

    async def _log_unclaimable(self, connection, operation_ids):
        """Name why registered outbox rows were not claimed by `DispatchOutbox.claim`.

        Reached only when rows passed domain registration and the claim still took
        none of them. With the claim's batch limit above zero that cannot be
        batching, so each row was refused by one of the claim's own predicates --
        an exhausted attempt budget or no confirmed approval reservation -- or is
        claimed by another replica right now. None of those leaves a trace on the
        row, so they are read back and named here. Diagnostic only: a failure to
        read is logged and swallowed, never allowed to fail the pass.
        """
        try:
            details = await connection.fetch(
                "SELECT b.operation_id, b.attempts, b.claimed_until, b.last_error, "
                "c.reservation_state FROM harness_dispatch_outbox b "
                "LEFT JOIN harness_approval_consumption c "
                "ON c.operation_id=b.operation_id "
                "WHERE b.operation_id = ANY($1::text[]) ORDER BY b.operation_id",
                list(operation_ids[:20]),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "Operation dispatch outbox diagnostics unavailable for %s eligible "
                "row(s)",
                len(operation_ids),
                exc_info=True,
            )
            return
        max_attempts = getattr(self.outbox, "_max_attempts", None)
        for detail in details:
            if detail["reservation_state"] is None:
                reason = "no approval-consumption row"
            elif detail["reservation_state"] != "confirmed":
                reason = f"reservation_state={detail['reservation_state']}"
            elif max_attempts is not None and detail["attempts"] >= max_attempts:
                reason = f"attempts exhausted ({detail['attempts']}/{max_attempts})"
            else:
                reason = "claimed concurrently (claimed_until in the future)"
            logger.warning(
                "Operation dispatch outbox row not claimable: operation_id=%s "
                "reason=%s attempts=%s claimed_until=%s last_error=%r",
                detail["operation_id"],
                reason,
                detail["attempts"],
                detail["claimed_until"],
                (detail["last_error"] or "")[:500],
            )

    def start(self):
        self.start_settlement_delivery()
        if not self.enabled or not dispatch_enabled():
            return
        if self._task is None:
            self._task = asyncio.create_task(
                self._run(), name="superplane-operation-outbox"
            )

    def start_settlement_delivery(self):
        if (
            self.settlement_delivery is not None or self.result_delivery is not None
        ) and self._settlement_task is None:
            self._settlement_task = asyncio.create_task(
                self._run_settlements(), name="superplane-recovery-settlements"
            )

    async def settle_once(self):
        # Native terminal receipts must remain deliverable while paid work is
        # paused. The receiver still checks their closed claim and ownership.
        settled = ()
        try:
            if self.settlement_delivery is not None:
                settled = await self.settlement_delivery.drain_once()
        finally:
            if self.result_delivery is not None:
                await self.result_delivery.drain_once()
        return settled

    async def _run_settlements(self):
        while True:
            try:
                await self.settle_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Recovery settlement delivery deferred", exc_info=False)
            await asyncio.sleep(self.interval)

    async def _run(self):
        while True:
            for deliver in (self.drain_once, self.recover_once):
                try:
                    await deliver()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # A transport error can contain authorization or connection data.
                    logger.warning("Operation task delivery deferred", exc_info=False)
            await asyncio.sleep(self.interval)

    async def aclose(self):
        for task in (self._task, self._settlement_task):
            if task is not None:
                task.cancel()
        for task in (self._task, self._settlement_task):
            if task is None:
                continue
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._task = self._settlement_task = None
        await self.transport.aclose()
