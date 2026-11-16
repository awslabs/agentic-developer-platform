"""Read-only branch discovery works before setup and rechecks real ownership."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.models.configuration import Configuration, ConfigurationVersion
from sqlalchemy import delete

from src.l5_security_branch import discover
from tests.products.test_continuum_branch_target import branch_fixture, consent_fixture, l5_owner, prepared_security  # noqa: F401


async def test_branch_discovery_before_first_security_configuration(branch_fixture, db_session, monkeypatch):  # noqa: F811
    fixture = branch_fixture
    await db_session.execute(delete(ConfigurationVersion))
    await db_session.execute(delete(Configuration))
    await db_session.commit()
    fixture.backend.options = AsyncMock(return_value={"sources": [fixture.source]})
    native = AsyncMock(return_value={"default_branch": "main", "branches": [{"name": "main", "commit_sha": "a" * 40}]})
    monkeypatch.setattr("src.l5_security_branch.read_branches", native)
    result = await discover(
        fixture.backend, fixture.product_id, fixture.project_id, fixture.source["source_connection_id"], fixture.source["record_id"]
    )
    assert result["default_branch"] == "main"
    native.assert_awaited_once()


async def test_branch_discovery_cannot_continue_after_relationship_unlink(branch_fixture, db_session, monkeypatch):  # noqa: F811
    fixture = branch_fixture
    fixture.backend.options = AsyncMock(return_value={"sources": [fixture.source]})

    async def unlink(*args, **kwargs):
        relationship = await fixture.backend.relationship(fixture.product_id, fixture.project_id)
        relationship.valid_to = datetime.now(UTC)
        await db_session.commit()
        return {"default_branch": "main", "branches": []}

    monkeypatch.setattr("src.l5_security_branch.read_branches", AsyncMock(side_effect=unlink))
    with pytest.raises(HTTPException) as error:
        await discover(fixture.backend, fixture.product_id, fixture.project_id, fixture.source["source_connection_id"], fixture.source["record_id"])
    assert error.value.status_code == 404
