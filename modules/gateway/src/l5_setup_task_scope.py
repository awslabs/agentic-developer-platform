"""Read authority for the exact owner-prepared setup Task, never a human login."""

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import SimpleNamespace

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.setup_draft import SetupDraft
from l5_services.setup_autofill import SECURITY_CAPABILITIES, SETUP_PERSONAS, digest, service_for
from sqlalchemy import select

from src.agentauth.task_setup_policy import SETUP_TOOLS
from src.l5_backend_devops import DevopsService
from src.l5_setup_autofill import Selection, choose, options, source_fence
from src.products.models import Product, ProductProjectBinding, Project
from src.shared.identity.product_scope import owner_scope, product_member
from src.tasks.human_authority import require_current_owner

__all__ = ["SETUP_TOOLS", "SetupReadOwner", "SetupDevopsReader", "prepared_scope"]


@dataclass(frozen=True)
class SetupReadOwner:
    """Owner of a verified prepared Task; unusable at JWT-only mutation routes."""

    org_id: str
    user_id: str
    team_id: str | None = None
    cognito_username: str | None = None
    account_type: str = "human"
    auth_source: str = "prepared_setup_task"
    token_use: str = "task_read"
    is_admin: bool = False

    def model_copy(self, *, update=None, deep=False):
        """Match the shared actor copy contract without granting JWT authority."""
        return replace(deepcopy(self) if deep else self, **(update or {}))


def refuse(code="setup_task_scope_changed"):
    return HTTPException(409, detail={"code": code})


def appended_source_digest(context, draft, resolved, profile):
    """Prove the entire original fence unchanged after unselected additions.

    This is only used by owner continuation. Ordinary prepared Tasks still reject
    every source change. The historical digest must match exactly; a missing,
    edited, revoked or newly selected source cannot qualify as an addition.
    """
    if context.get("discovery", {}).get("version") != 2:
        raise refuse("setup_sources_changed")
    try:
        prepared = datetime.fromisoformat(draft.task["prepared_at"].replace("Z", "+00:00"))
        if prepared.tzinfo is None:
            raise ValueError()
        original = {}
        for key, pair in resolved.items():
            created = pair[0].created_at
            if created is None:
                raise ValueError()
            if created.replace(tzinfo=created.tzinfo or UTC) <= prepared:
                original[key] = pair
        selected = {v for k, v in context["selection"].items() if k in {"repository_binding_id", "environment_binding_id"} and v}
        if not selected.issubset(original) or len(original) == len(resolved):
            raise ValueError()
        if digest(jsonable_encoder(source_fence(original, profile)[1])) != context["discovery"]["source_digest"]:
            raise ValueError()
    except (KeyError, TypeError, ValueError, AttributeError):
        raise refuse("setup_sources_changed") from None
    return digest(jsonable_encoder(source_fence(resolved, profile)[1]))


async def prepared_scope(db, *, tenant, principal, submit, idempotency_key=None, allow_source_additions=False):
    """Recheck the durable request, current owner, Product and source revisions."""
    kind, user_id = await require_current_owner(db, tenant=tenant, principal=principal)
    context = submit.get("inputs", {}).get("l5_setup", {})
    if not isinstance(context, dict) or not isinstance(context.get("discovery"), dict):
        raise refuse()
    security = context.get("service_id") == "security" and context.get("capability") in SECURITY_CAPABILITIES
    discovery_version = context["discovery"].get("version")
    valid_discovery = (
        security and discovery_version == 3 and not context.get("execution") and submit.get("persona") == "agent-task-gpt-l5-service-setup"
    ) or (
        not security
        and context.get("service_id", "devops") == "devops"
        and context.get("capability") == "investigation"
        and discovery_version in {1, 2}
    )
    if (
        kind != "human"
        or submit.get("persona") not in SETUP_PERSONAS
        or not valid_discovery
        or context.get("product_id") != submit.get("product_id")
        or context.get("project_id") != submit.get("project_id")
    ):
        raise refuse()
    member = await product_member(db, user_id=user_id, org_id=tenant)
    row = (
        await db.execute(
            select(Product, Project, ProductProjectBinding)
            .join(ProductProjectBinding, (ProductProjectBinding.tenant_id == Product.tenant_id) & (ProductProjectBinding.product_id == Product.id))
            .join(Project, (Project.tenant_id == ProductProjectBinding.tenant_id) & (Project.id == ProductProjectBinding.project_id))
            .where(
                owner_scope(member, tenant) if member else False,
                Product.id == submit["product_id"],
                Project.id == submit["project_id"],
                Product.archived_at.is_(None),
                Project.archived_at.is_(None),
                ProductProjectBinding.valid_to.is_(None),
            )
        )
    ).first()
    if row is None:
        raise refuse()
    product, project, relationship = row
    draft = await db.scalar(
        select(SetupDraft)
        .where(
            SetupDraft.tenant_id == tenant,
            SetupDraft.product_id == product.id,
            SetupDraft.project_id == project.id,
            SetupDraft.owner_id == member.id,
            SetupDraft.service_id == service_for(context["capability"]),
            SetupDraft.capability == context["capability"],
        )
        .execution_options(populate_existing=True)
    )
    if (
        draft is None
        or not draft.task
        or draft.task["request"] != submit
        or draft.task["principal_id"] != principal
        or draft.selection != context["selection"]
        or idempotency_key is not None
        and draft.task["idempotency_key"] != idempotency_key
    ):
        raise refuse("setup_task_not_prepared")
    actor = SetupReadOwner(tenant, member.id, member.team_id)
    backend = SimpleNamespace(db=db, actor=actor, admission_key=context["context_id"])
    profile, available, resolved = await options(backend, product.id, project.id, product, project)
    choose(Selection.model_validate(context["selection"]), available, resolved, context["capability"])
    fence = source_fence(resolved, profile)
    if context["discovery"]["version"] in {2, 3}:
        fence = fence[1]
    current_source_digest = digest(jsonable_encoder(fence))
    if current_source_digest != context["discovery"]["source_digest"]:
        if not allow_source_additions:
            raise refuse("setup_sources_changed")
        current_source_digest = appended_source_digest(context, draft, resolved, profile)
    return SimpleNamespace(
        db=db,
        backend=backend,
        context=deepcopy(context),
        draft=draft,
        resolved=resolved,
        relationship_revision=str(relationship.relationship_revision),
        owner_id=member.id,
        current_source_digest=current_source_digest,
        profile_revision=profile["revision"],
    )


class SetupDevopsReader(DevopsService):
    """Reuse provider read adapters without granting the Task JWT mutation rights."""

    def __init__(self, scope):
        super().__init__(scope.backend)
        self.scope = scope

    async def current(self, product_id, project_id):
        ctx = self.scope.context
        if (product_id, project_id) != (ctx["product_id"], ctx["project_id"]):
            raise refuse()
        row = (
            await self.backend.db.execute(
                select(Configuration, ConfigurationVersion)
                .join(
                    ConfigurationVersion,
                    (ConfigurationVersion.tenant_id == Configuration.tenant_id)
                    & (ConfigurationVersion.configuration_id == Configuration.configuration_id)
                    & (ConfigurationVersion.revision == Configuration.current_revision),
                )
                .where(
                    Configuration.tenant_id == self.backend.actor.org_id,
                    Configuration.product_id == product_id,
                    Configuration.project_id == project_id,
                    Configuration.service_id == "devops",
                    Configuration.owner_id == self.scope.owner_id,
                    Configuration.handoff_state == "linked",
                    Configuration.relationship_revision == self.scope.relationship_revision,
                )
                .execution_options(populate_existing=True)
            )
        ).first()
        saved = next(e["value"] for e in ctx["evidence"] if e["id"] == "incident_setup")
        expected_hash = (self.scope.draft.task.get("execution") or {}).get("configuration_hash", saved["configuration_hash"])
        if row is None or row[1].hash != expected_hash:
            raise refuse("setup_configuration_changed")
        return row

    async def selected_binding(self):
        ctx = self.scope.context
        config, version = await self.current(ctx["product_id"], ctx["project_id"])
        saved = next(e["value"] for e in ctx["evidence"] if e["id"] == "incident_setup")
        binding = await self.binding(config, version, saved["binding_id"], allow_blocked=True)
        if binding.generation != saved["binding_generation"] and not await self._completed_access_generation(binding, saved):
            raise refuse("setup_configuration_changed")
        return binding

    async def _completed_access_generation(self, binding, saved):
        """Recognize only this Task's completed, exact reader installation.

        Resource verification advances the binding generation. A later reader
        inspection must follow that retained effect, while an unrelated check,
        suspended binding or changed selection still invalidates the Task.
        This grants no setup authority and never repeats provider operations.
        """
        from l5_services.api.bindings import _intent_hash
        from l5_services.devops.resource_scope import ResourceSelection
        from l5_services.models.setup import BindingOperation, SetupIntent

        ctx = self.scope.context
        selected = ctx.get("execution") or {}
        journal = self.scope.draft.task.get("execution") or {}
        effects = journal.get("effects") or {}
        if (
            selected.get("mode") != "configure_access"
            or journal.get("phase") != "ready"
            or any(journal.get(key) for key in ("error", "verification_failure", "stopped", "pending", "lease"))
            or effects.get("consent_closed") is not True
            or selected.get("binding_id") != binding.binding_id
            or selected.get("configuration_id") != binding.configuration_id
            or selected.get("binding_generation") != saved["binding_generation"]
            or binding.generation != saved["binding_generation"] + 1
            or binding.state != "ready"
        ):
            return False
        operation_id = effects.get("resource_verification", {}).get("operation_id")
        if not operation_id:
            return False
        db = self.backend.db
        key = (binding.tenant_id, operation_id)
        intent = await db.get(SetupIntent, key, populate_existing=True)
        operation = await db.get(BindingOperation, key, populate_existing=True)
        expected_request = {
            "action": "check",
            "configuration_revision": selected["configuration_revision"],
            "binding_id": binding.binding_id,
            "resource_selection": selected["resource_selection"],
        }
        if (
            intent is None
            or operation is None
            or intent.product_id != ctx["product_id"]
            or intent.project_id != ctx["project_id"]
            or intent.service_id != "devops"
            or intent.actor_id != self.scope.owner_id
            or intent.idempotency_key != "setup-access-" + ctx["context_id"]
            or intent.configuration_id != binding.configuration_id
            or intent.scope != binding.scope
            or intent.binding_generation != binding.generation
            or intent.request != expected_request
            or intent.intent_hash != _intent_hash(intent)
            or operation.action != "check"
            or operation.state != "succeeded"
            or operation.gaps
            or operation.binding_id != binding.binding_id
        ):
            return False
        receipt = operation.readback_ref or {}
        association = receipt.get("association_journal") or {}
        return (
            receipt.get("kind") == "devops_resource_verification"
            and association.get("state") == "observed"
            and association.get("attempt_id") == operation_id
            and association.get("native_space_id") == saved["native_space_id"]
            and association.get("native_space_id") == (binding.native_resource_ref or {}).get("record_id")
            and association.get("scope_fingerprint") == ResourceSelection(**selected["resource_selection"]).fingerprint()
        )
