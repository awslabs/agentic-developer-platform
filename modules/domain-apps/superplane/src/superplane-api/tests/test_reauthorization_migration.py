# ruff: noqa: F811 -- imported pytest fixtures are injected by name.
"""Decision history survives rollout and cannot be edited or discarded."""

import pytest
from sqlalchemy import text

from tests.test_organization_grant_migration import (
    installation_postgres_url as installation_postgres_url,
    isolated_database as isolated_database,
    migrate,
    pytestmark,  # noqa: F401
)


async def test_reauthorization_history_is_immutable(isolated_database):
    _, engine, url, _, schema, _ = isolated_database
    result = migrate(url, schema, "upgrade", "head")
    assert result.returncode == 0, result.stderr
    async with engine.begin() as db:
        await db.execute(
            text("""INSERT INTO operation_reauthorizations
            (reauthorization_id,idempotency_key,original_approval_id,operation_id,org_id,workspace_id,
             requester,approved_by,plan_digest,expected_version,expires_at,created_at)
            VALUES ('renewal','request','original','operation','org','workspace','human','approver',
                    'digest',2,now()+interval '1 hour',now())""")
        )
        await db.execute(
            text(
                "UPDATE operation_reauthorizations SET result='allowed-once',decided_at=now()"
            )
        )
    for mutation in [
        "expires_at=now()+interval '2 hours'",
        "result='rejected'",
        "requester='foreign'",
        "original_approval_id='other'",
    ]:
        with pytest.raises(Exception, match="immutable"):
            async with engine.begin() as db:
                await db.execute(
                    text("UPDATE operation_reauthorizations SET " + mutation)
                )
    with pytest.raises(Exception, match="immutable"):
        async with engine.begin() as db:
            await db.execute(text("DELETE FROM operation_reauthorizations"))
    async with engine.begin() as db:
        await db.execute(text("UPDATE operation_reauthorizations SET revoked=true"))
    with pytest.raises(Exception, match="immutable"):
        async with engine.begin() as db:
            await db.execute(
                text("UPDATE operation_reauthorizations SET revoked=false")
            )
    result = migrate(url, schema, "downgrade", "045_approval_policy")
    assert result.returncode != 0
    async with engine.connect() as db:
        assert (
            await db.execute(text("SELECT version_num FROM alembic_version"))
        ).scalar_one() == "046_dispatch_reauthorization"
