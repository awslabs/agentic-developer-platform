"""Read-only Product AWS environments, each with a named availability reason (#10058).

Phase 0 of `docs/design/product-aws-credentials-for-desktop-agents.md`: the read API
alone. It issues no credentials, adds no grant model, no role template and no
infrastructure, and it is reachable by every caller because it is an ordinary
product-scoped read.

Two properties are the point of doing this first.

Unavailable environments are listed WITH their reason rather than omitted. The Dev Box
list path drops refusals (`crew/host_aws.py`, the `except HTTPException: continue` arm),
which is the single line that most directly produces "desktop agents have no reliable way
to get at the Product's AWS account": a member who is not the connection owner sees an
empty array and cannot tell an absent account from one they are simply not entitled to.

The refusal vocabulary exists before any issuance path depends on it (Decision 7), so it
is not retrofitted later. In particular the six distinct causes that
`verified_connection_evidence` collapses into one `connection_conflict` are split here into
named sub-reasons.

Authority is unchanged by this module: it reads what the caller can already see through
`scoped_product`, and reports the truth about it. The person-pinned v1 role means a
non-owner is reported as `product_aws_grant_absent`, which is exactly the state the later
grant model will fill in.
"""

from __future__ import annotations

from sqlalchemy import select

from src.auth.aws_connection_authority import connection_binding
from src.products.models import ProductProjectBinding, ProductSourceBinding
from src.shared.models.base import utcnow
from src.shared.models.organization import TeamMembership, User
from src.shared.models.vault import UserCredential

#: Every code a caller can receive, with the one action that resolves it. Codes are the
#: contract; the text is for a human and may be reworded.
NEXT_ACTIONS = {
    "product_aws_no_environment": "Link an AWS account to a Project of this Product in Settings, then verify it.",
    "product_aws_product_archived": "This Product is archived or retired; restore it before using its AWS environments.",
    "product_aws_product_teamless": "Give this Product a team; AWS access is granted through team membership.",
    "product_aws_not_a_member": "Ask a Product owner to add you to this Product's team.",
    "product_aws_grant_absent": "The connection owner must grant this environment to the Product before other members can use it.",
    "product_aws_consent_required": "The connection owner must enable agent access for this AWS connection.",
    "product_aws_connection_unverified": "Re-verify the AWS connection in Settings; the verification evidence no longer matches.",
    "product_aws_bootstrap_connection": "This is a deployment bootstrap connection; use the deployment workflow rather than a desktop session.",
}

#: Sub-reasons for `product_aws_connection_unverified`, splitting what the existing
#: verification check reports as one indistinguishable conflict.
NEVER_VERIFIED = "never_verified"
SECRET_ROTATED = "secret_rotated"
METADATA_CHANGED = "metadata_changed"
CONNECTION_EXPIRED = "connection_expired"
RESERVED_CREDENTIAL = "reserved_credential"


def connection_reason(credential, *, now=None):
    """`(reason, sub_reason)` for a connection that cannot serve a desktop, else `None`.

    Ordered most-specific first so a caller is told the thing they can act on. The checks
    mirror `verified_connection_evidence`; the difference is that each cause keeps its own
    name instead of collapsing into one conflict.
    """
    from src.shared.domain_provider_contract import reserved

    if reserved(getattr(credential, "id", None)):
        return "product_aws_connection_unverified", RESERVED_CREDENTIAL
    expiry = credential.expires_at
    if expiry is not None:
        moment = now or utcnow()
        if (expiry if expiry.tzinfo else expiry.replace(tzinfo=moment.tzinfo)) <= moment:
            return "product_aws_connection_unverified", CONNECTION_EXPIRED
    if (credential.scopes or {}).get("permission_tier") == "deploy-bootstrap":
        return "product_aws_bootstrap_connection", None
    if credential.agent_consent is not True:
        return "product_aws_consent_required", None
    if (
        not credential.aws_external_id
        or (credential.scopes or {}).get("status") != "verified"
        or credential.aws_verified_at is None
        or not credential.aws_verification_attempt
    ):
        return "product_aws_connection_unverified", NEVER_VERIFIED
    if not credential.aws_verified_version_id:
        return "product_aws_connection_unverified", SECRET_ROTATED
    if credential.aws_verified_binding != connection_binding(credential):
        # The authority fields moved after the verification that approved them.
        return "product_aws_connection_unverified", METADATA_CHANGED
    return None


async def _is_team_member(db, product, user_id):
    return await db.scalar(
        select(User.id)
        .join(TeamMembership, TeamMembership.user_id == User.id)
        .where(
            User.id == user_id,
            User.org_id == product.tenant_id,
            User.user_kind == "human",
            User.is_shadow.is_(False),
            TeamMembership.org_id == product.tenant_id,
            TeamMembership.team_id == product.team_id,
        )
    )


async def _environment_bindings(db, product):
    """Active `kind=environment, provider=aws` bindings of the Product's current Projects."""
    projects = (
        await db.scalars(
            select(ProductProjectBinding.project_id).where(
                ProductProjectBinding.tenant_id == product.tenant_id,
                ProductProjectBinding.product_id == product.id,
                ProductProjectBinding.valid_to.is_(None),
            )
        )
    ).all()
    if not projects:
        return []
    return list(
        (
            await db.scalars(
                select(ProductSourceBinding)
                .where(
                    ProductSourceBinding.tenant_id == product.tenant_id,
                    ProductSourceBinding.project_id.in_(projects),
                    ProductSourceBinding.kind == "environment",
                    ProductSourceBinding.provider == "aws",
                    ProductSourceBinding.unlinked_at.is_(None),
                )
                .order_by(ProductSourceBinding.project_id, ProductSourceBinding.id)
            )
        ).all()
    )


def _entry(binding, reason, sub_reason=None):
    return {
        "binding_id": binding.id,
        "project_id": binding.project_id,
        "account_id": binding.namespace,
        "region": binding.native_id,
        "binding_status": binding.status,
        "available": reason is None,
        "reason": reason,
        "reason_detail": sub_reason,
        "next_action": None if reason is None else NEXT_ACTIONS.get(reason),
    }


async def product_aws_environments(db, product, *, user_id, now=None):
    """Every AWS environment of this Product, available or not, each with its reason.

    `user_id` is the caller. A product-wide blocker is reported once in `unavailable_reason`
    and applied to every environment, so a caller never has to infer it from an empty list.
    """
    blocker = None
    if product.archived_at is not None or product.lifecycle_status == "retired":
        blocker = "product_aws_product_archived"
    elif not product.team_id:
        blocker = "product_aws_product_teamless"
    elif user_id is not None and await _is_team_member(db, product, user_id) is None:
        blocker = "product_aws_not_a_member"

    environments = []
    for binding in await _environment_bindings(db, product):
        if blocker is not None:
            environments.append(_entry(binding, blocker))
            continue
        if not binding.credential_id:
            environments.append(_entry(binding, "product_aws_grant_absent"))
            continue
        credential = await db.scalar(
            select(UserCredential).where(
                UserCredential.org_id == product.tenant_id,
                UserCredential.id == binding.credential_id,
                UserCredential.service == "aws",
                UserCredential.credential_type == "aws_role",
            )
        )
        if credential is None:
            environments.append(_entry(binding, "product_aws_grant_absent"))
            continue
        # Shared connections belong to this Product; personal v1 roles remain
        # available only to their owner. Membership was checked above.
        if (credential.product_id is not None and credential.product_id != product.id) or (
            credential.product_id is None and user_id is not None and credential.user_id != user_id
        ):
            environments.append(_entry(binding, "product_aws_grant_absent"))
            continue
        reason, sub_reason = connection_reason(credential, now=now) or (None, None)
        environments.append(_entry(binding, reason, sub_reason))

    return {
        "product_id": product.id,
        "unavailable_reason": blocker if environments or blocker else "product_aws_no_environment",
        "next_action": NEXT_ACTIONS.get(blocker) if blocker else (None if environments else NEXT_ACTIONS["product_aws_no_environment"]),
        "environments": environments,
    }
