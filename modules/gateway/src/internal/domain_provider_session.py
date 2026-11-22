"""Short-lived provider sessions derived exclusively from a live paid operation."""

import asyncio
import hashlib
import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select

from src.auth.aws_connection_authority import connection_material, require_assumed_identity, verified_connection_evidence
from src.auth.vault_delivery import DELIVERY_PERMISSION, OperationBinding, deliver_credential
from src.internal.domain_operation_runtime import authenticated
from src.internal.domain_operation_store import harness, operation_connect, operation_session
from src.internal.sts_assume_service import assume_role
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import User

REFUSED = "paid provider session refused"


async def current_human_identity(db, *, subject, adp_org_id):
    # The shared identity owner supplies this maintained Cognito + membership reader.
    # There is no raw-subject or local-row fallback when it is unavailable.
    from src.internal.domain_current_identity import current_human_identity as read

    return await read(db, subject=subject, adp_org_id=adp_org_id)


def sealed_target(operation, region):
    """Request fields are comparisons, never authority to select another target."""
    identity = harness("identity")
    credential = identity.admitted_credential_reference(operation["request_payload"], operation["plan_digest"])
    provider, account = identity.admitted_credential_target(operation["request_payload"], operation["plan_digest"])
    request = identity.decode_payload(operation["request_payload"])
    parameters = request.parameters
    lifecycle = json.loads(parameters["lifecycle_request"])
    if (
        provider != "aws"
        or credential[1] != "aws"
        or not re.fullmatch(r"[0-9]{12}", account)
        or lifecycle.get("mode") not in {"existing-account-managed", "bring-existing-cluster"}
        or lifecycle.get("target_account_id") != account
        or lifecycle.get("region") != region
        or not re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-[0-9]", region)
        or parameters.get("shared_membership")
        or parameters.get("shared_membership_id")
    ):
        raise HTTPException(403, REFUSED)
    return credential, account


def session_deadline(grant, operation, lease, *, require_session=True):
    deadline = min(grant.expires_at, operation["approval_expires_at"], lease["runtime_deadline"])
    if datetime.now(UTC) + timedelta(seconds=900 if require_session else 0) >= deadline:
        raise HTTPException(403, REFUSED)
    return deadline


def verify_session(result, role_arn, deadline, *, issued_at):
    require_assumed_identity(result, role_arn)
    expiry = datetime.fromisoformat(result.expiration.replace("Z", "+00:00"))
    # STS may truncate fractional seconds; no fabricated extension is accepted.
    if expiry.tzinfo is None or not issued_at < expiry <= min(deadline, datetime.now(UTC) + timedelta(seconds=900)):
        raise HTTPException(403, REFUSED)
    role_id = getattr(result, "assumed_role_id", None)
    session_name = result.assumed_role_arn.rsplit("/", 1)[1]
    if not isinstance(role_id, str) or not re.fullmatch(r"AROA[A-Z0-9]{17}:" + re.escape(session_name), role_id):
        raise HTTPException(403, REFUSED)
    if any(not isinstance(value, str) or not value for value in (result.access_key_id, result.secret_access_key, result.session_token)):
        raise HTTPException(403, REFUSED)
    return expiry


async def current(request, operation_id):
    binding, _, caller, record, grant, original, operation = await authenticated(request, mode="execution")
    if original["operation_id"] != operation_id:
        raise HTTPException(403, REFUSED)
    async with operation_connect(binding) as connection:
        lease = await connection.fetchrow(
            "SELECT * FROM harness_operation_leases WHERE operation_id=$1 AND org_id=$2 AND workspace_id=$3 "
            "AND holder=$4 AND attempt_id=$4 AND closed_at IS NULL AND expires_at>clock_timestamp() "
            "AND runtime_deadline>clock_timestamp()",
            operation_id,
            binding.org_id,
            original["workspace_id"],
            caller.principal,
        )
    if lease is None:
        raise HTTPException(403, REFUSED)
    return binding, caller.principal, record, grant, operation, dict(lease)


def snapshot(state):
    binding, principal, record, grant, operation, lease = state
    # current() reauthenticates this request against the live credential epoch
    # and its bounded rotation overlap on every read. Rotation metadata is not
    # a change of execution authority; comparing it would kill a valid in-flight
    # check whenever the worker renews its credential. Preserve every other
    # execution field, including status, attempt, workload and lineage.
    execution = replace(record, current_credential_epoch=0, min_acceptable_credential_epoch=0, epoch_overlap_expires_at=None)
    return (
        binding,
        principal,
        execution,
        grant,
        operation["requester"],
        operation["plan_digest"],
        operation["approval_id"],
        tuple(lease[key] for key in ("operation_id", "org_id", "workspace_id", "holder", "attempt_id", "fence_token")),
    )


async def verify_cleanup_session(result, entry_identity, entry_arn, region):
    if entry_identity is not None:
        import boto3
        from botocore.config import Config

        session = boto3.Session(
            aws_access_key_id=result.access_key_id,
            aws_secret_access_key=result.secret_access_key,
            aws_session_token=result.session_token,
            region_name=region,
        )
        eks = session.client("eks", config=Config(connect_timeout=5, read_timeout=15, retries={"total_max_attempts": 1}))
        generation, cluster, principal_arn, owned = entry_identity
        actual = await asyncio.to_thread(eks.describe_access_entry, clusterName=cluster.rsplit("/", 1)[1], principalArn=principal_arn)
        entry = actual.get("accessEntry", {})
        if (
            entry.get("accessEntryArn") != entry_arn
            or entry.get("principalArn") != principal_arn
            or entry.get("clusterName") != cluster.rsplit("/", 1)[1]
            or entry.get("type") != "STANDARD"
            or entry.get("tags", {}).get("superplane-generation") != generation
            or sorted(entry.get("kubernetesGroups", [])) != owned.get("groups")
            or entry.get("username") != owned.get("username")
        ):
            raise HTTPException(403, REFUSED)


async def product_preflight(db, sm, binding, operation, credential_id, account):
    """Read the current Product run and connection, never the approver's vault."""
    from src.auth.product_aws_authority import connection_for_product, current_project
    from src.products.models import ProjectRun
    from src.products.work_scope import resolve_project

    parameters = harness("identity").decode_payload(operation["request_payload"]).parameters
    run_id = parameters.get("product_run_id")
    if not isinstance(run_id, str) or not 1 <= len(run_id) <= 255:
        raise HTTPException(403, REFUSED)
    identity = await current_human_identity(db, subject=operation["requester"], adp_org_id=binding.adp_org_id)
    if (
        identity.get("subject") != operation["requester"]
        or identity.get("adp_org_id") != binding.adp_org_id
        or identity.get("principal_type") != "human"
        or identity.get("active") is not True
        or identity.get("enabled") is not True
        or not identity.get("membership_id")
    ):
        raise HTTPException(403, REFUSED)
    user = await db.scalar(
        select(User)
        .join(TenantMembership, TenantMembership.user_id == User.id)
        .where(
            TenantMembership.id == identity["membership_id"],
            TenantMembership.tenant_id == binding.adp_org_id,
            TenantMembership.revoked_at.is_(None),
            User.org_id == binding.adp_org_id,
        )
        .execution_options(populate_existing=True)
    )
    if user is None or user.user_kind != "human" or user.is_shadow:
        raise HTTPException(403, REFUSED)
    run = await db.get(ProjectRun, (binding.adp_org_id, run_id), populate_existing=True)
    if run is None or run.owner_user_id != user.id or run.tenant_id != binding.adp_org_id:
        raise HTTPException(403, REFUSED)
    project = await resolve_project(db, tenant_id=binding.adp_org_id, product_id=run.product_id, project_id=run.project_id)
    if project.relationship_revision != run.relationship_revision:
        raise HTTPException(403, REFUSED)
    await current_project(db, org_id=binding.adp_org_id, product_id=run.product_id, project_id=run.project_id)
    credential = await connection_for_product(
        db,
        credential_id=credential_id,
        product_id=run.product_id,
        org_id=binding.adp_org_id,
        user_id=user.id,
    )
    scopes = credential.scopes or {}
    role = scopes.get("role_arn")
    if (
        credential.agent_consent is not True
        or credential.user_id is not None
        or credential.product_id != run.product_id
        or scopes.get("account_id") != account
        or not isinstance(role, str)
        or not re.fullmatch(r"arn:aws:iam::" + re.escape(account) + r":role/[A-Za-z0-9+=,.@_/-]+", role)
    ):
        raise HTTPException(403, REFUSED)
    evidence = verified_connection_evidence(credential)
    secret_version = evidence[1]
    if await asyncio.to_thread(sm.current_version_id, credential.secret_arn) != secret_version:
        raise HTTPException(403, REFUSED)
    try:
        raw, served_version = await asyncio.to_thread(sm.get_secret_at_version, credential.secret_arn, secret_version)
        if served_version != secret_version:
            raise HTTPException(403, REFUSED)
        selected_role, _, selected_account = connection_material(json.loads(raw), scopes, credential)
        if (selected_role, selected_account) != (role, account):
            raise HTTPException(403, REFUSED)
    except HTTPException as error:
        if error.status_code >= 500:
            raise
        raise HTTPException(403, REFUSED) from None
    except Exception:
        raise HTTPException(403, REFUSED) from None
    if (
        verified_connection_evidence(credential) != evidence
        or await asyncio.to_thread(sm.current_version_id, credential.secret_arn) != secret_version
    ):
        raise HTTPException(403, REFUSED)
    return {"product_id": run.product_id, "project_id": run.project_id, "product_run_id": run_id, "role_arn": role}


async def registered_product_session(request, body, db, sm, *, initial, target, product, credential_id, account, label, deadline):
    from src.products.models import ProjectRun
    from src.shared.models.vault import UserCredential

    binding, principal, _, _, operation, _ = initial
    authority = snapshot(initial)

    async def refresh(*, expiry=None):
        latest = await current(request, body.operation_id)
        if snapshot(latest) != authority or session_deadline(latest[3], latest[4], latest[5], require_session=expiry is None) < deadline:
            raise HTTPException(403, REFUSED)
        if expiry is not None and not datetime.now(UTC) < expiry <= deadline:
            raise HTTPException(403, REFUSED)
        if await product_preflight(db, sm, binding, operation, credential_id, account) != product:
            raise HTTPException(403, REFUSED)
        from src.internal.domain_registered_target import registered_target

        if await registered_target(binding, operation, account=account, credential_id=credential_id, region=body.region) != target:
            raise HTTPException(403, REFUSED)
        if snapshot(await current(request, body.operation_id)) != authority:
            raise HTTPException(403, REFUSED)

    await refresh()
    run = await db.get(ProjectRun, (binding.adp_org_id, product["product_run_id"]), populate_existing=True)
    credential = await db.get(UserCredential, credential_id, populate_existing=True)
    if (
        run is None
        or credential is None
        or run.owner_user_id is None
        or credential.user_id is not None
        or credential.agent_consent is not True
        or credential.product_id != product["product_id"]
        or credential.org_id != binding.adp_org_id
        or (credential.scopes or {}).get("role_arn") != target["role_arn"]
        or (credential.scopes or {}).get("account_id") != account
    ):
        raise HTTPException(403, REFUSED)
    evidence = verified_connection_evidence(credential)
    try:
        raw, version = await asyncio.to_thread(sm.get_secret_at_version, credential.secret_arn, evidence[1])
        if version != evidence[1]:
            raise HTTPException(403, REFUSED)
        role, external_id, selected_account = connection_material(json.loads(raw), credential.scopes or {}, credential)
        if (role, selected_account) != (target["role_arn"], account):
            raise HTTPException(403, REFUSED)
    except HTTPException as error:
        if error.status_code >= 500:
            raise
        raise HTTPException(403, REFUSED) from None
    except Exception:
        raise HTTPException(403, REFUSED) from None
    await refresh()
    if verified_connection_evidence(credential) != evidence:
        raise HTTPException(403, REFUSED)
    issued_at = datetime.now(UTC)
    result = await asyncio.to_thread(
        assume_role,
        role_arn=role,
        external_id=external_id,
        session_duration_seconds=900,
        default_region=body.region,
        user_id=run.owner_user_id,
        agent_id="superplane-operation",
        task_id=body.operation_id,
        label=label,
        aws_region=body.region,
        product_id=product["product_id"],
        project_id=product["project_id"],
        tenant_id=binding.adp_org_id,
        run_id=product["product_run_id"],
    )
    expiry = verify_session(result, role, deadline, issued_at=issued_at)
    await refresh(expiry=expiry)
    if verified_connection_evidence(credential) != evidence:
        raise HTTPException(403, REFUSED)
    from src.internal.credential_routes import _write_audit

    await _write_audit(
        db,
        event_type="paid_provider_session_issued",
        org_id=binding.adp_org_id,
        actor_id=principal,
        details={
            "operation_id": body.operation_id,
            "credential_id": credential_id,
            "product_run_id": product["product_run_id"],
            "expires_at": expiry.isoformat(),
        },
    )
    await db.commit()
    await refresh(expiry=expiry)
    return {
        "version": 1,
        "operation_id": body.operation_id,
        "credential_id": credential_id,
        "role_arn": role,
        "account_id": account,
        "region": body.region,
        "assumed_role_arn": result.assumed_role_arn,
        "assumed_role_id": result.assumed_role_id,
        "access_key_id": result.access_key_id,
        "secret_access_key": result.secret_access_key,
        "session_token": result.session_token,
        "expiration": expiry.isoformat(),
        "authority_expires_at": deadline.isoformat(),
        "access_entry_arn": None,
    }


async def provider_session(request, body, db, sm, *, preflight_only=False):
    initial = await current(request, body.operation_id)
    binding, principal, _, grant, operation, lease = initial
    from src.internal.domain_partial_apply import verify_preparation, verify_repair_delivery

    await verify_preparation(binding, operation, db)
    await verify_repair_delivery(binding, operation)
    identity = harness("identity")
    registered = identity.decode_payload(operation["request_payload"]).parameters.get("product_run_id") is not None
    if registered:
        (credential_id, service, label) = identity.admitted_credential_reference(operation["request_payload"], operation["plan_digest"])
        provider, account = identity.admitted_credential_target(operation["request_payload"], operation["plan_digest"])
        if (
            service != "aws"
            or provider != "aws"
            or (not preflight_only and (body.region is None or getattr(body, "access_entry_arn", None) is not None))
        ):
            raise HTTPException(403, REFUSED)
        from src.internal.domain_registered_target import FIELDS, registered_target

        target = await registered_target(binding, operation, account=account, credential_id=credential_id, region=body.region)
        target_binding = {field: target[field] for field in FIELDS}
    else:
        if body.region is None:
            raise HTTPException(403, REFUSED)
        (credential_id, service, label), account = sealed_target(operation, body.region)
    deadline = session_deadline(grant, operation, lease, require_session=not preflight_only)
    authority = snapshot(initial)
    if registered:
        product = await product_preflight(db, sm, binding, operation, credential_id, account)
        if (product["product_id"], product["project_id"], product["role_arn"]) != (target["product_id"], target["project_id"], target["role_arn"]):
            raise HTTPException(403, REFUSED)
        if not preflight_only:
            return await registered_product_session(
                request,
                body,
                db,
                sm,
                initial=initial,
                target=target,
                product=product,
                credential_id=credential_id,
                account=account,
                label=label,
                deadline=deadline,
            )
        latest = await current(request, body.operation_id)
        if snapshot(latest) != authority or session_deadline(latest[3], latest[4], latest[5], require_session=False) < deadline:
            raise HTTPException(403, REFUSED)
        if await product_preflight(db, sm, binding, operation, credential_id, account) != product:
            raise HTTPException(403, REFUSED)
        if await registered_target(binding, operation, account=account, credential_id=credential_id, region=body.region) != target:
            raise HTTPException(403, REFUSED)
        if snapshot(await current(request, body.operation_id)) != authority:
            raise HTTPException(403, REFUSED)
        return {
            "version": 2,
            "admits_work": False,
            "operation_id": body.operation_id,
            "org_id": binding.org_id,
            "workspace_id": operation["workspace_id"],
            "credential_id": credential_id,
            "account_id": account,
            "authority_expires_at": deadline.isoformat(),
            "binding_digest": hashlib.sha256(json.dumps(target_binding, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "registered_target": target,
            "adp_org_id": binding.adp_org_id,
            **product,
            "checks": {"product_worker_delivery": False, "consent": True},
        }
    from src.internal.domain_provider_cleanup import cleanup_policy

    entry_arn = getattr(body, "access_entry_arn", None)
    policy, entry_identity = await cleanup_policy(binding, operation, entry_arn)

    session_expiry = None

    async def refresh(*, issued_expiry=None):
        latest = await current(request, body.operation_id)
        await verify_preparation(binding, latest[4], db)
        await verify_repair_delivery(binding, latest[4])
        if snapshot(latest) != authority:
            raise HTTPException(403, REFUSED)
        if await cleanup_policy(binding, operation, entry_arn) != (policy, entry_identity):
            raise HTTPException(403, REFUSED)
        # A shortened approval or runtime deadline must also constrain the answer.
        actual_expiry = issued_expiry or session_expiry
        current_deadline = session_deadline(latest[3], latest[4], latest[5], require_session=not preflight_only and actual_expiry is None)
        if actual_expiry is not None and not datetime.now(UTC) < actual_expiry <= current_deadline:
            raise HTTPException(403, REFUSED)
        if current_deadline < deadline:
            raise HTTPException(403, REFUSED)
        return frozenset({DELIVERY_PERMISSION})

    from src.shared.domain_provider_contract import reserved

    if reserved(credential_id):
        return await governed_session(
            body,
            db,
            sm,
            binding=binding,
            principal=principal,
            operation=operation,
            credential_id=credential_id,
            service=service,
            label=label,
            account=account,
            deadline=deadline,
            refresh=refresh,
            policy=policy,
            entry_identity=entry_identity,
            entry_arn=entry_arn,
            preflight_only=preflight_only,
        )

    operation_binding = OperationBinding(
        body.operation_id, lease["attempt_id"], operation["job_id"], binding.org_id, operation["workspace_id"], "aws", account
    )
    async with operation_session(binding) as operations:

        async def deliver(*, preflight=False):
            return await deliver_credential(
                db,
                sm,
                binding=operation_binding,
                credential_id=credential_id,
                service=service,
                label=label,
                recipient=principal,
                authenticated_recipient=principal,
                granted_permissions=await refresh(),
                refresh_executor=refresh,
                operation_session=operations,
                vault_org_id=binding.adp_org_id,
                preflight_only=preflight,
            )

        async def owner(credential):
            identity = await current_human_identity(db, subject=operation["requester"], adp_org_id=binding.adp_org_id)
            if (
                identity.get("subject") != operation["requester"]
                or identity.get("adp_org_id") != binding.adp_org_id
                or identity.get("principal_type") != "human"
                or identity.get("active") is not True
                or identity.get("enabled") is not True
                or not identity.get("membership_id")
            ):
                raise HTTPException(403, REFUSED)
            user = await db.scalar(
                select(User)
                .join(TenantMembership, TenantMembership.user_id == User.id)
                .where(
                    TenantMembership.id == identity["membership_id"],
                    TenantMembership.tenant_id == binding.adp_org_id,
                    TenantMembership.revoked_at.is_(None),
                    User.org_id == binding.adp_org_id,
                )
                .execution_options(populate_existing=True)
            )
            if (
                user is None
                or user.org_id != binding.adp_org_id
                or user.user_kind != "human"
                or user.is_shadow
                or credential.user_id != user.id
                or credential.org_id != user.org_id
                or credential.credential_type != "aws_role"
            ):
                raise HTTPException(403, REFUSED)
            return user.id

        credential, secret = await deliver(preflight=preflight_only)
        user_id = await owner(credential)
        evidence = verified_connection_evidence(credential)
        if await asyncio.to_thread(sm.current_version_id, credential.secret_arn) != evidence[1]:
            raise HTTPException(403, REFUSED)
        if preflight_only:
            await refresh()
            return {"admits_work": True, "operation_id": body.operation_id, "authority_expires_at": deadline.isoformat()}
        role, external_id, selected_account = connection_material(json.loads(secret.reveal()), credential.scopes or {}, credential)
        if selected_account != account:
            raise HTTPException(403, REFUSED)
        issued_at = datetime.now(UTC)
        result = await asyncio.to_thread(
            assume_role,
            role_arn=role,
            external_id=external_id,
            session_duration_seconds=900,
            default_region=body.region,
            user_id=user_id,
            agent_id="superplane-operation",
            task_id=body.operation_id,
            label=label,
            aws_region=body.region,
            session_policy=policy,
        )
        expiry = verify_session(result, role, deadline, issued_at=issued_at)
        session_expiry = expiry
        await verify_cleanup_session(result, entry_identity, entry_arn, body.region)
        latest, _ = await deliver(preflight=True)
        await db.refresh(latest)
        if await owner(latest) != user_id or verified_connection_evidence(latest) != evidence:
            raise HTTPException(403, REFUSED)
        await refresh()
        from src.internal.credential_routes import _write_audit

        await _write_audit(
            db,
            event_type="paid_provider_session_issued",
            org_id=binding.adp_org_id,
            actor_id=principal,
            details={"operation_id": body.operation_id, "credential_id": credential_id, "requester": user_id, "expires_at": expiry.isoformat()},
        )
        await db.commit()
        await refresh()
        latest, _ = await deliver(preflight=True)
        await db.refresh(latest)
        if await owner(latest) != user_id or verified_connection_evidence(latest) != evidence:
            raise HTTPException(403, REFUSED)
        return {
            "version": 1,
            "operation_id": body.operation_id,
            "credential_id": credential_id,
            "role_arn": role,
            "account_id": account,
            "region": body.region,
            "assumed_role_arn": result.assumed_role_arn,
            "assumed_role_id": result.assumed_role_id,
            "access_key_id": result.access_key_id,
            "secret_access_key": result.secret_access_key,
            "session_token": result.session_token,
            "expiration": expiry.isoformat(),
            "authority_expires_at": deadline.isoformat(),
            "access_entry_arn": entry_arn,
        }


async def governed_session(
    body,
    db,
    sm,
    *,
    binding,
    principal,
    operation,
    credential_id,
    service,
    label,
    account,
    deadline,
    refresh,
    policy,
    entry_identity,
    entry_arn,
    preflight_only,
):
    from src.internal.domain_provider_authority import material, read_report, require, resolve

    args = dict(
        subject=operation["requester"],
        adp_org_id=binding.adp_org_id,
        org_id=binding.org_id,
        workspace_id=operation["workspace_id"],
        service=service,
        label=label,
    )
    # The caller has already authenticated the current operation. Read-only
    # preflight brackets provider I/O once; credential issuance retains its
    # additional checks around STS and audit publication below.
    if not preflight_only:
        await refresh()
    record = await resolve(db, sm, credential_id, **args)
    require(record["account_id"] == account and record["region"] == body.region)
    deadline = min(deadline, datetime.fromisoformat(record["expires_at"]))
    require(datetime.now(UTC) + timedelta(seconds=0 if preflight_only else 900) < deadline)

    expiry = None

    async def revalidate():
        await refresh(issued_expiry=expiry)
        require(await resolve(db, sm, credential_id, **args) == record)
        await asyncio.to_thread(read_report, record, None)
        require(await resolve(db, sm, credential_id, **args) == record)
        await refresh(issued_expiry=expiry)
        if expiry is None:
            require(datetime.now(UTC) + timedelta(seconds=0 if preflight_only else 900) < deadline)
        else:
            require(datetime.now(UTC) < expiry <= deadline)

    if preflight_only:
        await asyncio.to_thread(read_report, record, None)
        require(await resolve(db, sm, credential_id, **args) == record)
        await refresh()
        require(datetime.now(UTC) < deadline)
        return {"admits_work": True, "operation_id": body.operation_id, "authority_expires_at": deadline.isoformat()}
    secret = await material(sm, record)
    await revalidate()
    issued_at = datetime.now(UTC)
    result = await asyncio.to_thread(
        assume_role,
        role_arn=record["role_arn"],
        external_id=secret["external_id"],
        session_duration_seconds=900,
        default_region=body.region,
        user_id=record["user_id"],
        agent_id="superplane-operation",
        task_id=body.operation_id,
        label=label,
        aws_region=body.region,
        session_policy=policy,
    )
    expiry = verify_session(result, record["role_arn"], deadline, issued_at=issued_at)
    require(result.assumed_role_id.split(":", 1)[0] == record["role_id"])
    await verify_cleanup_session(result, entry_identity, entry_arn, body.region)
    await revalidate()
    from src.internal.credential_routes import _write_audit

    await _write_audit(
        db,
        event_type="paid_domain_provider_session_issued",
        org_id=binding.adp_org_id,
        actor_id=principal,
        details={
            "operation_id": body.operation_id,
            "credential_id": credential_id,
            "generation": record["generation"],
            "requester": record["user_id"],
            "expires_at": expiry.isoformat(),
        },
    )
    await db.commit()
    await revalidate()
    return {
        "version": 1,
        "operation_id": body.operation_id,
        "credential_id": credential_id,
        "role_arn": record["role_arn"],
        "account_id": account,
        "region": body.region,
        "assumed_role_arn": result.assumed_role_arn,
        "assumed_role_id": result.assumed_role_id,
        "access_key_id": result.access_key_id,
        "secret_access_key": result.secret_access_key,
        "session_token": result.session_token,
        "expiration": expiry.isoformat(),
        "authority_expires_at": deadline.isoformat(),
        "access_entry_arn": entry_arn,
    }
