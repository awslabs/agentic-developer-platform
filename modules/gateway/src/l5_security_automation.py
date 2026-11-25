"""Start one repair Task under an explicitly saved Security preference.

Only original scans admitted with the preference qualify. ProductOperation is
the durable, leased journal; the ordinary Task admission transaction remains the
only dispatcher. No browser, bearer-token retention, scan retry or IAM changes.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from fastapi import HTTPException
from l5_services.models.configuration import ConfigurationVersion
from l5_services.models.evidence import AssessmentResult
from l5_services.models.run import Run
from l5_services.models.security_remediation import SecurityRemediation
from sqlalchemy import and_, exists, or_, select, update
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from src.l5_continuation_context import aware, digest
from src.l5_security_continuation import ContinuationSubject
from src.products.models import Product, ProductOperation

LOGGER = logging.getLogger(__name__)
OPERATION = "startContinuumAutoRemediation"
ACTIVE = ("queued", "running", "waiting")
LEASE_SECONDS = 180


def identifier(tenant, result):
    return str(uuid5(NAMESPACE_URL, f"{OPERATION}:{tenant}:{result}"))


def original_scan(run, settings):
    return (
        run.origin == "adp_submitted"
        and run.service_id == "security"
        and run.state == "succeeded"
        and run.input.get("capability") == "vulnerability_remediation"
        and "continuum_verification" not in run.input
        and "continuum_verification" not in (run.admission or {})
        and settings.get("continuum_auto_remediate") is True
        and settings.get("enabled") is True
    )


def status(job):
    if job is None:
        return {"state": "not_requested"}
    saved = job.receipt or {}
    return {
        "state": job.state,
        "stage": saved.get("stage", "queued"),
        "operation_id": job.id,
        "updated_at": aware(job.updated_at).isoformat(),
        **{key: saved[key] for key in ("reason_code", "artifact_id", "task_id") if saved.get(key)},
    }


async def read_status(backend, product_id, project_id, result_id):
    store = await backend.result_store(product_id, project_id, "security", remediation_read_only=True)
    result = await store.get(result_id)
    run = store.runs[result["run_id"]]
    # This includes the ordinary owner-scoped result read, even before a job exists.
    if run.admission["scope"].get("owner_id") != backend.actor.user_id:
        raise HTTPException(404, detail={"code": "not_found"})
    job = await backend.db.get(ProductOperation, (run.tenant_id, identifier(run.tenant_id, result_id)))
    return status(job)


async def discover(sessions):
    """Persist bounded candidates once, including later owner-revoked stops."""
    async with sessions() as db:
        query = (
            select(Run, ConfigurationVersion, AssessmentResult)
            .join(
                ConfigurationVersion,
                and_(
                    ConfigurationVersion.tenant_id == Run.tenant_id,
                    ConfigurationVersion.configuration_id == Run.configuration_id,
                    ConfigurationVersion.revision == Run.configuration_revision,
                ),
            )
            .join(AssessmentResult, and_(AssessmentResult.tenant_id == Run.tenant_id, AssessmentResult.run_id == Run.run_id))
            .where(
                Run.service_id == "security",
                Run.state == "succeeded",
                AssessmentResult.version == 1,
                ConfigurationVersion.settings["continuum_auto_remediate"].as_boolean().is_(True),
                ~exists(
                    select(ProductOperation.id).where(
                        ProductOperation.tenant_id == Run.tenant_id,
                        ProductOperation.operation == OPERATION,
                        ProductOperation.request["result_id"].as_string() == AssessmentResult.result_id,
                    )
                ),
            )
            .order_by(Run.deadline_at, AssessmentResult.result_id)
            .limit(25)
        )
        rows = list((await db.execute(query)).all())
        for run, version, result in rows:
            product = await db.get(Product, (run.tenant_id, run.product_id))
            owner = (run.admission or {}).get("scope", {}).get("owner_id")
            eligible = original_scan(run, version.settings) and bool(product and owner)
            now = datetime.now(UTC)
            request = {
                "run_id": run.run_id,
                "result_id": result.result_id,
                "configuration_id": run.configuration_id,
                "configuration_revision": run.configuration_revision,
                "subject": ContinuationSubject(
                    user_id=owner or "", org_id=run.tenant_id, team_id=product.team_id or "" if product else ""
                ).model_dump(),
            }
            db.add(
                ProductOperation(
                    tenant_id=run.tenant_id,
                    id=identifier(run.tenant_id, result.result_id),
                    actor_id=owner or "",
                    product_id=run.product_id,
                    project_id=run.project_id,
                    operation=OPERATION,
                    key_hash=digest(result.result_id),
                    request_hash=digest(request),
                    request=request,
                    state="queued" if eligible else "skipped",
                    receipt={"stage": "queued" if eligible else "ineligible_scan"},
                    expires_at=now + timedelta(hours=24),
                    created_at=now,
                    updated_at=now,
                )
            )
            try:
                await db.commit()
            except IntegrityError:
                # A different replica recorded this candidate. Never renew it.
                await db.rollback()
                return


def available(now):
    return and_(
        ProductOperation.operation == OPERATION,
        ProductOperation.state.in_(ACTIVE),
        or_(ProductOperation.retry_at.is_(None), ProductOperation.retry_at <= now),
        or_(ProductOperation.lease_until.is_(None), ProductOperation.lease_until <= now),
    )


async def claim(sessions):
    now = datetime.now(UTC)
    async with sessions() as db:
        job = await db.scalar(select(ProductOperation).where(available(now)).order_by(ProductOperation.updated_at).limit(1))
        if job is None:
            return None
        lease = str(uuid4())
        changed = await db.execute(
            update(ProductOperation)
            .where(ProductOperation.tenant_id == job.tenant_id, ProductOperation.id == job.id, available(now))
            .values(state="running", lease_owner=lease, lease_until=now + timedelta(seconds=LEASE_SECONDS), updated_at=now),
            execution_options={"synchronize_session": False},
        )
        identity = (job.tenant_id, job.id, lease)
        await db.commit()
        return identity if changed.rowcount == 1 else None


async def retain(db, identity, receipt, *, state="queued"):
    now = datetime.now(UTC)
    job = await db.get(ProductOperation, identity[:2], populate_existing=True)
    failures = min(10, job.attempt_count + 1) if job and state == "waiting" else 0
    if failures == 10:
        state = "blocked"
    changed = await db.execute(
        update(ProductOperation)
        .where(
            ProductOperation.tenant_id == identity[0],
            ProductOperation.id == identity[1],
            ProductOperation.lease_owner == identity[2],
            ProductOperation.state == "running",
            ProductOperation.lease_until > now,
        )
        .values(
            receipt=receipt,
            state=state,
            attempt_count=failures,
            updated_at=now,
            lease_owner=None,
            lease_until=None,
            retry_at=now + timedelta(seconds=30) if state == "waiting" else None,
        ),
        execution_options={"synchronize_session": False},
    )
    if changed.rowcount != 1:
        await db.rollback()
        raise HTTPException(409, detail={"code": "remediation_automation_lease_lost"})
    await db.commit()


async def authority(backend, job, *, admitting=False):
    from src.auth.l5_owner_delegation import _owner
    from src.tasks import http
    from src.tasks.human_authority import require_current_owner

    http.require_flag(http.FLAG_READ)
    http.require_flag("ADP_TASK_API_ADMISSION_ENABLED")

    if job.operation != OPERATION or job.request_hash != digest(job.request):
        raise HTTPException(409, detail={"code": "remediation_automation_scope_changed"})
    lease = job.lease_owner
    current_job = await backend.db.get(ProductOperation, (job.tenant_id, job.id), with_for_update=True, populate_existing=True)
    if (
        current_job is None
        or current_job.state != "running"
        or current_job.lease_owner != lease
        or current_job.lease_until is None
        or aware(current_job.lease_until) <= datetime.now(UTC)
    ):
        raise HTTPException(409, detail={"code": "remediation_automation_lease_lost"})
    await require_current_owner(backend.db, tenant=job.tenant_id, principal="human:" + job.actor_id)
    configuration, current = await _owner(backend, job.product_id, job.project_id, "security")
    run = await backend.db.get(Run, (job.tenant_id, job.request["run_id"]))
    pinned = await backend.db.get(ConfigurationVersion, (job.tenant_id, job.request["configuration_id"], job.request["configuration_revision"]))
    if (
        run is None
        or pinned is None
        or not original_scan(run, pinned.settings)
        or configuration.configuration_id != run.configuration_id
        or run.configuration_revision != pinned.revision
        or run.admission["scope"].get("owner_id") != job.actor_id
        or (run.product_id, run.project_id) != (job.product_id, job.project_id)
    ):
        raise HTTPException(409, detail={"code": "remediation_automation_scope_changed"})
    if not admitting:
        return run, pinned
    # Revoking then re-enabling never silently revives an earlier queued repair.
    versions = (
        await backend.db.scalars(
            select(ConfigurationVersion).where(
                ConfigurationVersion.tenant_id == job.tenant_id,
                ConfigurationVersion.configuration_id == configuration.configuration_id,
                ConfigurationVersion.revision >= pinned.revision,
                ConfigurationVersion.revision <= current.revision,
            )
        )
    ).all()
    if any(
        v.settings.get("continuum_auto_remediate") is not True
        or v.settings.get("enabled") is not True
        or "vulnerability_remediation" not in v.settings.get("capabilities", [])
        for v in versions
    ):
        raise HTTPException(409, detail={"code": "remediation_automation_disabled"})
    if aware(job.expires_at) <= datetime.now(UTC):
        raise HTTPException(409, detail={"code": "remediation_automation_expired"})
    for field, default in (("continuum_delivery_mode", "pull_request"), ("continuum_auto_rescan", False)):
        if pinned.settings.get(field, default) != current.settings.get(field, default):
            raise HTTPException(409, detail={"code": "remediation_automation_preferences_changed"})
    return run, pinned


def artifact_id(job, kind, content):
    raw = sha256((job.tenant_id + ":" + job.id + ":" + kind + ":" + sha256(content).hexdigest()).encode()).digest()[:16]
    return "art_" + str(UUID(bytes=raw, version=4))


async def upload(job, kind, content, content_type, *, artifacts=None):
    from src.tasks.artifacts import check_content, check_upload_metadata, storage_key
    from src.tasks.events import format_timestamp
    from src.tasks.read_store import ArtifactRecord
    from src.tasks.routes import get_store

    body = {"schema_version": "1.0", "content_type": content_type, "content_sha256": sha256(content).hexdigest(), "content_length": len(content)}
    check_upload_metadata(body)
    check_content(body, content)
    owner = "human:" + job.actor_id
    key = artifact_id(job, kind, content)
    record = ArtifactRecord(
        artifact_id=key,
        version=1,
        tenant_id=job.tenant_id,
        owner_principal_id=owner,
        content_type=content_type,
        content_sha256=body["content_sha256"],
        content_length=len(content),
        created_at=format_timestamp(aware(job.created_at)),
        expires_at=format_timestamp(aware(job.expires_at)),
        task_id=None,
        storage_key=storage_key(tenant_id=job.tenant_id, principal_id=owner, artifact_id=key, version=1),
    )
    stored = await run_in_threadpool((artifacts or get_store()).put_artifact, record=record, content=content)
    return stored.artifact_id


async def advance(backend, job, *, admission=None, artifacts=None):
    from l5_services import security_remediation as repair

    from src.agentauth.task_admission_routes import SubmitRequest, get_admission
    from src.tasks.authz import Caller
    from src.tasks.records import idempotency_partition, payload_digest

    run, pinned = await authority(backend, job)
    store = await backend.result_store(job.product_id, job.project_id, "security")
    store.security_remediation_initiation_id = job.id
    saved = dict(job.receipt or {})
    # A successful retry replaces the previous transient failure in the UI.
    saved.pop("reason_code", None)
    result_id = job.request["result_id"]
    if "body" not in saved:
        await authority(backend, job, admitting=True)
        result = await store.get(result_id)
        if result.get("coverage") != "complete":
            raise HTTPException(409, detail={"code": "remediation_scan_coverage_incomplete"})
        existing = await backend.db.scalar(
            select(SecurityRemediation).where(SecurityRemediation.tenant_id == job.tenant_id, SecurityRemediation.result_id == result_id).limit(1)
        )
        if existing is not None:
            return {
                **saved,
                "stage": "existing_repair",
                "artifact_id": existing.artifact_id,
                "reason_code": "remediation_already_prepared",
            }, "skipped"
        patches = (result.get("continuum") or {}).get("artifacts", [])
        candidates = sorted(
            (p for p in patches if p.get("artifactType") in {"PATCH", "REMEDIATION_PROPOSAL"}),
            key=lambda p: (p.get("artifactType") != "PATCH", p["artifactId"]),
        )
        if not candidates:
            return {**saved, "stage": "no_fixes"}, "complete"
        anchor = candidates[0]["artifactId"]
        defaults = await repair.context(store, result_id, anchor)
        body = {
            "repository_alias": defaults["repository_alias"],
            "acceptance_criteria": defaults["acceptance_criteria"],
            "review_constraints": defaults.get("review_constraints", []),
            "patch_artifact_ids": defaults["patch_artifact_ids"],
            "task_board": True,
            "auto_rescan": pinned.settings.get("continuum_auto_rescan") is True,
            "delivery_mode": pinned.settings.get("continuum_delivery_mode", "pull_request"),
        }
        return {**saved, "stage": "preparing", "artifact_id": anchor, "body": body}, "queued"
    anchor, body = saved["artifact_id"], saved["body"]
    row = await backend.db.get(SecurityRemediation, (job.tenant_id, result_id, anchor), populate_existing=True)
    if row and row.receipt.get("initiation_operation_id") != job.id:
        raise HTTPException(409, detail={"code": "remediation_already_prepared"})
    if saved.get("task_id"):
        await repair.inspect(store, result_id, anchor, task_id=saved["task_id"], continue_work=True)
        return {**saved, "stage": "task_started"}, "complete"
    # Observe accepted work before checking whether a new start is still allowed.
    # Lost responses reuse the immutable request/key; no alternate Task or retry.
    if row and row.receipt.get("state") == "reviewed":
        service = admission or get_admission()
        receipt = row.receipt
        caller = Caller("human:" + job.actor_id, job.tenant_id, frozenset({"adp-tasks/submit", "adp-tasks/artifacts"}))
        submit = SubmitRequest.model_validate(receipt["task_request"]).model_dump(exclude_unset=True)
        key = idempotency_partition(tenant=job.tenant_id, canonical_principal=caller.principal_id, idempotency_key=receipt["idempotency_key"])
        accepted = await run_in_threadpool(service.repository._read_idempotency, key)
        if accepted:
            from src.tasks.prepared_intent import require_live_request

            require_live_request(accepted)
            if accepted["request_digest"] != payload_digest(submit):
                raise HTTPException(409, detail={"code": "idempotency_conflict"})
            return {**saved, "stage": "connecting_task", "task_id": accepted["task_id"]}, "queued"
        await authority(backend, job, admitting=True)
        accepted = await service.admit(caller=caller, submit=submit, idempotency_key=receipt["idempotency_key"], db=backend.db)
        return {**saved, "stage": "connecting_task", "task_id": accepted["task_id"]}, "queued"
    await authority(backend, job, admitting=True)
    receipt = await repair.prepare(store, result_id, anchor, body)
    if receipt["state"] == "awaiting_artifacts":
        plan = receipt["patch_upload"]
        raw = plan["patch"].encode()
        ids = []
        for index, part in enumerate(plan["parts"]):
            await authority(backend, job, admitting=True)
            content = raw[part["offset"] : part["offset"] + part["content_length"]]
            if sha256(content).hexdigest() != part["content_sha256"]:
                raise HTTPException(409, detail={"code": "remediation_patch_digest_mismatch"})
            ids.append(await upload(job, f"evidence:{index}", content, plan["content_type"], artifacts=artifacts))
        await repair.prepare(store, result_id, anchor, {**body, "artifact_ids": ids})
        return {**saved, "stage": "preparing_task_board"}, "queued"
    if receipt["state"] == "awaiting_board":
        board = receipt["board_upload"]["content"].encode()
        key = await upload(job, "board", board, "application/json", artifacts=artifacts)
        await repair.prepare(store, result_id, anchor, {**body, "board_artifact_id": key})
        return {**saved, "stage": "admitting_task"}, "queued"
    raise HTTPException(409, detail={"code": "remediation_automation_requires_review"})


async def run(sessions, identity, *, backend_factory=None, driver=advance):
    from src.l5_queue_registry import publisher

    if backend_factory is None:
        from src.l5_integration import GatewayConfigurationBackend

        backend_factory = GatewayConfigurationBackend

    try:
        async with asyncio.timeout(120), sessions() as db:
            job = await db.get(ProductOperation, identity[:2], populate_existing=True)
            if job is None or job.state != "running" or job.lease_owner != identity[2] or aware(job.lease_until) <= datetime.now(UTC):
                return
            subject = ContinuationSubject.model_validate(job.request["subject"])
            if (subject.user_id, subject.org_id) != (job.actor_id, job.tenant_id):
                raise HTTPException(409, detail={"code": "remediation_automation_scope_changed"})
            backend = backend_factory(db, subject, publish=publisher("security"))
            receipt, state = await driver(backend, job)
            await retain(db, identity, receipt, state=state)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        from src.agentauth.model_policy import ModelPolicyError

        code = getattr(error, "code", "remediation_automation_unavailable")
        http_status = getattr(error, "status_code", getattr(error, "status", 503))
        if isinstance(error, ModelPolicyError):
            code, http_status = error.reason, 409
        if isinstance(error, HTTPException) and isinstance(error.detail, dict):
            code = error.detail.get("code", code)
        async with sessions() as db:
            job = await db.get(ProductOperation, identity[:2], populate_existing=True)
            if job is None or job.lease_owner != identity[2]:
                return
            transient = http_status >= 500 and aware(job.expires_at) > datetime.now(UTC)
            await retain(db, identity, {**(job.receipt or {}), "reason_code": code}, state="waiting" if transient else "blocked")
        LOGGER.warning("Continuum automatic start deferred", extra={"code": code})


async def maintain(sessions):
    from src.l5_queue_registry import publisher

    while True:
        try:
            if publisher("security") is not None:
                await discover(sessions)
                for _ in range(10):
                    identity = await claim(sessions)
                    if identity is None:
                        break
                    await run(sessions, identity)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.warning("Continuum automatic start discovery unavailable")
        await asyncio.sleep(10)
