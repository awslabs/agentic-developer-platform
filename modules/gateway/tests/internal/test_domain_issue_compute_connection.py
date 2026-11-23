"""Original issue Nebius checks read current vault metadata, never key material."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import event

from src.internal.domain_issue_admission import compute_connection_metadata
from src.internal.domain_operation_routes import IssueComputeConnection
from src.shared.models.organization import User
from src.shared.models.vault import UserCredential
from tests.internal.test_domain_serving_results import source_context  # noqa: F401

DESCRIPTOR = {
    "provider": "nebius",
    "credential_id": "90000000-0000-0000-0000-000000000001",
    "tenant_id": "tenant-fixture0001",
    "project_id": "project-fixture0001",
}


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "missing",
        "other_owner",
        "other_org",
        "service",
        "type",
        "no_consent",
        "expired",
        "deleting",
        "deleted",
        "tenant",
        "no_tenant",
        "team",
        "product",
        "domain",
    ],
)
async def test_current_metadata_and_explicit_personal_consent_are_required(source_context, fault):  # noqa: F811
    db = source_context.db
    db.add(User(id="other-owner", org_id="tenant", team_id="team", email="another@example.invalid"))
    await db.flush()
    row = UserCredential(
        id=DESCRIPTOR["credential_id"],
        org_id="tenant",
        user_id="owner",
        service="nebius",
        credential_type="config_file",
        label="compute",
        secret_arn="never-read-compute-secret",
        agent_consent=True,
        scopes={"nebius_tenant_id": DESCRIPTOR["tenant_id"]},
    )
    if fault == "other_owner":
        row.user_id = "other-owner"
    elif fault == "other_org":
        row.org_id = "other-tenant"
    elif fault == "service":
        row.service = "aws"
    elif fault == "type":
        row.credential_type = "bearer"
    elif fault == "no_consent":
        row.agent_consent = False
    elif fault == "expired":
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    elif fault == "deleting":
        row.deletion_requested_at = datetime.now(UTC)
    elif fault == "deleted":
        row.deletion_completed_at = datetime.now(UTC)
    elif fault == "tenant":
        row.scopes = {"nebius_tenant_id": "tenant-another0001"}
    elif fault == "no_tenant":
        row.scopes = {}
    elif fault in {"team", "product", "domain"}:
        row.user_id = None
        setattr(row, {"team": "team_id", "product": "product_id", "domain": "domain_app_id"}[fault], "product-a" if fault == "product" else "team")
    if fault != "missing":
        db.add(row)
    await db.commit()
    statements = []

    def capture(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(db.bind.sync_engine, "before_cursor_execute", capture)
    try:
        descriptor = IssueComputeConnection(**DESCRIPTOR)
        if fault is not None:
            with pytest.raises(HTTPException) as denied:
                await compute_connection_metadata(db, descriptor, owner_id="owner", tenant_id="tenant")
            assert denied.value.status_code == 403
        else:
            result = await compute_connection_metadata(db, descriptor, owner_id="owner", tenant_id="tenant")
            assert result == {**DESCRIPTOR, "owner_user_id": "owner", "org_id": "tenant"}
            # Project is the installed/approved target, not a fabricated vault scope.
            assert row.scopes == {"nebius_tenant_id": DESCRIPTOR["tenant_id"]}
            row.agent_consent = False
            await db.commit()
            with pytest.raises(HTTPException):
                await compute_connection_metadata(db, descriptor, owner_id="owner", tenant_id="tenant")
        reads = [statement for statement in statements if statement.lstrip().upper().startswith("SELECT")]
        assert reads
        assert all("secret_arn" not in statement and "user_credentials.scopes" in statement for statement in reads)
    finally:
        event.remove(db.bind.sync_engine, "before_cursor_execute", capture)


@pytest.mark.parametrize(
    "changed",
    [
        {"provider": "aws"},
        {"credential_id": "not-a-uuid"},
        {"tenant_id": "project-fixture0001"},
        {"project_id": "../project"},
        {"project_id": 7},
        {"credential_value": "must-not-be-accepted"},
    ],
)
def test_compute_descriptor_rejects_unknown_fields_and_unbounded_ids(changed):
    with pytest.raises(ValidationError):
        IssueComputeConnection(**(DESCRIPTOR | changed))
