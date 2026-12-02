"""Protected paid dispatch, actual pod bootstrap, lease acquisition and recovery."""

from __future__ import annotations

import logging
from asyncio import sleep
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from src.admin.cognito_claims import cognito_user_pool_id
from src.agentauth.bootstrap import issue_bound_credential
from src.agentauth.workload import WORKLOAD_HEADER, WorkloadRefusedError, WorkloadUnavailableError
from src.internal.auth_deps import verify_internal_or_irsa
from src.internal.domain_current_identity import current_human_identity
from src.internal.domain_observation_continuation import ObservationContinuation
from src.internal.domain_operation_dispatch import dispatch
from src.internal.domain_operation_runtime import (
    PRODUCER_SCOPE,
    authenticated,
    bootstrap_store,
    completed_ack,
    current_claim,
    current_registry,
    runtime_for,
    tasks,
    validate_paid_execution,
    worker_binding,
)
from src.internal.domain_operation_store import aws_client, binding_for, domain_connect, harness, operation_connect, secret
from src.shared.database import get_db

logger = logging.getLogger(__name__)


class DomainOperationRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def guarded(request):
            from src.agentauth.archived_worker_exit import ExitRecoveryRefusedError
            from src.agentauth.bootstrap import BootstrapRefusedError
            from src.agentauth.execution import ExecutionStateError
            from src.agentauth.run_credential import CredentialError
            from src.agentauth.task_delivery import TaskDeliveryError
            from src.agentauth.workload import WorkloadRefusedError

            try:
                return await handler(request)
            except (HTTPException, RequestValidationError):
                raise
            except (
                BootstrapRefusedError,
                ExecutionStateError,
                CredentialError,
                TaskDeliveryError,
                WorkloadRefusedError,
                ExitRecoveryRefusedError,
            ) as exc:
                # TEMPORARY diagnostic (2026-11-16): the uniform 403 below hides
                # which of these six exception types actually fired, which blocked
                # root-causing a fresh, uncontested operation's acquire->bootstrap
                # 403 (require_assignment's own diagnostic never logged for this
                # path, so the cause is one of the other five). Remove once
                # root-caused.
                logger.warning(
                    "domain operation authority refused: path=%s exception_type=%s detail=%s",
                    request.url.path,
                    type(exc).__name__,
                    str(exc),
                )
                raise HTTPException(403, "domain operation authority refused") from None
            except Exception:
                raise HTTPException(503, "domain operation dependency unavailable") from None

        return guarded


router = APIRouter(
    route_class=DomainOperationRoute,
    prefix="/internal/v1/controller-execution",
    tags=["domain-operations"],
    dependencies=[Depends(verify_internal_or_irsa)],
)


class DomainScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain: Literal["superplane"]
    org_id: str = Field(min_length=1, max_length=255)


class CurrentIdentityRequest(DomainScope):
    subject: str = Field(min_length=1, max_length=255)
    principal_type: Literal["human", "service"]


class IssueComputeConnection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    provider: Literal["nebius"]
    credential_id: str = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
    tenant_id: str = Field(pattern=r"^tenant-[a-zA-Z0-9]{8,64}$")
    project_id: str = Field(pattern=r"^project-[a-zA-Z0-9]{8,64}$")


class IssueAdmissionRequest(DomainScope):
    workspace_id: str = Field(min_length=1, max_length=255)
    request_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    run_credential: SecretStr
    workload_token: SecretStr
    compute_connection: IssueComputeConnection | None = None


class DispatchRequest(DomainScope):
    observation_continuation: ObservationContinuation | None = None
    expected_version: int | None = Field(default=None, strict=True, ge=1)
    expected_fence: int | None = Field(default=None, strict=True, ge=1)
    operation_id: str = Field(min_length=1, max_length=255)
    job_id: str = Field(min_length=1, max_length=255)
    attempt_id: str = Field(min_length=1, max_length=255)
    workspace_id: str = Field(min_length=1, max_length=255)
    mode: Literal["execution", "recovery"] = "execution"


class VerifyRunRequest(DomainScope):
    workspace_id: str = Field(min_length=1, max_length=255)
    operation_id: str = Field(min_length=1, max_length=255)
    subject: str = Field(min_length=1, max_length=255)


class DispatchRecoveryRequest(DomainScope):
    workspace_id: str = Field(min_length=1, max_length=255)
    operation_id: str = Field(min_length=1, max_length=255)
    requester: str = Field(min_length=1, max_length=255)
    reauthorization_id: str = Field(min_length=1, max_length=64)
    expected_version: int = Field(strict=True, ge=1)


class PartialApplyObservation(DomainScope):
    workspace_id: str = Field(min_length=1, max_length=255)
    operation_id: str = Field(min_length=1, max_length=255)
    requester: str = Field(min_length=1, max_length=255)
    expected_version: int = Field(strict=True, ge=1)
    owner_evidence_id: str | None = Field(default=None, pattern=r"^sppa1:[a-f0-9]{64}$")


class Empty(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BootstrapRequest(Empty):
    invocation_id: str = Field(min_length=1, max_length=128)
    envelope_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class OperationRequest(Empty):
    operation_id: str = Field(min_length=1, max_length=255)


class Claim(Empty):
    operation_id: str = Field(min_length=1, max_length=255)
    org_id: str = Field(min_length=1, max_length=255)
    workspace_id: str = Field(min_length=1, max_length=255)
    holder: str = Field(min_length=1, max_length=255)
    attempt_id: str = Field(min_length=1, max_length=255)
    fence_token: int = Field(strict=True, ge=1)


class ClaimRequest(Empty):
    claim: Claim


class ObserveRequest(ClaimRequest):
    query_id: str = Field(min_length=1, max_length=255)
    idempotency_key: str = Field(min_length=1, max_length=255)


class InventoryRequest(ClaimRequest):
    query_id: str = Field(min_length=1, max_length=255)
    allocation_id: str = Field(min_length=1, max_length=255)


class SettlementRequest(Empty):
    receipt_id: str = Field(min_length=1, max_length=255)
    payload_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    operation_id: str = Field(min_length=1, max_length=255)
    job_id: str = Field(min_length=1, max_length=255)
    attempt_id: str = Field(min_length=1, max_length=255)
    org_id: str = Field(min_length=1, max_length=255)
    workspace_id: str = Field(min_length=1, max_length=255)
    accounting: dict


class ServingResultRequest(DomainScope):
    operation_id: str = Field(min_length=1, max_length=255)
    workspace_id: str = Field(min_length=1, max_length=255)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def producer(request, body):
    binding = binding_for(body.domain, body.org_id)
    registry_id = current_registry(request, PRODUCER_SCOPE)
    principal = getattr(request.state, "token_context", None)
    if registry_id != binding.producer_registry_id or getattr(principal, "org_id", None) != binding.adp_org_id:
        raise HTTPException(403, "paid domain producer refused")
    return binding


@router.post("/serving-result")
async def serving_result(body: ServingResultRequest, request: Request, db: AsyncSession = Depends(get_db)):
    from src.internal.domain_serving_results import deliver

    binding = producer(request, body)
    return await deliver(binding, body, db, bootstrap_store(), authorize=lambda: producer(request, body))


@router.post("/issue-admission")
async def issue_admission(body: IssueAdmissionRequest, request: Request, db: AsyncSession = Depends(get_db)):
    from src.internal.domain_issue_admission import admit
    from src.products.work_scope import ProjectScopeError

    binding = producer(request, body)
    try:
        result = await admit(binding, body, request, db)
    except ProjectScopeError:
        await db.rollback()
        raise HTTPException(403, "original issue Product attribution unavailable") from None
    producer(request, body)
    return result


@router.post("/current-identity")
async def current_identity(body: CurrentIdentityRequest, request: Request, db: AsyncSession = Depends(get_db)):
    binding = producer(request, body)
    if body.principal_type != "human":
        raise HTTPException(403, "current identity refused")
    identity = await current_human_identity(db, subject=body.subject, adp_org_id=binding.adp_org_id)
    if producer(request, body) != binding:
        raise HTTPException(403, "current identity refused")
    return identity


@router.post("/current-identity/readiness")
async def current_identity_readiness(body: DomainScope, request: Request, db: AsyncSession = Depends(get_db)):
    binding = producer(request, body)
    pool_id = cognito_user_pool_id()
    if not pool_id:
        raise HTTPException(503, "current identity provider unavailable")

    def check_cognito():
        response = aws_client("cognito-idp").list_users(UserPoolId=pool_id, Limit=1)
        if not isinstance(response.get("Users"), list):
            raise ValueError("Cognito identity response unavailable")

    try:
        await run_in_threadpool(check_cognito)
    except Exception:
        raise HTTPException(503, "current identity provider unavailable") from None
    await db.execute(text("SELECT 1"))
    if producer(request, body) != binding:
        raise HTTPException(403, "current identity producer refused")
    return {"version": 1, "domain": binding.domain, "org_id": binding.org_id, "adp_org_id": binding.adp_org_id}


@router.post("/producer-readiness")
async def producer_readiness(body: DomainScope, request: Request):
    binding = producer(request, body)
    async with domain_connect(binding) as connection:
        mapped = await connection.fetchval("SELECT adp_org_id FROM organizations WHERE id::text=$1", binding.org_id)
    if mapped != binding.adp_org_id:
        raise HTTPException(503, "domain tenant mapping unavailable")
    await run_in_threadpool(aws_client("sqs").get_queue_attributes, QueueUrl=binding.queue_url, AttributeNames=["QueueArn"])
    store = bootstrap_store()
    table = await run_in_threadpool(store.client.describe_table, TableName=store.table)
    if table.get("Table", {}).get("TableStatus") != "ACTIVE":
        raise HTTPException(503, "domain worker authority unavailable")
    producer(request, body)
    return {
        "version": 1,
        "ready": True,
        "domain": binding.domain,
        "org_id": binding.org_id,
        "domain_org_id": binding.org_id,
        "adp_org_id": binding.adp_org_id,
    }


@router.post("/dispatch")
async def publish(body: DispatchRequest, request: Request):
    binding = producer(request, body)
    result = await dispatch(binding, body, bootstrap_store(), authorize=lambda: producer(request, body))
    producer(request, body)
    return result


@router.post("/recover-undispatched")
async def recover_undispatched(body: DispatchRecoveryRequest, request: Request):
    from src.internal.domain_dispatch_recovery import recover

    binding = producer(request, body)
    try:
        result = await recover(binding, body, bootstrap_store(), authorize_producer=lambda: producer(request, body))
    except harness("identity").OperationRefused:
        raise HTTPException(409, "original operation is not eligible for dispatch recovery") from None
    producer(request, body)
    return result


@router.post("/verify-run")
async def verify_run(body: VerifyRunRequest, request: Request):
    from src.agentauth.execution import ExecutionStatus

    binding = producer(request, body)
    invocation, separator, attempt = body.subject.rpartition("#")
    if not separator or not invocation or not attempt.isdecimal():
        raise HTTPException(403, "domain run subject refused")
    runtime = runtime_for(binding)

    async def current():
        record = await run_in_threadpool(runtime.store.authority.load_execution, invocation_id=invocation, tenant_id=binding.adp_org_id)
        if record is None or record.principal != body.subject or record.status != ExecutionStatus.ACTIVE or not record.workload_binding:
            raise HTTPException(403, "domain run unavailable")
        grant = await run_in_threadpool(
            runtime.store.live_grant, invocation_id=invocation, tenant_id=binding.adp_org_id, attempt=record.current_attempt, now=datetime.now(UTC)
        )
        resolved, original, operation = await validate_paid_execution(record, grant, store=runtime.store)
        if (
            resolved != binding
            or original["operation_id"] != body.operation_id
            or original["workspace_id"] != body.workspace_id
            or original["mode"] != "execution"
        ):
            raise HTTPException(403, "domain run assignment refused")
        raw = await run_in_threadpool(runtime.store._read, "TENANT#" + binding.adp_org_id, "EXEC#" + invocation)
        await run_in_threadpool(runtime.workloads.verify_bound, name=raw.get("pod_name", {}).get("S", ""), uid=record.workload_binding)
        return record, grant, original, operation

    record, grant, original, operation = await current()
    async with operation_connect(binding) as connection:
        row = await connection.fetchrow(
            "SELECT * FROM harness_operation_leases WHERE operation_id=$1 AND org_id=$2 AND workspace_id=$3 "
            "AND holder=$4 AND attempt_id=$4 AND closed_at IS NULL AND expires_at>clock_timestamp() "
            "AND runtime_deadline>clock_timestamp()",
            body.operation_id,
            body.org_id,
            body.workspace_id,
            body.subject,
        )
    latest, current_grant, _, _ = await current()
    producer(request, body)
    if (
        row is None
        or latest != record
        or current_grant != grant
        or min(row["expires_at"], row["runtime_deadline"], grant.expires_at) <= datetime.now(UTC)
    ):
        raise HTTPException(403, "domain run lease changed")
    return {
        **original,
        **authority_payload(operation, row),
        "admission_attempt_id": original["attempt_id"],
        "invocation_id": invocation,
        "subject": record.principal,
        "permissions": ["workspace:provision"],
        "not_after": grant.expires_at.isoformat(),
    }


@router.post("/task/acquire")
async def acquire_task(body: Empty, request: Request):
    import json

    from src.internal.domain_provider_recovery import recovered_delivery

    binding = worker_binding(request)
    runtime = runtime_for(binding)
    token = request.headers.get(WORKLOAD_HEADER, "")
    # The process can start before kubelet publishes Running and imageID. Recheck
    # the same TokenReview and complete pod verification before touching a queue.
    # Dependency failures and every verification after assignment still fail once.
    for attempt in range(3):
        try:
            pod = await run_in_threadpool(runtime.workloads.verify, token)
            break
        except WorkloadUnavailableError:
            raise
        except WorkloadRefusedError:
            if attempt == 2:
                raise
            await sleep(0.5)
    delivery = tasks(runtime, binding)
    deadline = monotonic() + 8
    for index in range(10):
        envelope = await run_in_threadpool(delivery.acquire, pod.uid, wait_seconds=10 if index == 0 else 0)
        if await run_in_threadpool(runtime.workloads.verify, token) != pod:
            raise HTTPException(403, "domain workload changed")
        if envelope is not None:
            if not await recovered_delivery(binding, json.loads(envelope), runtime.store):
                return {"body": envelope}
            if await run_in_threadpool(runtime.workloads.verify, token) != pod:
                raise HTTPException(403, "domain workload changed")
            await run_in_threadpool(delivery.maintain, pod.uid, acknowledge=True)
        acknowledgement = await run_in_threadpool(delivery.read, pod.uid)
        if acknowledgement["state"] != "acknowledged" or monotonic() >= deadline:
            return {"body": None}
        # Retain every discard before receiving again. The transaction excludes
        # any pod execution binding; the first live delivery stays permanent.
        if await run_in_threadpool(runtime.workloads.verify, token) != pod:
            raise HTTPException(403, "domain workload changed")
        if not await run_in_threadpool(delivery.resume_after_obsolete, pod.uid, acknowledgement):
            return {"body": None}
    return {"body": None}


@router.post("/bootstrap")
async def bootstrap(body: BootstrapRequest, request: Request):
    binding = worker_binding(request)
    runtime = runtime_for(binding)
    token = request.headers.get(WORKLOAD_HEADER, "")
    pod = await run_in_threadpool(runtime.workloads.verify, token)
    await run_in_threadpool(tasks(runtime, binding).require_assignment, pod.uid, body.invocation_id, body.envelope_digest)
    record = await run_in_threadpool(
        runtime.store.bind, invocation_id=body.invocation_id, digest=body.envelope_digest, pod=pod, now=datetime.now(UTC)
    )
    grant = await run_in_threadpool(
        runtime.store.live_grant,
        invocation_id=record.invocation_id,
        tenant_id=record.tenant_id,
        attempt=record.current_attempt,
        now=datetime.now(UTC),
    )
    resolved, original, _ = await validate_paid_execution(record, grant, store=runtime.store)
    if resolved != binding or await run_in_threadpool(runtime.workloads.verify, token) != pod:
        # TEMPORARY diagnostic (2026-11-16): paired with the guarded() exception
        # log above -- this explicit HTTPException bypasses that wrapper entirely,
        # so without this it would look identical to any of the six caught
        # exception types. Remove once root-caused.
        resolved_mismatch = resolved != binding
        logger.warning(
            "domain bootstrap binding refused: resolved_mismatch=%s pod_reverify_mismatch=%s",
            resolved_mismatch,
            not resolved_mismatch,
        )
        raise HTTPException(403, "domain bootstrap binding refused")
    # A deterministic paid worker has no model/GitHub/agent-control grant. It uses
    # this explicit authority kind and these bounded domain endpoints only.
    return {**issue_bound_credential(record, now=datetime.now(UTC)), "domain_operation": original, "not_after": grant.expires_at.isoformat()}


@router.post("/task/heartbeat")
async def heartbeat_task(body: Empty, request: Request):
    binding, runtime, caller, record, grant, original, operation = await authenticated(request)
    pod = await run_in_threadpool(runtime.workloads.verify, request.headers.get(WORKLOAD_HEADER, ""))
    await run_in_threadpool(tasks(runtime, binding).maintain, pod.uid, acknowledge=False)
    return {"accepted": True}


@router.post("/renew")
async def renew_run(body: Empty, request: Request):
    binding, runtime, caller, record, grant, original, operation = await authenticated(request)
    await run_in_threadpool(
        runtime.store.authority.rotate_credential_epoch,
        invocation_id=record.invocation_id,
        tenant_id=record.tenant_id,
        expected_epoch=record.current_credential_epoch,
        expected_attempt=record.current_attempt,
        workload_binding=record.workload_binding,
        overlap_seconds=30,
    )
    _, _, _, current, grant, _, _ = await authenticated(request)
    return {**issue_bound_credential(current, now=datetime.now(UTC)), "not_after": grant.expires_at.isoformat()}


@router.post("/task/ack")
async def acknowledge_task(body: Empty, request: Request):
    from src.agentauth.execution import ExecutionStatus

    if await completed_ack(request):
        return {"accepted": True}
    binding, runtime, caller, record, grant, original, operation = await authenticated(request, allow_terminal=True)
    if original["mode"] == "execution" and operation["state"] not in {"succeeded", "failed", "unknown", "cancelled"}:
        raise HTTPException(409, "domain operation remains unfinished")
    await run_in_threadpool(tasks(runtime, binding).maintain, record.workload_binding, acknowledge=True)
    await run_in_threadpool(
        runtime.store.authority.set_execution_status,
        invocation_id=record.invocation_id,
        tenant_id=record.tenant_id,
        status=ExecutionStatus.COMPLETED,
        expected_attempt=record.current_attempt,
        expected_status=ExecutionStatus.ACTIVE,
    )
    return {"accepted": True}


def authority_payload(operation, lease):
    lease_keys = (
        "operation_id",
        "org_id",
        "workspace_id",
        "holder",
        "attempt_id",
        "fence_token",
        "expires_at",
        "acquired_at",
        "runtime_deadline",
        "attempts",
        "max_attempts",
    )
    operation_keys = ("job_id", "plan_digest", "request_payload", "reservation_state", "max_resource_units", "max_runtime_seconds", "max_cost_micros")
    return {"version": 1, **{key: lease[key] for key in lease_keys}, **{key: operation[key] for key in operation_keys}}


@router.post("/lease")
async def acquire_lease(body: OperationRequest, request: Request):
    binding, runtime, caller, record, grant, original, operation = await authenticated(request, mode="execution")
    if body.operation_id != original["operation_id"]:
        raise HTTPException(403, "domain lease assignment refused")
    async with operation_connect(binding) as connection:
        async with connection.transaction():
            await connection.fetchrow("SELECT operation_id FROM harness_operations WHERE operation_id=$1 FOR UPDATE", body.operation_id)
            row = await connection.fetchrow("SELECT * FROM harness_operation_leases WHERE operation_id=$1", body.operation_id)
            replay = row is not None and row["holder"] == caller.principal and row["attempt_id"] == caller.principal
            if replay:
                if row["closed_at"] is not None or min(row["expires_at"], row["runtime_deadline"]) <= datetime.now(UTC):
                    raise HTTPException(403, "expired domain lease requires recovery")
                fence_token = row["fence_token"]
            else:
                # Issue #10224 follow-up (2026-11-19): this call used to omit
                # `duration`, which defaults the lease to harness_jobs' generic
                # 60-second window. That is a renewal interval, not a startup
                # budget: a freshly scheduled pod still has to clear image pull,
                # process init, the TokenReview round trip to /bootstrap and this
                # very /lease call before its own in-pod heartbeat (which renews
                # every ~5s once running) ever gets to tick once. Under any
                # contention that whole chain can exceed 60s, and when it does
                # the recovery sweep reaps and revokes a worker that was never
                # unhealthy -- confirmed live on operation d0eb88b9-7361-5231-
                # 828f-265943123cf4, which burned all 5 attempts in ~12 minutes
                # this way, every attempt dying within ~60-90s of its own grant
                # being minted. 15 minutes matches the ceiling this codebase
                # already treats as a sane lease-duration bound elsewhere (see
                # app/services/leases' own 15-minute contract ceiling), gives a
                # slow-starting pod real headroom, and still leaves a genuinely
                # dead worker reaped long before the 1-hour runtime ceiling.
                lease = await harness("leases").acquire(
                    connection,
                    operation_id=body.operation_id,
                    holder=caller.principal,
                    attempt_id=caller.principal,
                    duration=timedelta(seconds=900),
                )
                fence_token = lease.fence_token
            # A lost response reuses the exact fence; it never renews or reacquires.
            await connection.execute(
                "UPDATE harness_operation_leases SET expires_at=LEAST(expires_at,$2),"
                "runtime_deadline=LEAST(runtime_deadline,$2) "
                "WHERE operation_id=$1 AND holder=$3 AND fence_token=$4",
                body.operation_id,
                grant.expires_at,
                caller.principal,
                fence_token,
            )
            row = dict(await connection.fetchrow("SELECT * FROM harness_operation_leases WHERE operation_id=$1", body.operation_id))
            if not replay and "runtime_config_sha256" in harness("identity").decode_payload(operation["request_payload"]).parameters:
                from src.internal.domain_provider_session import session_deadline

                # A fresh lifecycle worker must be able to obtain its first STS
                # session. Refuse inside this transaction so an already too-short
                # window leaves no lease, consumed attempt or execution intent.
                # Replaying a live lease needs no new session: its worker may
                # already hold valid credentials during their final 15 minutes.
                session_deadline(grant, operation, row)
    await authenticated(request, mode="execution")
    return {**authority_payload(operation, row), "adp_org_id": binding.adp_org_id, "not_after": grant.expires_at.isoformat()}


@router.post("/task/status")
async def task_status(body: Empty, request: Request):
    _, _, _, _, _, original, operation = await authenticated(request, allow_terminal=True)
    return {"operation_id": original["operation_id"], "state": operation["state"], "cancelled": operation["cancel_requested_at"] is not None}


@router.post("/recovery/scope")
async def recovery_scope(body: Empty, request: Request):
    binding, runtime, caller, record, grant, original, operation = await authenticated(request, mode="recovery")
    return {
        "version": 1,
        "observation_only": True,
        "operation_type": "workspace_lifecycle"
        if "runtime_config_sha256" in harness("identity").decode_payload(operation["request_payload"]).parameters
        else "controller",
        "org_id": binding.org_id,
        "adp_org_id": binding.adp_org_id,
        "workspace_id": original["workspace_id"],
        "subject": caller.principal,
        "permissions": ["workspace:recover"],
        "not_after": min(grant.expires_at, caller.expires_at).isoformat(),
    }


@router.post("/recovery/authority")
async def recovery_authority(body: ClaimRequest, request: Request):
    binding, lease, operation = await current_claim(request, body.claim)
    return {**authority_payload(operation, lease), "claim": body.claim.model_dump(), "observation_only": True, "adp_org_id": binding.adp_org_id}


async def domain_request(binding, action, payload):
    from .domain_observation_transport import transport

    credential, context = transport(await secret(binding.observation_credential_secret_id))
    async with httpx.AsyncClient(timeout=25, follow_redirects=False, trust_env=False, verify=context) as client:
        response = await client.post(
            binding.observation_url.rstrip("/") + "/internal/controller/recovery/" + action, headers={"Authorization": credential}, json=payload
        )
    if response.status_code != 200 or len(response.content) > 262144:
        raise HTTPException(503, "domain recovery observation unavailable")
    return response.json()


async def observation(body, request, action):
    binding, _, _ = await current_claim(request, body.claim)
    result = await domain_request(binding, action, body.model_dump())
    await current_claim(request, body.claim)
    if not isinstance(result, dict) or result.get("claim") != body.claim.model_dump() or result.get("query_id") != body.query_id:
        raise HTTPException(503, "domain recovery observation binding unavailable")
    return {**result, "version": 1, "observation_only": True}


@router.post("/recovery/observe")
async def observe(body: ObserveRequest, request: Request):
    return await observation(body, request, "observe")


@router.post("/recovery/inventory")
async def inventory(body: InventoryRequest, request: Request):
    return await observation(body, request, "inventory")


@router.post("/recovery/lifecycle")
async def lifecycle(body: ObserveRequest, request: Request):
    return await observation(body, request, "lifecycle")


@router.post("/recovery/account-creation")
async def account_creation(body: ObserveRequest, request: Request):
    return await observation(body, request, "account-creation")


@router.post("/recovery/bootstrap")
async def bootstrap_recovery(body: ObserveRequest, request: Request):
    return await observation(body, request, "bootstrap")


@router.post("/recovery/settlement")
async def settlement(body: SettlementRequest, request: Request):
    binding, _, _, _, _, original, _ = await authenticated(request, mode="recovery")
    if (body.org_id, body.workspace_id) != (binding.org_id, original["workspace_id"]):
        raise HTTPException(403, "settlement tenant refused")
    result = await domain_request(binding, "settlement", body.model_dump())
    if result != {"receipt_id": body.receipt_id}:
        raise HTTPException(503, "settlement acknowledgement unavailable")
    return result


class ProviderSessionRequest(OperationRequest):
    region: str | None = Field(default=None, min_length=1, max_length=32)
    access_entry_arn: str | None = Field(default=None, max_length=2048)


from src.internal.credential_routes import get_secrets_manager  # noqa: E402
from src.shared.database import get_db  # noqa: E402


@router.post("/provider-session")
async def provider_session_route(body: ProviderSessionRequest, request: Request, db=Depends(get_db), sm=Depends(get_secrets_manager)):
    from src.auth.vault_delivery import DeliveryRefusedError
    from src.internal.domain_provider_session import provider_session
    from src.internal.sts_assume_service import STSAssumeError

    try:
        result = await provider_session(request, body, db, sm)
        from fastapi.responses import JSONResponse

        return JSONResponse(result, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})
    except (DeliveryRefusedError, STSAssumeError, ValueError, KeyError, TypeError):
        raise HTTPException(403, "paid provider session refused") from None


@router.post("/recover-uncredentialed")
async def recover_uncredentialed(body: DispatchRecoveryRequest, request: Request, db=Depends(get_db)):
    from src.internal.domain_provider_recovery import recover

    binding = producer(request, body)
    try:
        result = await recover(binding, body, bootstrap_store(), db, authorize_producer=lambda: producer(request, body))
    except (harness("identity").OperationRefused, ValueError, KeyError, TypeError):
        raise HTTPException(409, "original operation is not eligible for credential recovery") from None
    producer(request, body)
    return result


@router.post("/recover-unstarted-planning")
async def recover_unstarted_planning(body: DispatchRecoveryRequest, request: Request, db=Depends(get_db)):
    from src.internal.domain_provider_recovery import recover

    binding = producer(request, body)
    try:
        result = await recover(binding, body, bootstrap_store(), db, authorize_producer=lambda: producer(request, body), unstarted=True)
    except (harness("identity").OperationRefused, ValueError, KeyError, TypeError):
        raise HTTPException(409, "original planning start barrier unavailable") from None
    producer(request, body)
    return result


@router.post("/recover-interrupted-planning")
async def recover_interrupted_planning(body: DispatchRecoveryRequest, request: Request, db=Depends(get_db)):
    from src.internal.domain_provider_recovery import recover

    binding = producer(request, body)
    try:
        result = await recover(binding, body, bootstrap_store(), db, authorize_producer=lambda: producer(request, body), interrupted=True)
    except (harness("identity").OperationRefused, ValueError, KeyError, TypeError):
        raise HTTPException(409, "qualified interrupted planning evidence unavailable") from None
    producer(request, body)
    return result


@router.post("/recover-unstarted-bootstrap")
async def recover_unstarted_bootstrap(body: DispatchRecoveryRequest, request: Request, db=Depends(get_db)):
    from src.internal.domain_provider_recovery import recover

    binding = producer(request, body)
    try:
        result = await recover(binding, body, bootstrap_store(), db, authorize_producer=lambda: producer(request, body), bootstrap=True)
    except (harness("identity").OperationRefused, ValueError, KeyError, TypeError):
        raise HTTPException(409, "original bootstrap mutation barrier unavailable") from None
    producer(request, body)
    return result


@router.post("/complete-saved-plan")
async def complete_saved_plan(body: DispatchRecoveryRequest, request: Request, db=Depends(get_db)):
    from src.internal.domain_provider_recovery import recover

    binding = producer(request, body)
    try:
        result = await recover(binding, body, bootstrap_store(), db, authorize_producer=lambda: producer(request, body), completion=True)
    except (harness("identity").OperationRefused, ValueError, KeyError, TypeError):
        raise HTTPException(409, "original saved plan completion evidence unavailable") from None
    producer(request, body)
    return result


@router.post("/recover-settled-bootstrap")
async def recover_settled_bootstrap(body: DispatchRecoveryRequest, request: Request, db=Depends(get_db)):
    from src.internal.domain_provider_recovery import recover

    binding = producer(request, body)
    try:
        result = await recover(binding, body, bootstrap_store(), db, authorize_producer=lambda: producer(request, body), bootstrap=True, settled=True)
    except (harness("identity").OperationRefused, ValueError, KeyError, TypeError):
        raise HTTPException(409, "settled bootstrap source boundary unavailable") from None
    producer(request, body)
    return result


@router.post("/partial-apply-observation")
async def partial_apply_observation(body: PartialApplyObservation, request: Request, db=Depends(get_db)):
    from src.internal.domain_partial_apply import observe

    binding = producer(request, body)
    try:
        result = await observe(db, bootstrap_store(), binding, body)
    except (harness("identity").OperationRefused, ValueError, KeyError, TypeError):
        raise HTTPException(409, "original partial apply evidence unavailable") from None
    producer(request, body)
    return result


@router.post("/repair-partial-apply")
async def repair_partial_apply(body: DispatchRecoveryRequest, request: Request, db=Depends(get_db)):
    from src.internal.domain_partial_apply import recover

    binding = producer(request, body)
    try:
        result = await recover(binding, body, bootstrap_store(), db, authorize_producer=lambda: producer(request, body))
    except (harness("identity").OperationRefused, ValueError, KeyError, TypeError):
        raise HTTPException(409, "partial apply repair authority unavailable") from None
    producer(request, body)
    return result


@router.post("/provider-preflight")
async def provider_preflight_route(body: ProviderSessionRequest, request: Request, db=Depends(get_db), sm=Depends(get_secrets_manager)):
    from src.auth.vault_delivery import DeliveryRefusedError
    from src.internal.domain_failure_diagnostics import record
    from src.internal.domain_provider_session import provider_session

    try:
        return await provider_session(request, body, db, sm, preflight_only=True)
    except (DeliveryRefusedError, ValueError, KeyError, TypeError) as error:
        record(error)
        raise HTTPException(403, "paid provider preflight refused") from None
    except Exception as error:
        record(error)
        raise
