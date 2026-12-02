"""Receipt identities cannot silently reuse a request within a tenant."""

import uuid

import pytest
from app.models.cluster_registration_request import ClusterRegistrationRequest
from app.models.organization import Organization
from app.models.workspace import Workspace
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from tests.conftest import async_session_test


@pytest.mark.asyncio
async def test_registration_receipt_rejects_duplicate_operation_and_allows_aliases():
    org_id, workspace_id, operation_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with async_session_test() as session:
        session.add(
            Organization(id=org_id, name="example-organization", billing_plan="free")
        )
        session.add(
            Workspace(
                id=workspace_id,
                org_id=org_id,
                name="example-workspace",
                isolation_mode="dedicated",
                status="registered",
            )
        )
        await session.flush()

        def receipt(request_id):
            return ClusterRegistrationRequest(
                org_id=org_id,
                operation_id=request_id,
                workspace_id=workspace_id,
                request_digest="a" * 64,
                binding_digest="b" * 64,
                project_id="example-base-project",
                actor="example-human",
            )

        session.add_all([receipt(operation_id), receipt(uuid.uuid4())])
        await session.commit()
        rows = (await session.scalars(select(ClusterRegistrationRequest))).all()
        assert len(rows) == 2
        assert {row.workspace_id for row in rows} == {workspace_id}
    async with async_session_test() as duplicate_session:
        duplicate_session.add(receipt(operation_id))
        with pytest.raises(IntegrityError):
            await duplicate_session.flush()
        await duplicate_session.rollback()
        assert (
            len(
                (
                    await duplicate_session.scalars(select(ClusterRegistrationRequest))
                ).all()
            )
            == 2
        )
