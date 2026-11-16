"""Resolve explicitly approved user credentials through the existing vault ACLs."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.shared.identity import resolve_canonical_user_id
from src.shared.models.vault import UserCredential
from src.shared.services.canonical_user import resolve_canonical_user
from src.shared.services.credential_resolver import CredentialNotFoundError, CredentialResolver

from .execution_policy import ExecutionPolicy


async def resolve_user_credential(
    session: AsyncSession,
    *,
    org_id: str,
    user_id: str,
    credential_id: str | None = None,
    service: str | None = None,
    label: str | None = None,
    product_id: str | None = None,
) -> UserCredential:
    canonical_id = await resolve_canonical_user_id(session, user_id, org_id=org_id)
    user = await resolve_canonical_user(session, canonical_id, calling_endpoint="execution-policy-credential")
    if user is None or user.org_id != org_id:
        raise CredentialNotFoundError("credential unavailable")
    if credential_id is not None:
        row = await session.scalar(select(UserCredential).where(UserCredential.id == credential_id, UserCredential.org_id == org_id))
        if row is None:
            raise CredentialNotFoundError("credential unavailable")
        service, label = row.service, row.label
        if row.product_id:
            if product_id is not None and row.product_id != product_id:
                raise CredentialNotFoundError("credential belongs to another product")
            product_id = row.product_id
    if not isinstance(service, str) or not service:
        raise CredentialNotFoundError("credential unavailable")
    credential = None
    if product_id:
        from fastapi import HTTPException

        from src.auth.product_aws_authority import require_product_member

        try:
            await require_product_member(session, user_id=user.id, org_id=org_id, product_id=product_id)
        except HTTPException:
            raise CredentialNotFoundError("product credential unavailable") from None
        query = select(UserCredential).where(
            UserCredential.org_id == org_id, UserCredential.product_id == product_id, UserCredential.service == service
        )
        if credential_id:
            query = query.where(UserCredential.id == credential_id)
        else:
            query = query.where(UserCredential.expires_at.is_(None))
        if label:
            query = query.where(UserCredential.label == label)
        rows = (await session.scalars(query)).all()
        if len(rows) > 1:
            raise CredentialNotFoundError("select a product AWS connection")
        credential = rows[0] if rows else None
        if credential is not None and credential.agent_consent is not True:
            raise CredentialNotFoundError("product agent access is disabled")
    if credential is None:
        credential = await CredentialResolver(session).resolve(
            org_id=org_id, user_id=user.id, team_id=user.team_id or None, service=service, label=label
        )
    if credential_id is not None and credential.id != credential_id:
        raise CredentialNotFoundError("credential unavailable")
    expiry = credential.expires_at
    if expiry is not None and (expiry if expiry.tzinfo is not None else expiry.replace(tzinfo=UTC)) <= datetime.now(UTC):
        raise CredentialNotFoundError("credential unavailable")
    return credential


async def validate_user_credential_authority(session: AsyncSession, *, policy: ExecutionPolicy, user_id: str) -> None:
    if policy.user_credentials is None:
        return
    for credential_id in policy.user_credentials.vault_credential_ids:
        await resolve_user_credential(session, org_id=policy.org_id, user_id=user_id, credential_id=credential_id)
