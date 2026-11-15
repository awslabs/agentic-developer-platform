"""Operator-only first native Transform observations under current Product consent."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from l5_services.adapters.transform import isolation_probe
from l5_services.adapters.transform.qualification_candidate import ACTION, CONTROLS, CandidatePins, CandidateSelection, digest
from l5_services.api.bindings import _intent_hash, view_operation
from l5_services.models.configuration import Configuration
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from l5_services.transform_contract import TransformSettings
from sqlalchemy import select

from src.auth.l5_execution_scope import require_execution_scope
from src.l5_backend_transform import _s3
from src.products.source_routes import allowed_source_ref, service_visible_bindings
from src.shared.models.vault import CredentialServiceDelegation


def denied(code="transform_candidate_unavailable", status=409):
    return HTTPException(status, detail={"code": code})


def aware(value):
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)


async def installed_candidate(*, require_unexpired=True):
    """Verify immutable component evidence; only execution requires fresh evidence."""
    from hashlib import sha256

    try:
        reference = json.loads(os.environ["L5_TRANSFORM_OPERATOR_CANDIDATE_REF"])
        if (
            set(reference) != {"bucket", "key", "version", "sha256"}
            or any(not isinstance(value, str) or not value for value in reference.values())
            or reference["version"] == "null"
        ):
            raise ValueError("invalid installed reference")
        response = await asyncio.to_thread(_s3().get_object, Bucket=reference["bucket"], Key=reference["key"], VersionId=reference["version"])
        try:
            raw = await asyncio.to_thread(response["Body"].read, 1024 * 1024 + 1)
        finally:
            response["Body"].close()
        if len(raw) > 1024 * 1024 or response.get("VersionId") != reference["version"] or sha256(raw).hexdigest() != reference["sha256"]:
            raise ValueError("installed evidence differs")
        record = json.loads(raw)
        pins = CandidatePins.model_validate(record["pins"]).model_dump()
        proof = record["isolation"]
        expiry = datetime.fromisoformat(record["expires_at"])
        program = sha256(Path(isolation_probe.__file__).read_bytes()).hexdigest()
        if (
            record.get("schema") != "transform-operator-candidate/v1"
            or record.get("native_qualified") is not False
            or expiry.tzinfo is None
            or (require_unexpired and expiry <= datetime.now(UTC))
            or digest(proof) != pins["isolation_sha256"]
            or proof.get("node_name") != pins["node_name"]
            or proof.get("node_uid") != pins["node_uid"]
            or not isinstance(record.get("operator_ids"), list)
            or not record["operator_ids"]
            or {item["kind"] for item in proof["probes"]} != {"provider", "check"}
            or len(proof["probes"]) != 2
        ):
            raise ValueError("isolation evidence is not current")
        for item in proof["probes"]:
            image = pins["provider_image" if item["kind"] == "provider" else "check_image"]
            if (
                item["image"] != image
                or item["program_sha256"] != program
                or item.get("command") != ["python", "-m", "l5_services.adapters.transform.isolation_probe"]
                or set(item["observations"]) != CONTROLS
                or not all(value is True for value in item["observations"].values())
                or not item.get("pod_uid")
                or not item.get("output_sha256")
            ):
                raise ValueError("component probe does not prove installed image isolation")
        return record
    except HTTPException:
        raise
    except Exception:
        raise denied(status=503) from None


async def candidate_owner(backend, product_id, project_id, service_id, *, require_unexpired=True):
    if service_id != "transform" or backend.actor.account_type != "human" or not backend.actor.is_admin:
        raise denied("not_found", 404)
    config, version = await backend.current(product_id, project_id, service_id)
    installed = await installed_candidate(require_unexpired=require_unexpired)
    if (
        config.owner_id != backend.actor.user_id
        or backend.actor.user_id not in installed["operator_ids"]
        or installed["scope"] != {"tenant_id": config.tenant_id, "product_id": product_id, "project_id": project_id}
    ):
        raise denied("not_found", 404)
    return config, version, installed


async def selected_owner(backend, product_id, project_id, service_id):
    config, version, installed = await candidate_owner(backend, product_id, project_id, service_id)
    store, verified = await backend.binding_authority(product_id, project_id, service_id)
    grant = await backend.db.get(CredentialServiceDelegation, verified["authorization"]["delegation_id"], populate_existing=True)
    if grant is None or not {"source:pin", "source:read", "credential:session"} <= set(grant.operations or []):
        raise denied("delegation_denied", 403)
    await require_execution_scope(backend.db, grant)
    return config, version, installed, store, verified, grant


async def create_candidate(backend, product_id, project_id, service_id, body, key, etag):
    config, version, installed, store, verified, grant = await selected_owner(backend, product_id, project_id, service_id)
    # Serialize all first-native intents on this Product configuration. Distinct
    # request keys must never cause a replacement for an uncertain paid attempt.
    await backend.db.scalar(
        select(Configuration)
        .where(Configuration.tenant_id == config.tenant_id, Configuration.configuration_id == config.configuration_id)
        .with_for_update()
    )
    existing = (
        await backend.db.scalars(
            select(SetupIntent).where(
                SetupIntent.tenant_id == config.tenant_id,
                SetupIntent.configuration_id == config.configuration_id,
                SetupIntent.service_id == "transform",
                SetupIntent.request["action"].as_string() == ACTION,
            )
        )
    ).all()
    selected = body.model_dump(mode="json")
    for item in existing:
        if item.idempotency_key == key:
            if item.actor_id != backend.actor.user_id or item.request.get("selection") != selected:
                raise denied("idempotency_conflict")
            return view_operation(await store.operation(item.operation_id))
    for item in existing:
        prior = await store.operation(item.operation_id)
        same_candidate = (
            item.request.get("pins") == installed["pins"]
            and item.request.get("selection", {}).get("source_ref") == body.source_ref
            and item.request.get("transform_settings", {}).get("definition_ref") == version.settings.get("transform", {}).get("definition_ref")
        )
        if prior.state != "succeeded" or not (prior.readback_ref or {}).get("terminal_observed") or same_candidate:
            raise HTTPException(
                409,
                detail={
                    "code": "transform_candidate_exists",
                    "operation_id": item.operation_id,
                    "message": (
                        "Retain the original candidate. A new selection requires original terminal proof "
                        "and different installed pins, source or definition."
                    ),
                },
            )
    if body.configuration_revision != version.revision or etag != f'"{version.hash}"':
        raise denied("stale_revision", 412)
    transform = TransformSettings.model_validate(version.settings["transform"]).model_dump(exclude_none=True)
    if (
        body.source_ref not in version.settings.get("source_refs", [])
        or body.source_ref.get("record_type") != "repository_commit"
        or body.source_ref not in grant.sources
        or body.source_ref not in [allowed_source_ref(grant, binding) for binding in await service_visible_bindings(backend.db, grant)]
    ):
        raise denied("not_found", 404)
    if not all(transform.get(field) for field in ("definition_ref", "executor_binding_ref", "test_policy_ref", "goal_defaults")):
        raise denied("transform_candidate_selection_incomplete")
    limits = version.settings.get("limits") or {}
    if (
        body.agent_minutes > limits.get("agent_minutes", 0)
        or body.deadline_seconds > limits.get("deadline_seconds", 0)
        or body.max_cost > Decimal(limits.get("max_cost", "0"))
    ):
        raise denied("transform_candidate_budget_denied")

    # Use the Transform feature budget; the candidate allowance remains
    # separately retained because it is not represented as a normal Run.
    async def no_replay():
        return None

    await backend.budget_guard("transform")(backend.db, {**limits, "max_cost": str(body.max_cost)}, verified["scope"], datetime.now(UTC), no_replay)
    now = datetime.now(UTC)
    deadline = now + timedelta(seconds=body.deadline_seconds)
    if deadline >= min(aware(grant.expires_at), datetime.fromisoformat(installed["expires_at"])):
        raise denied("transform_candidate_deadline_denied")
    operation_id, work_id = str(uuid4()), str(uuid4())
    from l5_services.adapters.transform.baseline import pinned_test_policy

    policy = installed.get("transform_test_policy")
    pinned_test_policy({"transform_settings": transform, "transform_test_policy": policy})
    if policy["image_digest"] != installed["pins"]["check_image"].split("@", 1)[1]:
        raise denied("transform_candidate_test_policy_denied")
    request = {
        "transform_test_policy": policy,
        "action": ACTION,
        "configuration_revision": version.revision,
        "configuration_hash": version.hash,
        "selection": selected,
        "pins": installed["pins"],
        "transform_settings": transform,
        "provider_identity": {field: verified[field] for field in ("account_id", "region", "role_arn")},
        "deadline_at": deadline.isoformat(),
        "admitted_at": now.isoformat(),
        "scope": verified["scope"],
        "operation_id": operation_id,
        "purpose": ACTION,
        "qualified": False,
        "exclusions": version.settings.get("exclusions", []),
        "limits": {**limits, "max_cost": str(body.max_cost)},
        "capture_limits": {"max_bytes": 6 * 1024 * 1024, "max_files": 1000},
    }
    intent = SetupIntent(
        tenant_id=config.tenant_id,
        operation_id=operation_id,
        product_id=product_id,
        project_id=project_id,
        service_id="transform",
        actor_id=backend.actor.user_id,
        idempotency_key=key,
        configuration_id=config.configuration_id,
        scope=verified["scope"],
        request=request,
        binding_generation=grant.binding_generation,
        authorization=verified["authorization"],
        intent_hash="",
    )
    intent.intent_hash = _intent_hash(intent)
    operation = BindingOperation(
        tenant_id=config.tenant_id, operation_id=operation_id, action=ACTION, state="accepted", revision=1, gaps=[], attempts=0, reconcile_checks=0
    )
    work = SetupWork(
        tenant_id=config.tenant_id,
        work_id=work_id,
        operation_id=operation_id,
        generation=1,
        due_at=now,
        attempts=0,
        fence=0,
        dispatch_attempt_limit=1,
    )
    await store._persist_setup(intent, operation, work)
    # Publication failure does not discard the original intent. Normal dispatch
    # repair finds the same SetupWork and cannot allocate a second native case.
    from l5_services.dispatcher import dispatch_work

    if callable(backend.publish):
        await dispatch_work(backend.sessions, config.tenant_id, work_id, backend.publish, service_id="transform")
    return view_operation(operation)


def create_router(backend_dependency):
    router = APIRouter(
        prefix="/v1/products/{product_id}/projects/{project_id}/services/{service_id}/operator-qualification", tags=["l5-transform-operator"]
    )

    @router.post("", status_code=202)
    async def submit(
        product_id: str,
        project_id: str,
        service_id: str,
        body: CandidateSelection,
        response: Response,
        idempotency_key: str | None = Header(None, min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"),
        if_match: str | None = Header(None),
        backend=Depends(backend_dependency),
    ):
        if not idempotency_key or if_match is None:
            raise denied("precondition_required", 428)
        response.headers["Cache-Control"] = "no-store"
        return await create_candidate(backend, product_id, project_id, service_id, body, idempotency_key, if_match)

    @router.get("/{operation_id}")
    async def observe(product_id: str, project_id: str, service_id: str, operation_id: str, response: Response, backend=Depends(backend_dependency)):
        config, _, installed = await candidate_owner(backend, product_id, project_id, service_id, require_unexpired=False)
        # Retained history uses current Product/source/connection read authority.
        # Expired execution consent cannot authorize work or hide its outcome.
        store = await backend.binding_store(product_id, project_id, service_id)
        intent = await backend.db.get(SetupIntent, (backend.actor.org_id, operation_id), populate_existing=True)
        if (
            intent is None
            or intent.configuration_id != config.configuration_id
            or intent.actor_id != backend.actor.user_id
            or intent.request.get("action") != ACTION
        ):
            raise denied("not_found", 404)
        response.headers["Cache-Control"] = "no-store"
        return {
            **view_operation(await store.operation(operation_id)),
            "selection": intent.request,
            "installed_candidate_sha256": digest(installed),
            "installed_candidate_ref_sha256": digest(json.loads(os.environ["L5_TRANSFORM_OPERATOR_CANDIDATE_REF"])),
            "qualified": False,
            "normal_run_admitted": False,
        }

    return router
