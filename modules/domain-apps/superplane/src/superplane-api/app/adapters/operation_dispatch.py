"""Deliver admitted domain outbox rows to the protected ADP operation producer."""

import asyncio
import json
import logging
import re
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import urlsplit

import botocore.session
import httpx
from harness_jobs.identity import decode_payload, payload_digest
from harness_jobs.outbox import DispatchOutbox

from app.adapters.iam_signing import signed_headers
from app.operation_activation import dispatch_enabled

logger = logging.getLogger(__name__)
PREFIX = "/internal/v1/controller-execution"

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
SELECT o.*, a.reservation_id, a.reservation_state,
       a.max_resource_units, a.max_runtime_seconds, a.max_cost_micros,
       CASE WHEN l.holder IS NULL THEN 'execution' ELSE 'recovery' END AS mode
FROM harness_operations o
JOIN harness_approval_consumption a ON a.operation_id=o.operation_id
 AND a.org_id=o.org_id AND a.workspace_id=o.workspace_id AND a.plan_digest=o.plan_digest
JOIN harness_dispatch_outbox b ON b.operation_id=o.operation_id
LEFT JOIN harness_operation_leases l ON l.operation_id=o.operation_id
WHERE a.reservation_state IN ('confirmed','retained','released')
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
        headers = await asyncio.to_thread(self._headers, url, encoded)
        response = await self.client.post(url, content=encoded, headers=headers)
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
                route, response.status_code, len(response.content), response.content[:2000],
            )
            raise RuntimeError("operation producer refused or unavailable")
        value = response.json()
        if not isinstance(value, dict):
            raise RuntimeError("operation producer response is invalid")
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
    ):
        self.connect, self.transport, self.policy_for = connect, transport, policy_for
        self.domain_connect = domain_connect
        self.outbox = DispatchOutbox()
        if type(enabled) is not bool:
            raise ValueError("operation dispatch enabled must be a boolean")
        self.enabled = enabled
        self.interval = interval
        self.settlement_delivery = settlement_delivery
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
            oldest = min(self._recent_recovery_dispatch, key=self._recent_recovery_dispatch.get)
            del self._recent_recovery_dispatch[oldest]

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
        if self.domain_connect is None:
            return None
        async with self.domain_connect() as connection:
            workspace = await connection.fetchrow(
                "SELECT w.*, d.adp_org_id FROM workspaces w "
                "JOIN organizations d ON d.id=w.org_id "
                "WHERE w.id::text=$1 AND w.org_id::text=$2",
                row["workspace_id"],
                row["org_id"],
            )
            if workspace is None:
                return None
            if (
                row["action"] == "provision"
                and workspace["provisioning_operation_id"] == row["operation_id"]
            ) or (
                row["action"] == "teardown"
                and workspace["teardown_operation_id"] == row["operation_id"]
            ):
                return workspace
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
                return workspace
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
                return workspace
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
                return workspace
        return None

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

        async with self.connect() as connection:
            values = await registration_values(
                connection,
                operation_id=row["operation_id"],
                org_id=row["org_id"],
                workspace_id=row["workspace_id"],
                deployment_id=deployment_id,
            )
            registered = await connection.fetchrow(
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
                "/binding-proof", {"domain": "superplane", "org_id": org_id}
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
        if row is None or row["state"] not in {"pending", "running"}:
            return False
        binding = await self._domain_registration(row)
        if binding is None:
            return False
        if (
            any(
                row[name] != getattr(envelope, name)
                for name in (
                    "operation_id",
                    "job_id",
                    "attempt_id",
                    "org_id",
                    "workspace_id",
                    "action",
                    "request_payload",
                )
            )
            or payload_digest(decode_payload(row["request_payload"]))
            != row["plan_digest"]
        ):
            return False
        if not await self._registration(row) or not await self._lifecycle_ready(row):
            return False
        policy = await self._policy(envelope.org_id)
        if policy.adp_org_id != binding["adp_org_id"]:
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
        try:
            deadline = datetime.fromisoformat(data["not_after"])
            return (
                all(data.get(key) == value for key, value in request.items())
                and data.get("version") == 1
                and data.get("domain_org_id") == request["org_id"]
                and data.get("adp_org_id") == policy.adp_org_id
                and data.get("status") == "pending"
                and isinstance(data.get("invocation_id"), str)
                and bool(data["invocation_id"])
                and data.get("principal") == data["invocation_id"] + "#1"
                and deadline.tzinfo is not None
                and deadline > datetime.now(UTC)
            )
        except (KeyError, ValueError, TypeError):
            return False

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
                logger.warning(
                    "Operation recovery skipped (recently dispatched cooldown): operation_id=%s",
                    candidate["operation_id"],
                )
                continue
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
                if payload_digest(decode_payload(row["request_payload"])) != row["plan_digest"]:
                    logger.warning(
                        "Operation recovery skipped (payload digest mismatch): operation_id=%s",
                        candidate["operation_id"],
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
                        candidate["operation_id"], policy.adp_org_id, binding["adp_org_id"],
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
                self._mark_dispatched(row["operation_id"])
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
                logger.warning(
                    "Operation recovery dispatch deferred: operation_id=%s",
                    candidate["operation_id"], exc_info=True,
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
                "AND (b.claimed_until IS NULL OR b.claimed_until<now()) "
                "AND o.operation_id>$1 ORDER BY o.operation_id LIMIT 100",
                self._dispatch_cursor,
            )
            self._dispatch_cursor = rows[-1]["operation_id"] if len(rows) == 100 else ""
            eligible = []
            for row in rows:
                if await self._domain_registration(row) is not None:
                    eligible.append(row["operation_id"])
            return await self.outbox.drain_once(
                connection,
                self,
                limit=10,
                operation_ids=tuple(eligible),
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
        if self.settlement_delivery is not None and self._settlement_task is None:
            self._settlement_task = asyncio.create_task(
                self._run_settlements(), name="superplane-recovery-settlements"
            )

    async def settle_once(self):
        # Native terminal receipts must remain deliverable while paid work is
        # paused. The receiver still checks their closed claim and ownership.
        if self.settlement_delivery is None:
            return ()
        return await self.settlement_delivery.drain_once()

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
