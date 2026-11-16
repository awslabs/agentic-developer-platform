"""Retained patch review, Task handoff and exact-revision rescan receipts."""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKeyConstraint, String
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base
from .configuration import Payload


class SecurityRemediation(Base):
    __tablename__ = "l5_security_remediations"
    __table_args__ = (ForeignKeyConstraint(["tenant_id", "result_id"],
                                          ["l5_service_result_details.tenant_id", "l5_service_result_details.result_id"]),)

    tenant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    result_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    artifact_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    actor_id: Mapped[str] = mapped_column(String(255), nullable=False)
    receipt: Mapped[dict] = mapped_column(Payload, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
