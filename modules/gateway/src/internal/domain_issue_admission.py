"""Resolve a live issue worker to its original owner and Product, never a session."""

import json
from datetime import UTC, datetime

from fastapi import HTTPException, Request
from sqlalchemy import select

from src.budget.run_binding import RunBindingResolver
from src.internal.domain_operation_store import domain_connect
from src.shared.models.vault import UserCredential


async def compute_connection_metadata(db, descriptor, *, owner_id, tenant_id):
    """Check current owner consent without reading a secret or issuing a session.

    The trusted domain producer selects the installed project, then seals that
    descriptor in the approved deployment and rechecks it on execution. The vault
    records provider tenant ownership, not project authorization; this response
    must not be interpreted as independent provider project verification.
    """
    scopes = await db.scalar(
        select(UserCredential.scopes).where(
            UserCredential.id == descriptor.credential_id,
            UserCredential.org_id == tenant_id,
            UserCredential.user_id == owner_id,
            UserCredential.team_id.is_(None),
            UserCredential.product_id.is_(None),
            UserCredential.domain_app_id.is_(None),
            UserCredential.service == "nebius",
            UserCredential.credential_type == "config_file",
            UserCredential.agent_consent.is_(True),
            UserCredential.deletion_requested_at.is_(None),
            UserCredential.deletion_completed_at.is_(None),
            (UserCredential.expires_at.is_(None)) | (UserCredential.expires_at > datetime.now(UTC)),
        )
    )
    if not isinstance(scopes, dict) or scopes.get("nebius_tenant_id") != descriptor.tenant_id:
        raise HTTPException(403, "original issue compute credential consent unavailable")
    return {**descriptor.model_dump(), "owner_user_id": owner_id, "org_id": tenant_id}


async def admit(binding, body, request, db):
    from starlette.concurrency import run_in_threadpool

    from src.admin.installations.resolver import OwnerState, resolve_installation_owner
    from src.agentauth.adapter import CREDENTIAL_HEADER
    from src.agentauth.routes import get_agent_runtime
    from src.agentauth.workload import WORKLOAD_HEADER
    from src.auth.product_aws_authority import connection_for_product, current_project
    from src.budget.run_binding import resolve_run_binding
    from src.internal.domain_current_identity import current_human_identity
    from src.internal.domain_registered_target import registered_target
    from src.internal.domain_serving_results import source_target
    from src.internal.run_identity import verified_run_identity
    from src.products.work_scope import authorize_project_selection, bind_run, resolve_run_project
    from src.shared.config import get_settings
    from src.shared.identity.workspaces import login_subject_for_user
    from src.shared.models.onboarding import TenantMembership
    from src.shared.models.organization import User

    scope = {
        **request.scope,
        "headers": [
            (CREDENTIAL_HEADER.lower().encode(), body.run_credential.get_secret_value().encode()),
            (WORKLOAD_HEADER.lower().encode(), body.workload_token.get_secret_value().encode()),
        ],
    }
    source = Request(scope)
    identity = await verified_run_identity(source)
    if not identity.is_human_rooted or identity.tenant_id != binding.adp_org_id:
        raise HTTPException(403, "registered issue requires its original human authority")
    user = await db.get(User, identity.root_human_id, populate_existing=True)
    if user is None or user.org_id != identity.tenant_id or user.user_kind != "human" or user.is_shadow:
        raise HTTPException(403, "registered issue owner unavailable")
    try:
        subject = await login_subject_for_user(db, user)
    except ValueError:
        raise HTTPException(403, "registered issue owner login unavailable") from None
    if not subject:
        raise HTTPException(403, "registered issue owner login unavailable")
    current = await current_human_identity(db, subject=subject, adp_org_id=binding.adp_org_id)
    if not current.get("active") or not current.get("enabled") or not current.get("membership_id"):
        raise HTTPException(403, "registered issue owner inactive")
    membership = await db.get(TenantMembership, current["membership_id"], populate_existing=True)
    if (
        membership is None
        or membership.user_id != user.id
        or membership.tenant_id != identity.tenant_id
        or membership.revoked_at is not None
        or membership.is_active is not True
    ):
        raise HTTPException(403, "registered issue owner membership differs")
    settings = get_settings()
    run_binding = await resolve_run_binding(
        run_id=identity.invocation_id,
        caller_user_id=user.id,
        caller_org_id=identity.tenant_id,
        resolver=RunBindingResolver(table_name=settings.webhook_events_table, aws_region=settings.aws_region, redis_url=settings.redis_url),
    )
    if run_binding is None:
        raise HTTPException(503, "original Product run attribution unavailable")
    if (run_binding.run_id, run_binding.tenant_id, run_binding.root_human_id, run_binding.is_human_rooted) != (
        identity.invocation_id,
        identity.tenant_id,
        identity.root_human_id,
        True,
    ):
        raise HTTPException(403, "original issue attribution differs from authenticated authority")
    project = await resolve_run_project(db, binding=run_binding)
    async with domain_connect(binding) as connection:
        raw = await connection.fetchval(
            "SELECT operation_request_json FROM workspaces WHERE id::text=$1 AND org_id::text=$2",
            body.workspace_id,
            binding.org_id,
        )
        grants = await connection.fetch(
            "SELECT permissions,revoked_at FROM workspace_grants WHERE workspace_id::text=$1 "
            "AND org_id::text=$2 AND principal=$3 AND principal_type='human'",
            body.workspace_id,
            binding.org_id,
            subject,
        )
    explicit_workspace_access = (
        len(grants) == 1
        and grants[0]["revoked_at"] is None
        and bool({"workspace:provision", "workspace:administer"} & set(grants[0]["permissions"].split()))
    )
    try:
        selected = json.loads(raw)
        account, credential_id = selected["aws_account_id"], selected["credential_reference_id"]
    except (KeyError, TypeError, ValueError):
        raise HTTPException(403, "registered issue target unavailable") from None
    # Management namespaces inherit the live Product authority checked below.
    # Other registered clusters retain their existing workspace grant requirement.
    target = await registered_target(
        binding,
        {"workspace_id": body.workspace_id},
        account=account,
        credential_id=credential_id,
        region=None,
        require_management=not explicit_workspace_access,
    )
    if project is None:
        selected_project = await authorize_project_selection(
            db,
            user_id=user.id,
            tenant_id=identity.tenant_id,
            product_id=target["product_id"],
            project_id=target["project_id"],
        )
        parent_run_id = getattr(run_binding, "session_id", None) or run_binding.correlation_id
        project = await bind_run(
            db,
            scope=selected_project,
            run_id=identity.invocation_id,
            owner_user_id=user.id,
            flow_id=run_binding.flow_id,
            parent_run_id=parent_run_id if not run_binding.flow_id and parent_run_id != identity.invocation_id else None,
        )
    if (target["product_id"], target["project_id"]) != (project.product_id, project.project_id):
        raise HTTPException(403, "original issue Product differs from registered target")
    await current_project(db, org_id=binding.adp_org_id, product_id=project.product_id, project_id=project.project_id)
    credential = await connection_for_product(
        db, credential_id=credential_id, product_id=project.product_id, org_id=binding.adp_org_id, user_id=user.id
    )
    if credential.agent_consent is not True or credential.user_id is not None or credential.product_id != project.product_id:
        raise HTTPException(403, "registered issue Product consent unavailable")
    runtime = get_agent_runtime()
    context = await run_in_threadpool(runtime.authenticate, source.headers[CREDENTIAL_HEADER], source.headers[WORKLOAD_HEADER])
    await runtime.validate_flow(context[2], context[3])
    partition = "TENANT#" + identity.tenant_id
    execution = await run_in_threadpool(runtime.store._read, partition, "EXEC#" + identity.invocation_id)
    attempt = (execution or {}).get("current_attempt", {}).get("N", "")
    grant = await run_in_threadpool(runtime.store._read, partition, "GRANT#" + identity.invocation_id + "#" + attempt)
    destination = source_target(execution, grant, tenant=identity.tenant_id, run_id=identity.invocation_id, owner_ids={user.id, subject})
    installation, state = await resolve_installation_owner(destination["installation_id"], db=db)
    if state is not OwnerState.RESOLVED or installation is None or installation.tenant_id != identity.tenant_id:
        raise HTTPException(403, "original issue installation authority unavailable")
    compute_connection = None
    if body.compute_connection is not None:
        compute_connection = await compute_connection_metadata(db, body.compute_connection, owner_id=user.id, tenant_id=identity.tenant_id)
    await db.commit()
    return {
        "version": 1,
        "subject": subject,
        "user_id": user.id,
        "adp_org_id": identity.tenant_id,
        "org_id": binding.org_id,
        "workspace_id": body.workspace_id,
        "product_run_id": identity.invocation_id,
        "source": destination,
        "request_sha256": body.request_sha256,
        **({"compute_connection": compute_connection} if compute_connection is not None else {}),
    }
