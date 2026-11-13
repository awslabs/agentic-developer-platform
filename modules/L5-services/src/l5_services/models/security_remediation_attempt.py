"""Linked repair attempts retain the original repair and native scan allowance."""

from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base
from .configuration import Payload


class SecurityRemediationAttempt(Base):
    __tablename__ = "l5_security_remediation_attempts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "result_id", "artifact_id"],
            [
                "l5_security_remediations.tenant_id",
                "l5_security_remediations.result_id",
                "l5_security_remediations.artifact_id",
            ],
        ),
        UniqueConstraint(
            "tenant_id",
            "result_id",
            "artifact_id",
            "predecessor_task_id",
            name="uq_l5_repair_predecessor",
        ),
        UniqueConstraint(
            "tenant_id",
            "result_id",
            "artifact_id",
            "idempotency_key",
            name="uq_l5_repair_retry_key",
        ),
        UniqueConstraint(
            "tenant_id",
            "result_id",
            "artifact_id",
            "attempt_number",
            name="uq_l5_repair_ordinal",
        ),
        CheckConstraint(
            "attempt_number >= 2 AND attempt_number <= 32", name="ck_l5_repair_ordinal"
        ),
    )

    tenant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    result_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    artifact_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    attempt_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    actor_id: Mapped[str] = mapped_column(String(255), nullable=False)
    predecessor_task_id: Mapped[str] = mapped_column(String(40), nullable=False)
    predecessor_attempt_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True
    )
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    request_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    root_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    predecessor_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(String(1000), nullable=False)
    eligibility: Mapped[dict] = mapped_column(Payload, nullable=False)
    receipt: Mapped[dict] = mapped_column(Payload, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
