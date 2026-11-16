"""Public OIDC endpoints; neither human sessions nor runner IAM grants CI access."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict

from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.chat_authority import tenant_member_principal
from src.agentauth.gitlab_execution import resolve_product, resolve_project
from src.agentauth.root_bindings import root_bindings
from src.gitlab.ci_config import authority_snapshot, can_delegate, candidates
from src.gitlab.ci_identity import job_identity, refused
from src.gitlab.ci_native import require, verify_job
from src.gitlab.config import discover_url
from src.gitlab.homes import desired_members, enabled
from src.internal.assume_role_routes import AssumeRoleRequestBody, assume_bound_role, get_secrets_manager
from src.internal.credential_binding import BindingResult
from src.knowledge.product_access import require_product_access
from src.products.models import Product, ProjectRun
from src.products.shared_profile import catalogue
from src.shared.database import get_db
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/gitlab/ci", tags=["gitlab-ci"])


class EmptyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ContextRequest(EmptyRequest):
    aws: bool = False


async def identity(request: Request):
    if not enabled():
        raise HTTPException(503, detail={"code": "gitlab_unavailable"})
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    require(scheme.lower() == "bearer" and bool(token))
    instance = await asyncio.to_thread(discover_url)
    require(instance is not None)
    return await job_identity(token, instance=instance)


async def registered(identity):
    # Refresh dynamic registrations before each exchange, including renewals.
    from src.gitlab.automation_registry import read_rows

    await asyncio.to_thread(read_rows, refresh=True)
    matches = [
        binding
        for binding in await asyncio.to_thread(root_bindings)
        if binding.source == "gitlab" and (binding.instance, binding.project_id) == (identity.instance, identity.project_id)
    ]
    require(len(matches) == 1 and matches[0].repo == identity.repository)
    return matches[0]


async def context(db, claims, *, aws=False):
    require(claims.expires_at > datetime.now(UTC))
    binding = await registered(claims)
    product, relation, _ = await resolve_project(db, binding, lock=False)
    require(product.archived_at is None and product.lifecycle_status != "retired")
    if claims.user_id != binding.agent_user_id:
        await resolve_product(db, binding, str(claims.user_id))
    await verify_job(binding, claims, protected=aws)
    return binding, product, relation


async def authorize(db, claims):
    binding, product, relation = await context(db, claims, aws=True)
    require(claims.environment is not None and claims.environment_action in {"start", "prepare", "verify", "access", "stop"})
    # A refresh must observe Product changes even when SQLAlchemy already loaded it.
    product = await db.get(Product, (product.tenant_id, product.id), populate_existing=True)
    grants = (product.profile_configuration or {}).get("gitlab_ci", {}).get("grants", {})
    matches = []
    for eid, grant in grants.items():
        principal = await tenant_member_principal(db, product.tenant_id, grant["subject"])
        if principal.id != grant["authorized_by"]:
            continue
        actor = TokenContext(
            user_id=principal.id,
            org_id=product.tenant_id,
            team_id=principal.team_id or "",
            department_id="",
            account_type="human",
            expires_at=claims.expires_at,
        )
        # The grant owner must still belong to this Product, not just the tenant.
        await require_product_access(db, actor, product.id)
        members = await desired_members(db, product)
        if not any(member["subject"] == grant["subject"] and member["access_level"] >= 30 for member in members.values()):
            continue
        resources = await catalogue(db, actor, product)
        available = await candidates(db, actor, product, resources, product.profile_configuration or {})
        if eid not in available:
            continue
        environment, choices = available[eid]
        if environment["name"] != claims.environment:
            continue
        for target, relationship, credential in choices:
            if (target.id, credential.id) != (grant["binding_id"], grant["credential_id"]) or not can_delegate(credential, principal.id, product):
                continue
            if authority_snapshot(target, relationship, credential, environment) == grant["authority"]:
                matches.append((credential, principal, target))
    require(len(matches) == 1)
    credential, principal, target = matches[0]
    return binding, product, relation, credential, principal, target


@router.post("/context")
async def job_context(body: ContextRequest, request: Request, response: Response, db=Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    try:
        claims = await identity(request)
        region = None
        if body.aws:
            binding, product, _, _, _, target = await authorize(db, claims)
            region = target.native_id
        else:
            binding, product, _ = await context(db, claims)
        return {
            "product_id": product.id,
            "project_id": binding.adp_project_id,
            "repository": binding.repo,
            "gitlab_project_id": claims.project_id,
            "pipeline_id": claims.pipeline_id,
            "job_id": claims.job_id,
            "revision": claims.sha,
            "run_id": claims.run_id,
            **({"aws_region": region} if region else {}),
        }
    except BootstrapRefusedError:
        raise refused() from None


@router.post("/aws")
async def job_aws(body: EmptyRequest, request: Request, response: Response, db=Depends(get_db), sm=Depends(get_secrets_manager)):
    response.headers["Cache-Control"] = "no-store"
    try:
        claims = await identity(request)
        binding, product, relation, credential, principal, target = await authorize(db, claims)
        expected = (binding, credential.id, principal.id, target.id)

        async def validate(selected, **_):
            current, _, _, selected_now, owner_now, target_now = await authorize(db, claims)
            require((current, selected_now.id, owner_now.id, target_now.id) == expected)
            require(selected.id == selected_now.id)

        attribution = dict(
            product_id=product.id, project_id=binding.adp_project_id, owner_user_id=principal.id, relationship_revision=relation.relationship_revision
        )
        run = await db.get(ProjectRun, (product.tenant_id, claims.run_id))
        if run is None:
            db.add(ProjectRun(tenant_id=product.tenant_id, run_id=claims.run_id, **attribution))
        else:
            require(all(getattr(run, key) == value for key, value in attribution.items()))
        result = await assume_bound_role(
            AssumeRoleRequestBody(
                user_id=principal.id, agent_id="gitlab-ci", task_id=claims.run_id, invocation_id=claims.run_id, purpose="Product-authorized GitLab CI"
            ),
            request,
            db,
            sm,
            binding=BindingResult(principal.id, True, False, principal.id, tenant_id=product.tenant_id),
            validate=validate,
            selected_credential=credential,
            product_context=(
                {"product_id": product.id, "tenant_id": product.tenant_id, "project_id": binding.adp_project_id, "run_id": claims.run_id}
                if credential.product_id
                else None
            ),
            audit_fields={
                "product_id": product.id,
                "project_id": binding.adp_project_id,
                "gitlab_project_id": claims.project_id,
                "gitlab_job_id": claims.job_id,
                "gitlab_pipeline_id": claims.pipeline_id,
                "gitlab_user_id": claims.user_id,
                "source_revision": claims.sha,
                "environment": claims.environment,
            },
        )
        return {
            "Version": 1,
            "AccessKeyId": result.access_key_id,
            "SecretAccessKey": result.secret_access_key,
            "SessionToken": result.session_token,
            "Expiration": result.expiration,
        }
    except BootstrapRefusedError:
        raise refused() from None
