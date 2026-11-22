"""Read authority for the exact owner-prepared setup Task, never a human login."""

from copy import deepcopy
from dataclasses import dataclass, replace
from types import SimpleNamespace

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.setup_draft import SetupDraft
from l5_services.setup_autofill import PERSONA, digest
from sqlalchemy import select

from src.l5_backend_devops import DevopsService
from src.l5_setup_autofill import Selection, choose, options, source_fence
from src.products.models import Product, ProductProjectBinding, Project
from src.shared.identity.product_scope import owner_scope, product_member
from src.tasks.human_authority import require_current_owner

SETUP_TOOLS = frozenset({"l5_setup.inspect"})


def admitted_setup_tools(task):
    context = task.get("input_payload", {}).get("inputs", {}).get("l5_setup", {})
    discovery = context.get("discovery") if isinstance(context, dict) else None
    return SETUP_TOOLS if task.get("persona") == PERSONA and isinstance(discovery, dict) and discovery.get("version") == 1 else frozenset()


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

    def model_copy(self, *, update):
        return replace(self, **update)


def refuse(code="setup_task_scope_changed"):
    return HTTPException(409, detail={"code": code})


async def prepared_scope(db, *, tenant, principal, submit, idempotency_key=None):
    """Recheck the durable request, current owner, Product and source revisions."""
    kind, user_id = await require_current_owner(db, tenant=tenant, principal=principal)
    context = submit.get("inputs", {}).get("l5_setup", {})
    if not isinstance(context, dict) or not isinstance(context.get("discovery"), dict):
        raise refuse()
    if (
        kind != "human"
        or submit.get("persona") != PERSONA
        or context.get("capability") != "investigation"
        or context.get("discovery", {}).get("version") != 1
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
            SetupDraft.service_id == "devops",
            SetupDraft.capability == "investigation",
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
    choose(Selection.model_validate(context["selection"]), available, resolved, "investigation")
    if digest(jsonable_encoder(source_fence(resolved, profile))) != context["discovery"]["source_digest"]:
        raise refuse("setup_sources_changed")
    return SimpleNamespace(
        db=db,
        backend=backend,
        context=deepcopy(context),
        draft=draft,
        resolved=resolved,
        relationship_revision=str(relationship.relationship_revision),
        owner_id=member.id,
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
        if row is None or row[1].hash != saved["configuration_hash"]:
            raise refuse("setup_configuration_changed")
        return row

    async def selected_binding(self):
        ctx = self.scope.context
        config, version = await self.current(ctx["product_id"], ctx["project_id"])
        saved = next(e["value"] for e in ctx["evidence"] if e["id"] == "incident_setup")
        binding = await self.binding(config, version, saved["binding_id"], allow_blocked=True)
        if binding.generation != saved["binding_generation"]:
            raise refuse("setup_configuration_changed")
        return binding
