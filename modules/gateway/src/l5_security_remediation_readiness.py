"""One ordinary binding check refreshes expiring Security scan readiness.

The normal control path owns provider readback and its next binding generation.
Its ordinary owner grant then authorizes work at that generation; this workflow
never edits readiness evidence or extends its fifteen-minute validity.
"""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from fastapi import HTTPException
from l5_services.api.bindings import _intent_hash
from l5_services.api.configuration import view
from l5_services.continuum_authority import control_key
from l5_services.models.setup import SetupIntent
from l5_services.security_registration import current_continuum, current_registration
from sqlalchemy import select


def conflict(code):
    return HTTPException(409, detail={"code": code})


def require_consent_window(request, deadline_seconds):
    """A retained authorization cannot silently gain a later expiry on resume."""
    try:
        expires = datetime.fromisoformat(request["expires_at"].replace("Z", "+00:00"))
        valid = expires.tzinfo is not None and expires > datetime.now(UTC) + timedelta(seconds=deadline_seconds)
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise HTTPException(
            409,
            detail={
                "code": "remediation_consent_expired",
                "message": (
                    "The saved verification authorization no longer covers a complete scan. "
                    "Review the Security execution delegation before proceeding."
                ),
            },
        )


def key(plan, step):
    return sha256(json.dumps({"rescan": plan["idempotency_key"], "step": step}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def identity(binding):
    return {
        "connection_ref": binding.connection_ref,
        "native_resource_ref": binding.native_resource_ref,
        "provider_identity": {field: (binding.provider_identity or {}).get(field) for field in ("account_id", "role_arn", "region")},
    }


def check_request(binding, version):
    request = {"action": "check", "configuration_revision": version.revision, "binding_id": binding.binding_id}
    models = [item for item in binding.readiness or [] if item.get("kind") == "threat_model"]
    if len(models) > 1:
        raise conflict("remediation_readiness_model_unverified")
    if models:
        model = models[0].get("native_model_ref")
        if not isinstance(model, dict) or model.get("record_type") != "threat_model":
            raise conflict("remediation_readiness_model_unverified")
        # Expiry invalidates qualification, not the retained model identity.
        # The normal provider check must re-read this exact model/revision.
        request["native_model_ref"] = deepcopy(model)
    return request


async def selected(backend, product_id, project_id, plan, journal):
    configuration, version = await backend.current(product_id, project_id, "security")
    binding = await backend.get_binding(product_id, project_id, "security", plan["binding_id"])
    original = await backend.get_run(product_id, project_id, "security", plan["source_run_id"])
    workflow = await journal.read()
    expected = workflow.get("configuration") or {}
    settings = version.settings
    from src.auth import l5_continuum_scope as continuum

    verification = (workflow.get("initial") or {}).get(continuum.CONSENT)
    expected_source = continuum.parent_source(verification) if workflow.get("mode") == continuum.MODE and verification else plan["source_ref"]
    if workflow.get("mode") == continuum.MODE:
        if (
            not verification
            or await continuum.resolve(
                backend.db,
                tenant_id=backend.actor.org_id,
                product_id=product_id,
                project_id=project_id,
                owner_id=backend.actor.user_id,
                ref=verification["selector"],
            )
            != verification
        ):
            raise conflict("remediation_readiness_scope_changed")
    if (
        backend.actor.account_type != "human"
        or configuration.owner_id != backend.actor.user_id
        or binding.binding_id != plan["binding_id"]
        or (original.tenant_id, original.product_id, original.project_id, original.service_id, original.configuration_id, original.binding_id)
        != (backend.actor.org_id, product_id, project_id, "security", configuration.configuration_id, plan["binding_id"])
        or original.admission.get("scope", {}).get("owner_id") != backend.actor.user_id
        or original.admission.get("connection_ref") != binding.connection_ref
        or original.admission.get("native_space_ref") != binding.native_resource_ref
        or any(
            original.admission.get("provider_identity", {}).get(field) != (binding.provider_identity or {}).get(field)
            for field in ("account_id", "role_arn", "region")
        )
        or original.admission.get("continuum") != settings.get("continuum")
        or (version.revision, version.hash) != (expected.get("revision"), expected.get("hash"))
        or (binding.tenant_id, binding.product_id, binding.project_id, binding.service_id, binding.configuration_id)
        != (backend.actor.org_id, product_id, project_id, "security", configuration.configuration_id)
        or binding.connection_ref != settings.get("connection_ref")
        or binding.scope != view(configuration, version)["scope"]
        or settings.get("enabled") is not True
        or "vulnerability_remediation" not in settings.get("capabilities", [])
        or (settings.get("source_refs") or []).count(expected_source) != 1
        or settings.get("continuum") != (workflow.get("initial") or {}).get("desired_settings", {}).get("continuum")
    ):
        raise conflict("remediation_readiness_scope_changed")
    return configuration, version, binding, workflow


def validate_pin(pin, configuration, version, binding):
    if (
        pin["configuration_id"] != configuration.configuration_id
        or pin["configuration_revision"] != version.revision
        or pin["configuration_hash"] != version.hash
        or pin["continuum"] != version.settings.get("continuum")
        or pin["binding_id"] != binding.binding_id
        or pin["scope"] != binding.scope
        or pin["identity"] != identity(binding)
        or binding.generation not in {pin["binding_generation"], pin["next_generation"]}
    ):
        raise conflict("remediation_readiness_scope_changed")


async def retained(backend, product_id, project_id, pin, journal):
    intent = await backend.db.scalar(
        select(SetupIntent)
        .where(
            SetupIntent.tenant_id == backend.actor.org_id,
            SetupIntent.product_id == product_id,
            SetupIntent.project_id == project_id,
            SetupIntent.service_id == "security",
            SetupIntent.actor_id == backend.actor.user_id,
            SetupIntent.idempotency_key == pin["idempotency_key"],
        )
        .execution_options(populate_existing=True)
    )
    workflow = await journal.read()
    saved = workflow.get("readiness_operation")
    if intent is None:
        if saved is not None:
            raise conflict("remediation_readiness_operation_changed")
        return None
    delegation = workflow.get("readiness_delegation") or {}
    if (
        intent.request != pin["request"]
        or intent.configuration_id != pin["configuration_id"]
        or intent.scope != pin["scope"]
        or intent.binding_generation != pin["next_generation"]
        or intent.intent_hash != _intent_hash(intent)
        or intent.authorization.get("delegation_id") != delegation.get("delegation_id")
        or saved is not None
        and saved.get("operation_id") != intent.operation_id
    ):
        raise conflict("remediation_readiness_operation_changed")
    operation = await backend.get_binding_operation(product_id, project_id, "security", intent.operation_id)
    if (
        operation.tenant_id != backend.actor.org_id
        or operation.operation_id != intent.operation_id
        or operation.action != "check"
        or operation.binding_id != pin["binding_id"]
    ):
        raise conflict("remediation_readiness_operation_changed")
    await journal.once(
        "readiness_operation",
        {
            "operation_id": operation.operation_id,
            "binding_id": pin["binding_id"],
            "binding_generation": pin["next_generation"],
        },
    )
    return operation


async def outcome(backend, product_id, project_id, plan, journal, pin, operation):
    configuration, version, binding, _ = await selected(backend, product_id, project_id, plan, journal)
    validate_pin(pin, configuration, version, binding)
    if binding.generation != pin["next_generation"]:
        raise conflict("remediation_readiness_scope_changed")
    if operation.state == "succeeded":
        if current_registration(binding) is None or current_continuum(binding, version.settings) is None:
            raise conflict("remediation_readiness_unverified")
        return True
    if operation.state not in {"accepted", "running"}:
        raise conflict("remediation_readiness_check_failed")
    return {
        "state": "rescan_preparing",
        "rescan_readiness": {
            "operation_id": operation.operation_id,
            "state": operation.state,
            "binding_id": binding.binding_id,
            "binding_generation": binding.generation,
        },
    }


async def ensure_ready(backend, product_id, project_id, plan, journal):
    from src.auth.l5_owner_delegation import GrantRequest, authorize, delegation_scope

    configuration, version, binding, workflow = await selected(backend, product_id, project_id, plan, journal)
    pin = workflow.get("readiness_input")
    renewal = workflow.get("authorization_epoch")
    if renewal and workflow.get("renewal_retirement") is None:
        raise conflict("remediation_authorization_retirement_pending")
    if pin is not None:
        validate_pin(pin, configuration, version, binding)
        operation = await retained(backend, product_id, project_id, pin, journal)
        if operation is not None:
            return await outcome(backend, product_id, project_id, plan, journal, pin, operation)
        if binding.generation != pin["binding_generation"]:
            raise conflict("remediation_readiness_operation_changed")
    elif not renewal and current_registration(binding) is not None and current_continuum(binding, version.settings) is not None:
        return True
    if binding.state != "ready":
        raise conflict("remediation_readiness_binding_busy")
    if workflow.get("delegation") is not None:
        # Never replace an ordinary work grant just because its provider check
        # expired while a previous admission was being reviewed or retried.
        raise conflict("remediation_readiness_authority_conflict")
    if pin is None:
        if renewal:
            approved = renewal["request"]["scope"]["readiness_check"]
            if approved != {
                "request": check_request(binding, version),
                "binding_revision": binding.revision,
                "binding_generation": binding.generation,
                "next_generation": binding.generation + 1,
                "identity": identity(binding),
                "scope": binding.scope,
            }:
                raise conflict("remediation_authorization_scope_changed")
        pin = await journal.once(
            "readiness_input",
            {
                "configuration_id": configuration.configuration_id,
                "configuration_revision": version.revision,
                "configuration_hash": version.hash,
                "continuum": deepcopy(version.settings.get("continuum")),
                "scope": deepcopy(binding.scope),
                "binding_id": binding.binding_id,
                "binding_generation": binding.generation,
                "next_generation": binding.generation + 1,
                "identity": deepcopy(identity(binding)),
                "if_match": f'"{binding.revision}"',
                "idempotency_key": control_key(plan, "readiness-check", workflow),
                "request": check_request(binding, version),
            },
        )
        validate_pin(pin, configuration, version, binding)
    workflow = await journal.read()
    if "readiness_delegation" not in workflow:
        request = workflow.get("readiness_delegation_input")
        if request is None:
            from src.auth import l5_continuum_scope as continuum

            verification = ((workflow.get("initial") or {}).get(continuum.CONSENT) or {}).get("selector")
            preview = await delegation_scope(
                backend,
                product_id,
                project_id,
                "security",
                binding_id=plan["binding_id"],
                for_control=True,
                **({continuum.CONSENT: verification} if verification is not None else {}),
            )
            scope = preview["scope"]
            if renewal and preview != renewal["request"]["scope"]["replacement_grant"]:
                raise conflict("remediation_authorization_scope_changed")
            if (
                scope["binding_generation"] != pin["next_generation"]
                or scope["configuration_hash"] != pin["configuration_hash"]
                or {"account_id": scope["provider_account_id"], "role_arn": scope["provider_role_arn"], "region": scope["region"]}
                != pin["identity"]["provider_identity"]
            ):
                raise conflict("remediation_readiness_scope_changed")
            lifetime = min(86400, max(3600, version.settings["limits"]["deadline_seconds"] + 300))
            from src.l5_continuation_context import deadline

            expires = datetime.now(UTC) + timedelta(seconds=lifetime)
            if deadline() is not None:
                expires = min(expires, deadline())
            if renewal:
                expires = datetime.fromisoformat(renewal["request"]["expires_at"])
            request = await journal.once(
                "readiness_delegation_input",
                {
                    "scope_digest": preview["scope_digest"],
                    "binding_id": plan["binding_id"],
                    "for_control": True,
                    "expires_at": expires.isoformat(),
                    "if_match": f'"{scope["configuration_hash"]}"',
                    **({continuum.CONSENT: verification} if verification is not None else {}),
                },
            )
        try:
            require_consent_window(request, version.settings["limits"]["deadline_seconds"])
            from src.l5_continuation_context import fence

            await fence(backend.db)
            consent = await authorize(
                backend,
                product_id,
                project_id,
                "security",
                GrantRequest.model_validate({name: value for name, value in request.items() if name != "if_match"}),
                control_key(plan, "readiness-delegation", workflow),
                request["if_match"],
            )
        except HTTPException as error:
            # A concurrent caller may have advanced the binding with this exact
            # already-journaled grant. Recover only that retained operation.
            if error.status_code != 412:
                raise
            operation = await retained(backend, product_id, project_id, pin, journal)
            if operation is None:
                raise
            return await outcome(backend, product_id, project_id, plan, journal, pin, operation)
        await journal.once(
            "readiness_delegation",
            {
                "delegation_id": consent["delegation_id"],
                "expires_at": consent["expires_at"],
                "binding_generation": pin["next_generation"],
            },
        )
    # Repeat the read after grant issuance: another caller can already have
    # queued the exact check. Never submit a second generation to recover it.
    operation = await retained(backend, product_id, project_id, pin, journal)
    if operation is None:
        from src.l5_continuation_context import fence

        await fence(backend.db)
        await backend.start_binding(product_id, project_id, "security", pin["request"], pin["idempotency_key"], pin["if_match"])
        operation = await retained(backend, product_id, project_id, pin, journal)
        if operation is None:
            raise conflict("remediation_readiness_operation_unavailable")
    return await outcome(backend, product_id, project_id, plan, journal, pin, operation)
