"""Shared credential label indexes preserve completed deletion receipts."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.shared.models.organization import Organization
from src.shared.models.vault import UserCredential
from tests.migrations.conftest_postgres import downgrade, run_alembic, upgrade


@pytest.mark.parametrize("owner", ["team_id", "domain_app_id"])
def test_shared_label_migration_preserves_receipts_and_guards_rollback(pg_url, owner):
    upgrade(pg_url, "201_credential_deletion_receipt")
    engine = create_engine(pg_url)
    deleted_at = datetime(2026, 1, 1, tzinfo=UTC)
    metadata = {
        "org_id": "receipt-org",
        owner: "receipt-owner",
        "service": "github",
        "credential_type": "api_key",
        "label": "history",
        "secret_arn": "synthetic-secret-reference",
    }
    try:
        with Session(engine) as session:
            session.add(Organization(id="receipt-org", name="Receipt fixture"))
            session.commit()
            session.add(
                UserCredential(
                    id="retained-receipt",
                    **metadata,
                    expires_at=deleted_at,
                    deletion_requested_at=deleted_at,
                    deletion_completed_at=deleted_at,
                )
            )
            session.commit()
            session.add(UserCredential(id="replacement", **metadata))
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

        upgrade(pg_url, "202_credential_receipt_labels")
        with Session(engine) as session:
            session.add(UserCredential(id="replacement", **metadata))
            session.commit()
            receipt = session.get(UserCredential, "retained-receipt")
            assert getattr(receipt, owner) == metadata[owner]
            assert receipt.label == metadata["label"]
            assert receipt.deletion_completed_at == deleted_at
            session.add(UserCredential(id="duplicate-active", **metadata))
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

        result = run_alembic(pg_url, "downgrade", "201_credential_deletion_receipt")
        assert result.returncode != 0
        assert "Shared credential labels have been reused" in result.stderr
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "202_credential_receipt_labels"
            assert connection.scalar(text("SELECT count(*) FROM user_credentials")) == 2

        with Session(engine) as session:
            session.delete(session.get(UserCredential, "replacement"))
            session.commit()
        downgrade(pg_url, "201_credential_deletion_receipt")
        indexes = {index["name"]: index for index in inspect(engine).get_indexes("user_credentials")}
        name = f"uq_user_credentials_{owner.removesuffix('_id')}_service_label"
        assert "deletion_completed_at" not in str(indexes[name]["dialect_options"]["postgresql_where"])
        upgrade(pg_url, "202_credential_receipt_labels")
        with Session(engine) as session:
            assert session.get(UserCredential, "retained-receipt").deletion_completed_at == deleted_at
    finally:
        engine.dispose()
