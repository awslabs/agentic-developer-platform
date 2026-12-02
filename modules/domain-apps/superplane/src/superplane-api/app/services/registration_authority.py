"""Recheck the verified registration principal immediately before credential use."""

import uuid

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.adapters.product_aws_session import refusal
from app.current_identity import (
    IdentityDenied,
    IdentityUnavailable,
    require_current_identity,
)
from app.database import async_session_factory
from app.models.organization import Organization
from app.models.organization_grant import (
    ORGANIZATION_ADMINISTER,
    OrganizationGrantRecord,
)


async def require_registration_authority(request, org_id: uuid.UUID, caller):
    principal = caller.principal
    if (
        principal.account_type != "human"
        or not caller.source_org_id
        or not caller.identity_evidence
        or principal.org_id != str(org_id)
        or not principal.subject
    ):
        raise refusal(
            403,
            "registration_authority_denied",
            "Verified registration identity is required",
        )

    try:
        async with async_session_factory() as db:
            organization = await db.scalar(
                select(Organization.id).where(
                    Organization.id == org_id,
                    Organization.adp_org_id == caller.source_org_id,
                )
            )
            if organization is None:
                raise refusal(
                    403,
                    "registration_authority_denied",
                    "Organization binding is unavailable",
                )
            grant = await db.scalar(
                select(OrganizationGrantRecord).where(
                    OrganizationGrantRecord.org_id == org_id,
                    OrganizationGrantRecord.principal == principal.subject,
                    OrganizationGrantRecord.principal_type == "human",
                    OrganizationGrantRecord.revoked_at.is_(None),
                )
            )
            if (
                grant is None
                or ORGANIZATION_ADMINISTER not in grant.permission_values()
            ):
                raise refusal(
                    403,
                    "registration_authority_denied",
                    "Current organization administrator required",
                )
    except SQLAlchemyError:
        raise refusal(
            503,
            "registration_authority_unavailable",
            "Organization authority is unavailable",
        ) from None

    try:
        await require_current_identity(
            getattr(request.app.state, "current_identity_reader", None),
            subject=principal.subject,
            principal_type="human",
            adp_org_id=caller.source_org_id,
            membership_id=caller.identity_evidence,
        )
    except IdentityDenied:
        raise refusal(
            403, "registration_authority_denied", "Current human membership required"
        ) from None
    except IdentityUnavailable:
        raise refusal(
            503, "registration_authority_unavailable", "Current identity is unavailable"
        ) from None
