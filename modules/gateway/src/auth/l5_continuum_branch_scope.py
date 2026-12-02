"""One durable, owner-consented initial scan may resolve a named GitHub branch.

The standing Product pin is unchanged. Every source boundary verifies the
server-owned target; a caller-supplied repository, branch or SHA is not authority.
"""

import json
import re
from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

from fastapi import HTTPException
from l5_services.continuum_target import BRANCH_SELECTORS, ContinuumTarget, branch_selection, target_capability
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.run_input import RecordRef
from l5_services.well_architected_sources import canonical_source

from src.l5_service_identity import worker_id
from src.products.models import ProductOperation, Project

CONSENT = "continuum_branch_source"
CODE_CONSENT = "security_code_branch_source"
OCCURRENCE = "continuum_branch_occurrence"
TARGET = "continuum_target"
OPERATION = "security_continuum_target"


def consent_key(capability):
    if capability not in BRANCH_SELECTORS:
        raise ValueError("unsupported Security branch capability")
    return CONSENT if capability == "vulnerability_remediation" else CODE_CONSENT


def target_digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def target_ref(target):
    return {"target_id": target["target_id"], "target_sha256": target_digest(target)}


def denied():
    return HTTPException(409, detail={"code": "continuum_branch_target_changed"})


def parent_scope(scope):
    return {k: v for k, v in scope.items() if k != OCCURRENCE} if isinstance(scope, dict) else scope


def occurrence_source(grant):
    scope = grant.execution_scope or {}
    target = scope.get(OCCURRENCE)
    if not isinstance(target, dict):
        return None
    try:
        capability = target_capability(target)
    except ValueError:
        return None
    consent = scope.get(consent_key(capability))
    if (
        grant.service_id != worker_id("security")
        or not grant.parent_delegation_id
        or grant.capabilities != [capability]
        or not isinstance(consent, dict)
        or target.get("parent_delegation_id") != grant.parent_delegation_id
        or consent != {k: target.get(k) for k in ("selector", "original_source_ref")}
        or target.get("owner_id") != grant.created_by
    ):
        return None
    try:
        source = RecordRef.model_validate(target["source_ref"]).model_dump()
        selector = RecordRef.model_validate(target["selector"]).model_dump()
    except (ValueError, TypeError, KeyError):
        return None
    if (
        source["record_type"] != "repository_commit"
        or selector["record_type"] != "repository_branch"
        or any(source[k] != selector[k] for k in ("tenant_id", "project_id", "source_connection_id", "record_id"))
        or (source["tenant_id"], source["project_id"]) != (grant.tenant_id, grant.project_id)
        or not re.fullmatch(r"[a-f0-9]{40}", source["record_revision"])
        or len(grant.sources or []) != 2
        or source not in grant.sources
    ):
        return None
    return source


def occurrence_binding(grant, binding):
    source = occurrence_source(grant)
    target = (grant.execution_scope or {}).get(OCCURRENCE, {})
    return bool(
        source
        and binding.kind == "repository"
        and binding.provider == "github"
        and binding.id == target.get("source_binding_id")
        and binding.generation == target.get("source_binding_generation")
        and binding.tenant_id == grant.tenant_id
        and binding.project_id == grant.project_id
        and binding.installation_id == source["source_connection_id"]
        and binding.native_id == source["record_id"]
        and ((binding.observed or {}).get("source_revision") or (binding.desired or {}).get("source_revision"))
        == target.get("original_source_ref", {}).get("record_revision")
        and binding.unlinked_at is None
        and binding.status in {"healthy", "degraded"}
    )


async def resolve(db, *, tenant_id, product_id, project_id, owner_id, ref, lock=False):
    """Resolve immutable history under current ownership, independent of a new selection."""
    from src.products.l5_branch_sources import owned_repository_binding

    try:
        parsed = ContinuumTarget.model_validate(ref).model_dump()
        job = await db.get(ProductOperation, (tenant_id, parsed["target_id"]), with_for_update=lock, populate_existing=True)
        if (
            job is None
            or job.operation != OPERATION
            or job.state != "succeeded"
            or (job.actor_id, job.product_id, job.project_id) != (owner_id, product_id, project_id)
            or job.request_hash != target_digest(job.request)
            or not isinstance(job.receipt, dict)
        ):
            raise denied()
        target = job.receipt
        capability = target_capability(target)
        expected_fields = {
            "target_id",
            "selector",
            "source_ref",
            "original_source_ref",
            "source_binding_id",
            "source_binding_generation",
            "configuration_id",
            "configuration_revision",
            "configuration_hash",
            "binding_id",
            "parent_delegation_id",
            "idempotency_key",
            "owner_id",
            "repair_enrollment",
        }
        if "capability" in target:
            expected_fields.add("capability")
        request_fields = ("configuration_revision", "binding_id", "idempotency_key")
        if "capability" in target:
            request_fields = (*request_fields, "capability")
        if (
            set(target) != expected_fields
            or capability == "code_review"
            and target["repair_enrollment"] is not None
            or target_ref(target) != parsed
            or target["target_id"] != job.id
            or target["owner_id"] != owner_id
            or job.binding_id != target["source_binding_id"]
            or job.binding_generation != target["source_binding_generation"]
            or job.request != {k: target[k] for k in request_fields}
            or job.key_hash != target_digest([tenant_id, product_id, project_id, owner_id, target["idempotency_key"]])
        ):
            raise denied()
        config = await db.get(Configuration, (tenant_id, target["configuration_id"]), populate_existing=True)
        version = await db.get(
            ConfigurationVersion,
            (tenant_id, target["configuration_id"], target["configuration_revision"]),
            populate_existing=True,
        )
        if (
            config is None
            or version is None
            or version.hash != target["configuration_hash"]
            or (config.product_id, config.project_id, config.service_id, config.owner_id, config.handoff_state)
            != (product_id, project_id, "security", owner_id, "linked")
            or branch_selection(version.settings, tenant_id, project_id, capability) != {k: target[k] for k in ("selector", "original_source_ref")}
        ):
            raise denied()
        source = RecordRef.model_validate(target["source_ref"]).model_dump()
        if (
            source["record_type"] != "repository_commit"
            or not re.fullmatch(r"[a-f0-9]{40}", source["record_revision"])
            or any(source[k] != target["selector"][k] for k in ("tenant_id", "project_id", "source_connection_id", "record_id"))
        ):
            raise denied()
        subject = SimpleNamespace(tenant_id=tenant_id, project_id=project_id, created_by=owner_id)
        binding, _ = await owned_repository_binding(db, subject, target["selector"])
        project = await db.get(Project, (tenant_id, project_id), populate_existing=True)
        if (
            binding.id != target["source_binding_id"]
            or binding.generation != target["source_binding_generation"]
            or binding.status not in {"healthy", "degraded"}
            or ((binding.observed or {}).get("source_revision") or (binding.desired or {}).get("source_revision"))
            != target["original_source_ref"]["record_revision"]
            or project is None
            or project.archived_at is not None
            or sum(
                canonical_source(item) == target["original_source_ref"]
                for item in ((project.configuration or {}).get("basic", {}).get("repositories") or [])
            )
            != 1
        ):
            raise denied()
        return deepcopy(target)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise denied() from None


async def current(db, grant):
    target = (grant.execution_scope or {}).get(OCCURRENCE)
    if occurrence_source(grant) is None:
        return False
    try:
        if any(
            target.get(k) != grant.execution_scope.get(k) for k in ("configuration_id", "configuration_revision", "configuration_hash")
        ) or grant.execution_scope.get("binding_id") not in {None, target.get("binding_id")}:
            return False
        return target == await resolve(
            db, tenant_id=grant.tenant_id, product_id=grant.product_id, project_id=grant.project_id, owner_id=grant.created_by, ref=target_ref(target)
        )
    except (HTTPException, ValueError, TypeError, KeyError):
        return False


def matches_run(grant, run):
    target = (grant.execution_scope or {}).get(OCCURRENCE)
    if target is None and run.input.get(TARGET) is None and (run.admission or {}).get(TARGET) is None:
        return True
    return bool(
        target
        and occurrence_source(grant) is not None
        and run.input.get(TARGET) == target_ref(target)
        and run.input.get("capability") == target_capability(target)
        and (run.admission or {}).get(TARGET) == target
        and run.input.get("sources") == [target["source_ref"]]
        and run.input.get("configuration_revision") == target["configuration_revision"]
        and run.input.get("binding_id") == target["binding_id"]
    )
