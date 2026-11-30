"""Admit a Product release through the existing owner-scoped Task API."""

import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.task_admission import TaskAdmissionError
from src.agentauth.task_admission_routes import get_admission
from src.agentauth.task_release_settings import release_configuration_from_setup
from src.agentauth.task_release_target import resolve_release_target
from src.agentauth.task_repository_policy import TaskRepositoryPolicyError, repositories
from src.agentauth.task_service_policy import TaskServicePolicyStore
from src.products.configuration import ReleaseAgentSetup
from src.products.models import Product, ProductOperation, ProductProjectBinding, Project
from src.products.shared_profile import product_bindings, resource_id
from src.products.work_scope import ProjectAttribution
from src.tasks import http
from src.tasks.authz import Caller
from src.tasks.human_authority import require_current_owner, resolve_human

OPERATION = "releaseTask"
logger = logging.getLogger(__name__)


async def release_owner(db, actor, product):
    if actor.account_type != "human" or product.owner_user_id != actor.user_id:
        raise HTTPException(403, detail={"code": "release_owner_required"})
    http.require_flag(http.FLAG_READ)
    http.require_flag("ADP_TASK_API_ADMISSION_ENABLED")
    principal, tenant, scopes = await resolve_human(actor, db)
    if tenant != product.tenant_id:
        raise HTTPException(403, detail={"code": "release_owner_required"})
    if "adp-tasks/submit" not in scopes:
        raise HTTPException(403, detail={"code": "release_submit_required"})
    return Caller(principal_id=principal, tenant_id=tenant, scopes=scopes)


async def release_request(db, product, project, caller, admission, *, setup=None):
    try:
        setup = setup or ReleaseAgentSetup.model_validate((project.configuration or {})["release_agent_setup"])
        pipeline = (product.profile_configuration or {})["delivery"]["pipelines"][setup.pipeline_id]
        environment = (product.profile_configuration or {})["environments"][setup.target_environment_id]
        if (
            setup.target_environment_id != pipeline["environment_id"]
            or pipeline.get("purpose") != "deployment"
            or not pipeline.get("release_contract")
            or environment.get("deployment_target") != pipeline["release_contract"]["resource_id"]
        ):
            raise ValueError("release target is unavailable")
        matching = [
            source
            for source, _ in await product_bindings(db, product)
            if source.kind == "repository" and source.status == "healthy" and resource_id(source) == pipeline["repository_id"]
        ]
        if len({resource_id(source) for source in matching}) != 1:
            raise ValueError("release source is unavailable")
        policy = await run_in_threadpool(admission.policies.get, tenant_id=caller.tenant_id, canonical_principal_id=caller.principal_id)
        eligible = [
            alias
            for alias, binding in repositories(policy).items()
            if binding["provider"] == matching[0].provider and binding["repository_id"] == matching[0].native_id and binding.get("source_revision")
        ]
        if len(eligible) != 1:
            raise ValueError("enrolled repository is unavailable or ambiguous")
        release_configuration_from_setup(
            setup,
            profile=product.profile_configuration,
            repository={"binding": repositories(policy)[eligible[0]]},
            repository_resource_id=resource_id(matching[0]),
            scope=ProjectAttribution(product.tenant_id, product.id, project.id, product.revision),
            revision=product.revision,
        )
        await resolve_release_target(
            db,
            identity=SimpleNamespace(tenant=caller.tenant_id, canonical_principal=caller.principal_id),
            frozen={"pipeline": pipeline, "configuration_revision": product.revision},
            scope={"tenant_id": product.tenant_id, "product_id": product.id, "project_id": project.id},
        )
    except (KeyError, TypeError, ValueError, AttributeError, TaskRepositoryPolicyError, OperationRefusedError):
        raise HTTPException(422, detail={"code": "release_setup_unavailable"}) from None
    return {
        "schema_version": "1.0",
        "persona": "agent-task-gpt-developer",
        "instructions": (
            "Release the Product's selected revision to its selected environment. "
            "Run the required checks and verify deployment evidence. Do not merge or roll back automatically."
        ),
        "product_id": product.id,
        "project_id": project.id,
        "inputs": {"repository_binding": eligible[0], "release": {"configuration_revision": product.revision}},
        "acceptance_criteria": ["Verify the selected release against its critical checks and deployment target."],
    }


async def submit_release(db, product, project, caller, *, revision, key, admission=None, scheduled=False):
    if product.revision != revision:
        raise HTTPException(412, detail={"code": "stale_revision"})
    if product.archived_at or project.archived_at or product.owner_user_id != caller.principal_id.removeprefix("human:"):
        raise HTTPException(403, detail={"code": "release_owner_required"})
    await require_current_owner(db, tenant=product.tenant_id, principal=caller.principal_id)
    admission = admission or get_admission()
    request = await release_request(db, product, project, caller, admission)
    key_hash = hashlib.sha256(key.encode()).hexdigest()
    existing = await db.scalar(
        select(ProductOperation).where(
            ProductOperation.tenant_id == product.tenant_id,
            ProductOperation.actor_id == product.owner_user_id,
            ProductOperation.operation == OPERATION,
            ProductOperation.key_hash == key_hash,
        )
    )
    if existing is not None:
        if existing.request != request:
            raise HTTPException(409, detail={"code": "idempotency_conflict"})
        return existing.receipt
    try:
        receipt = await admission.admit(caller=caller, submit=request, idempotency_key=key, db=db)
    except TaskAdmissionError as error:
        raise HTTPException(error.status, detail={"code": error.code}) from None
    now = datetime.now(UTC)
    record = ProductOperation(
        tenant_id=product.tenant_id,
        actor_id=product.owner_user_id,
        product_id=product.id,
        project_id=project.id,
        operation=OPERATION,
        key_hash=key_hash,
        request_hash=hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest(),
        request=request,
        receipt={"task_id": receipt["task_id"], "status_url": receipt["status_url"], "scheduled": scheduled},
        expires_at=now + timedelta(days=30),
    )
    db.add(record)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await db.scalar(
            select(ProductOperation).where(
                ProductOperation.tenant_id == product.tenant_id,
                ProductOperation.actor_id == product.owner_user_id,
                ProductOperation.operation == OPERATION,
                ProductOperation.key_hash == key_hash,
            )
        )
        if existing is None or existing.request != request:
            raise HTTPException(409, detail={"code": "idempotency_conflict"}) from None
        return existing.receipt
    return record.receipt


async def latest_release(db, product, project):
    return (
        await db.scalars(
            select(ProductOperation)
            .where(
                ProductOperation.tenant_id == product.tenant_id,
                ProductOperation.product_id == product.id,
                ProductOperation.project_id == project.id,
                ProductOperation.operation == OPERATION,
                ProductOperation.actor_id == product.owner_user_id,
            )
            .order_by(ProductOperation.created_at.desc())
            .limit(1)
        )
    ).first()


async def admit_scheduled_occurrences(factory, *, now=None, admission=None):
    """Resolve each due nightly occurrence against current setup and owner rights."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    async with factory() as db:
        candidates = (
            await db.execute(
                select(Product.tenant_id, Product.id, Project.id)
                .join(
                    ProductProjectBinding,
                    (ProductProjectBinding.tenant_id == Product.tenant_id)
                    & (ProductProjectBinding.product_id == Product.id)
                    & (ProductProjectBinding.valid_to.is_(None)),
                )
                .join(Project, (Project.tenant_id == ProductProjectBinding.tenant_id) & (Project.id == ProductProjectBinding.project_id))
                .where(Project.configuration["release_agent_setup"]["schedule_enabled"].as_boolean().is_(True))
            )
        ).all()
    for tenant_id, product_id, project_id in candidates:
        async with factory() as db:
            try:
                product = await db.get(Product, (tenant_id, product_id))
                project = await db.get(Project, (tenant_id, project_id))
                if not product or not project or product.archived_at or project.archived_at:
                    continue
                setup = ReleaseAgentSetup.model_validate((project.configuration or {})["release_agent_setup"])
                if not setup.schedule_enabled or not setup.schedule or not setup.timezone:
                    continue
                local = now.astimezone(ZoneInfo(setup.timezone))
                if local.strftime("%H:%M") != setup.schedule:
                    continue
                http.require_flag(http.FLAG_READ)
                http.require_flag("ADP_TASK_API_HUMAN_ENABLED")
                http.require_flag("ADP_TASK_API_ADMISSION_ENABLED")
                principal = "human:" + product.owner_user_id
                await require_current_owner(db, tenant=tenant_id, principal=principal)
                policy = await run_in_threadpool(TaskServicePolicyStore().get, tenant_id=tenant_id, canonical_principal_id=principal)
                if not policy or policy.get("status") != "active" or "submit" not in policy.get("task_scopes", []):
                    continue
                caller = Caller(
                    principal_id=principal,
                    tenant_id=tenant_id,
                    scopes=frozenset("adp-tasks/" + scope for scope in policy["task_scopes"]),
                )
                occurrence = f"{tenant_id}:{product_id}:{project_id}:{local.date()}:{setup.schedule}"
                key = "release-schedule-" + hashlib.sha256(occurrence.encode()).hexdigest()
                await submit_release(db, product, project, caller, revision=product.revision, key=key, admission=admission, scheduled=True)
            except asyncio.CancelledError:
                raise
            except Exception:
                await db.rollback()
                logger.exception("Scheduled Release Agent occurrence unavailable", extra={"product_id": product_id})


async def maintain_release_schedule(factory):
    while True:
        try:
            await admit_scheduled_occurrences(factory)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Release Agent schedule tick unavailable")
        await asyncio.sleep(30)
