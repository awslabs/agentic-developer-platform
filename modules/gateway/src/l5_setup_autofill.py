"""Product-scoped setup drafts and a durable handoff to the ordinary Task API."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from l5_services.models.setup_draft import SetupDraft
from l5_services.setup_autofill import (
    CAPABILITIES,
    FIELDS,
    PERSONA,
    RUNTIME_GAPS,
    SCHEMA_VERSION,
    SECURITY_CAPABILITIES,
    digest,
    service_for,
    task_request,
    values_for,
)
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from src.l5_setup_execution_contract import SetupExecutionInput
from src.product_onboarding.discovery import binding_fence, connection_fence
from src.products.gitlab_snapshots import connection_id as source_connection_id
from src.products.models import ProductSourceBinding
from src.products.routes import projected_profile, scoped_product
from src.products.source_routes import connection_access

Capability = Literal["investigation", "release_readiness", "release_verification", "threat_model", "code_review", "vulnerability_remediation"]


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    repository_binding_id: str | None = Field(default=None, min_length=1, max_length=36)
    repository_branch: str | None = Field(default=None, min_length=1, max_length=255)
    environment_binding_id: str = Field(min_length=1, max_length=36)


class DraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_revision: int = Field(ge=0)
    selection: Selection
    values: dict = Field(default_factory=dict, max_length=20)


class PrepareInput(DraftInput):
    instructions: str = Field(default="", max_length=4000)
    inspection_limit: int = Field(default=32, ge=8, le=64)
    execution: SetupExecutionInput | None = None


def denied(code, status=409):
    return HTTPException(status, detail={"code": code})


async def owner(backend, product_id, project_id, service_id, capability):
    if capability not in CAPABILITIES or service_id != service_for(capability):
        raise denied("not_found", 404)
    member, product, project = await scoped_product(backend.db, backend.actor, product_id, project_id)
    if backend.actor.account_type != "human" or product.archived_at is not None or project.archived_at is not None:
        raise denied("setup_owner_unavailable", 403)
    return member, product, project


def query(backend, product_id, project_id, owner_id, capability):
    return select(SetupDraft).where(
        SetupDraft.tenant_id == backend.actor.org_id,
        SetupDraft.product_id == product_id,
        SetupDraft.project_id == project_id,
        SetupDraft.owner_id == owner_id,
        SetupDraft.service_id == service_for(capability),
        SetupDraft.capability == capability,
    )


async def options(backend, product_id, project_id, product, project):
    profile = await projected_profile(backend.db, backend.actor, product, project)
    shared = profile.get("shared_profile") or {}
    resources = shared.get("resources") or []
    labels = {binding["id"]: item for item in resources for binding in item.get("bindings", []) if binding.get("project_id") == project_id}
    rows = (
        await backend.db.scalars(
            select(ProductSourceBinding)
            .where(
                ProductSourceBinding.tenant_id == backend.actor.org_id,
                ProductSourceBinding.project_id == project_id,
                ProductSourceBinding.kind.in_(["repository", "environment", "pipeline"]),
                ProductSourceBinding.unlinked_at.is_(None),
                ProductSourceBinding.status != "revoked",
            )
            .order_by(ProductSourceBinding.id)
            .limit(101)
        )
    ).all()
    if len(rows) > 100:
        raise denied("setup_source_options_incomplete")
    available, resolved = [], {}
    for binding in rows:
        if binding.kind == "environment" and binding.provider != "aws":
            continue
        if binding.kind == "repository" and binding.provider not in {"github", "gitlab"}:
            continue
        connection = await connection_access(backend.db, backend.actor, binding)
        if connection is None:
            continue
        observed = labels.get(binding.id, {})
        record = {
            "binding_id": binding.id,
            "kind": binding.kind,
            "provider": binding.provider,
            "label": observed.get("label") or binding.desired.get("display_name") or binding.native_id,
            "native_id": binding.native_id,
            "namespace": binding.namespace,
            "revision": binding.revision,
            "status": binding.status,
            "source_revision": binding.desired.get("source_revision"),
            "connection_id": source_connection_id(binding),
        }
        if binding.kind == "pipeline":
            record["repository_id"] = binding.desired.get("repository_id")
            record["connection_id"] = binding.installation_id
        if binding.kind == "environment":
            record["label"] = (binding.desired.get("environment") or {}).get("name") or record["label"]
            record.update(account_id=binding.namespace, region=binding.native_id)
            environments = [item for item in shared.get("environments", []) if item.get("resource_id") == observed.get("id")]
            if len(environments) == 1:
                record["deployment_target"] = environments[0].get("deployment_target") or None
        available.append(record)
        resolved[binding.id] = (binding, connection)
    return profile, available, resolved


def choose(selection, available, resolved, capability):
    by_id = {item["binding_id"]: item for item in available}
    repo = by_id.get(selection.repository_binding_id)
    env = by_id.get(selection.environment_binding_id)
    if not env or env["kind"] != "environment":
        raise denied("setup_selection_unavailable", 422)
    if capability in {"investigation", "threat_model"}:
        if selection.repository_binding_id is not None and (not repo or repo["kind"] != "repository"):
            raise denied("setup_selection_unavailable", 422)
        return repo, env, resolved[env["binding_id"]]
    if not repo or repo["kind"] != "repository":
        raise denied("setup_selection_unavailable", 422)
    return repo, env, resolved[repo["binding_id"]]


async def setup_caller(request, backend):
    from src.tasks.errors import TaskApiError
    from src.tasks.routes import caller_for, get_store

    try:
        caller = await caller_for(request, backend.db)
        caller.require("adp-tasks/submit")
        await run_in_threadpool(get_store().require_policy, tenant=caller.tenant_id, principal=caller.principal_id, persona=PERSONA)
        return caller
    except TaskApiError as error:
        raise HTTPException(error.status, detail={"code": error.code, "message": error.message}) from None


async def _task_status(request, backend, draft):
    if draft is None or not draft.task:
        return None
    from src.tasks import authz
    from src.tasks.records import idempotency_partition, payload_digest
    from src.tasks.routes import caller_for, get_store

    caller = await caller_for(request, backend.db)
    if caller.tenant_id != draft.tenant_id or caller.principal_id != draft.task["principal_id"]:
        raise denied("setup_task_owner_changed", 403)
    store = get_store()
    partition = idempotency_partition(tenant=caller.tenant_id, canonical_principal=caller.principal_id, idempotency_key=draft.task["idempotency_key"])
    receipt = await run_in_threadpool(store.repository._read_idempotency, partition)
    result = {
        "idempotency_key": draft.task["idempotency_key"],
        "request": draft.task["request"],
        "status": "prepared",
        "task_id": None,
        "discovery_evidence": [e for read in draft.task.get("inspections", []) for e in read["evidence"]],
        "discovery_reads": [read["query"] for read in draft.task.get("inspections", [])],
        "execution": draft.task.get("execution"),
        "previous_task_ids": [item["prior_task_id"] for item in draft.task.get("continuations", [])]
        + [item["task_id"] for item in draft.task.get("previous_access_attempts", [])],
    }
    if receipt:
        if receipt["request_digest"] != payload_digest(draft.task["request"]):
            raise denied("setup_task_request_changed")
        from src.tasks.prepared_intent import require_live_request

        require_live_request(receipt)
        record = await run_in_threadpool(authz.authorize_task, caller, store, receipt["task_id"])
        result.update(task_id=record.task_id, status=record.status)
    return result


async def task_status(request, backend, draft):
    from src.tasks.errors import TaskApiError
    from src.tasks.store import TaskStoreError

    try:
        return await _task_status(request, backend, draft)
    except TaskApiError as error:
        if error.status != 503:
            raise HTTPException(error.status, detail={"code": error.code, "message": error.message}) from None
    except HTTPException as error:
        if error.status_code != 503:
            raise
    except TaskStoreError:
        pass
    if not draft or not draft.task:
        raise denied("setup_task_unavailable", 503)
    # Draft editing remains available while the Task service is unavailable.
    return {"idempotency_key": draft.task["idempotency_key"], "request": draft.task["request"], "status": "unavailable", "task_id": None}


def source_fence(resolved, profile):
    return (
        profile["revision"],
        tuple(
            (key, binding_fence(binding), binding.revision, deepcopy(binding.desired), connection_fence(connection))
            for key, (binding, connection) in sorted(resolved.items())
        ),
    )


def view(draft, capability, available, profile, task=None):
    return {
        "schema_version": SCHEMA_VERSION,
        "capability": capability,
        "revision": draft.revision if draft else 0,
        "values": draft.values if draft else {},
        "selection": draft.selection if draft else None,
        "options": available,
        "profile_revision": profile["revision"],
        "task": task,
        "fields": list(FIELDS[capability]),
        "runtime_ready": False,
        "runtime_gaps": RUNTIME_GAPS[capability],
    }


async def persist(backend, current, member, product_id, project_id, capability, body, task=None):
    try:
        values = values_for(capability, body.values)
    except ValueError as error:
        raise HTTPException(422, detail={"code": "setup_values_invalid", "message": str(error)}) from None
    revision = current.revision if current else 0
    if body.expected_revision != revision:
        raise denied("stale_setup_draft", 412)
    if current:
        updates = {"values": values, "selection": body.selection.model_dump(), "revision": revision + 1}
        if task is not None:
            updates["task"] = task
        changed = await backend.db.execute(
            update(SetupDraft)
            .where(
                SetupDraft.tenant_id == current.tenant_id,
                SetupDraft.draft_id == current.draft_id,
                SetupDraft.revision == revision,
            )
            .values(**updates)
        )
        if changed.rowcount != 1:
            raise denied("stale_setup_draft", 412)
    else:
        current = SetupDraft(
            tenant_id=backend.actor.org_id,
            draft_id=str(uuid4()),
            product_id=product_id,
            project_id=project_id,
            owner_id=member.id,
            service_id=service_for(capability),
            capability=capability,
            revision=1,
            selection=body.selection.model_dump(),
            values=values,
            task=task,
        )
        backend.db.add(current)
    try:
        await backend.db.commit()
    except IntegrityError:
        await backend.db.rollback()
        raise denied("stale_setup_draft", 412) from None
    await backend.db.refresh(current)
    return current


def create_router(backend_dependency):
    router = APIRouter(prefix="/v1/products/{product_id}/projects/{project_id}/services/{service_id}/setup-drafts")

    @router.get("/{capability}")
    async def read(
        product_id: str,
        project_id: str,
        service_id: str,
        capability: Capability,
        request: Request,
        response: Response,
        backend=Depends(backend_dependency),
    ):
        member, product, project = await owner(backend, product_id, project_id, service_id, capability)
        profile, available, _ = await options(backend, product_id, project_id, product, project)
        current = await backend.db.scalar(query(backend, product_id, project_id, member.id, capability))
        response.headers["Cache-Control"] = "no-store"
        return view(current, capability, available, profile, await task_status(request, backend, current))

    @router.put("/{capability}")
    async def save(
        product_id: str,
        project_id: str,
        service_id: str,
        capability: Capability,
        body: DraftInput,
        request: Request,
        response: Response,
        backend=Depends(backend_dependency),
    ):
        member, product, project = await owner(backend, product_id, project_id, service_id, capability)
        profile, available, resolved = await options(backend, product_id, project_id, product, project)
        choose(body.selection, available, resolved, capability)
        current = await backend.db.scalar(query(backend, product_id, project_id, member.id, capability))
        current = await persist(backend, current, member, product_id, project_id, capability, body)
        response.headers["Cache-Control"] = "no-store"
        return view(current, capability, available, profile, await task_status(request, backend, current))

    @router.post("/{capability}/prepare")
    async def prepare(
        product_id: str,
        project_id: str,
        service_id: str,
        capability: Capability,
        body: PrepareInput,
        request: Request,
        response: Response,
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"),
        backend=Depends(backend_dependency),
    ):
        from src.l5_setup_evidence import repository_evidence

        member, product, project = await owner(backend, product_id, project_id, service_id, capability)
        caller = await setup_caller(request, backend)
        profile, available, resolved = await options(backend, product_id, project_id, product, project)
        repository, environment, (binding, connection) = choose(body.selection, available, resolved, capability)
        current = await backend.db.scalar(query(backend, product_id, project_id, member.id, capability))
        prior = await task_status(request, backend, current)
        request_digest = digest(body.model_dump(mode="json"))
        if current and current.task and current.task.get("client_key") == idempotency_key:
            if current.task.get("input_digest") != request_digest:
                raise denied("idempotency_conflict")
            return view(current, capability, available, profile, prior)
        if prior and prior["status"] not in {"completed", "failed", "cancelled"}:
            raise denied("setup_task_in_progress")
        previous_access = None
        if current and (current.task or {}).get("execution", {}).get("phase") not in {None, "discovering", "ready"}:
            from src.l5_setup_access_execution import repeatable_access_failure

            if not await repeatable_access_failure(backend, current, prior):
                raise denied("setup_execution_continuation_required")
            previous_access = deepcopy(current.task)
        if body.expected_revision != (current.revision if current else 0):
            raise denied("stale_setup_draft", 412)
        try:
            values = values_for(capability, body.values)
        except ValueError as error:
            raise HTTPException(422, detail={"code": "setup_values_invalid", "message": str(error)}) from None
        evidence = [
            {
                "id": "product_selection",
                "kind": "product_profile",
                "value": {
                    "repository": repository,
                    "environment": environment,
                    "pipelines": [
                        item
                        for item in available
                        if repository is not None
                        and item["kind"] == "pipeline"
                        and item.get("repository_id") == repository["native_id"]
                        and item["provider"] == repository["provider"]
                        and item.get("connection_id") == binding.installation_id
                    ],
                },
            }
        ]
        fence = source_fence(resolved, profile)
        if capability in SECURITY_CAPABILITIES:
            if body.execution is not None:
                raise denied("security_setup_execution_not_supported", 422)
            from src.l5_setup_security_evidence import security_evidence

            evidence.extend(await security_evidence(backend, product_id, project_id, body.selection, resolved, capability))
            if repository:
                from src.l5_setup_repository_reader import inspect_repository

                repo_binding, repo_connection = resolved[repository["binding_id"]]
                evidence.extend(
                    await inspect_repository(
                        repo_binding, repo_connection, {"kind": "repository_identity", "branch": body.selection.repository_branch}
                    )
                )
        elif capability == "investigation":
            from src.l5_setup_incident_evidence import incident_evidence

            evidence.extend(await incident_evidence(backend, product_id, project_id, binding, access_profile=values.get("access_profile")))
            if repository:
                from src.l5_setup_repository_reader import inspect_repository

                # Incident discovery expires the session when rechecking AWS
                # evidence. Reload source objects and authority before using
                # the selected repository; expired ORM access cannot await I/O.
                member, product, project = await owner(backend, product_id, project_id, service_id, capability)
                profile, available, resolved = await options(backend, product_id, project_id, product, project)
                choose(body.selection, available, resolved, capability)
                if fence != source_fence(resolved, profile):
                    raise denied("setup_sources_changed", 412)
                repo_binding, repo_connection = resolved[repository["binding_id"]]
                evidence.extend(
                    await inspect_repository(
                        repo_binding, repo_connection, {"kind": "repository_identity", "branch": body.selection.repository_branch}
                    )
                )
        else:
            evidence.extend(await repository_evidence(binding, connection, body.values.get("branch")))
        # Recheck the selected Product and connection after provider reads.
        backend.db.expire_all()
        member, product, project = await owner(backend, product_id, project_id, service_id, capability)
        profile, available, resolved = await options(backend, product_id, project_id, product, project)
        choose(body.selection, available, resolved, capability)
        if fence != source_fence(resolved, profile):
            raise denied("setup_sources_changed", 412)
        context = {
            "schema_version": SCHEMA_VERSION,
            "service_id": service_id,
            "context_id": str(uuid4()),
            "capability": capability,
            "product_id": product_id,
            "project_id": project_id,
            "profile_revision": profile["revision"],
            "selection": body.selection.model_dump(),
            "current_values": values,
            "evidence": evidence,
            "runtime_gaps": RUNTIME_GAPS[capability],
            **(
                {
                    "discovery": {
                        "version": 3 if capability in SECURITY_CAPABILITIES else 2,
                        "max_reads": body.inspection_limit,
                        "source_digest": digest(jsonable_encoder(fence[1])),
                    }
                }
                if capability == "investigation" or capability in SECURITY_CAPABILITIES
                else {}
            ),
        }
        if body.execution is not None:
            from src.l5_setup_execution_contract import prepare_execution

            context["execution"] = await prepare_execution(backend, product_id, project_id, capability, body.execution, evidence)
        submission = task_request(context, body.instructions)
        if len(json.dumps(submission).encode()) > 42000:
            raise denied("setup_evidence_too_large", 413)
        task = {
            "client_key": idempotency_key,
            "input_digest": request_digest,
            "principal_id": caller.principal_id,
            "idempotency_key": "l5-setup-" + context["context_id"],
            "request": submission,
            "prepared_at": datetime.now(UTC).isoformat(),
        }
        if previous_access is not None:
            history = previous_access.pop("previous_access_attempts", [])
            task["previous_access_attempts"] = history + [{"task_id": prior["task_id"], "previous": previous_access}]
        if "execution" in context:
            task["execution"] = {
                "phase": "discovering",
                "effects": {},
                "configuration_hash": context["execution"]["configuration_hash"],
                "configuration_revision": context["execution"]["configuration_revision"],
            }
        current = await backend.db.scalar(query(backend, product_id, project_id, member.id, capability).execution_options(populate_existing=True))
        current = await persist(backend, current, member, product_id, project_id, capability, body, task)
        response.headers["Cache-Control"] = "no-store"
        return view(current, capability, available, profile, await task_status(request, backend, current))

    from src.l5_setup_task_recovery import create_router as create_continuation_router

    router.include_router(create_continuation_router(backend_dependency))
    return router
