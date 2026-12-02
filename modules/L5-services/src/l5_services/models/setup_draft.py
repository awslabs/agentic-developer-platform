"""Autofill drafts are separate from live configuration and native setup receipts."""

from sqlalchemy import Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base
from .configuration import Payload


class SetupDraft(Base):
    __tablename__ = "l5_service_setup_drafts"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "product_id",
            "project_id",
            "owner_id",
            "service_id",
            "capability",
        ),
    )

    tenant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    draft_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(255), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(255), nullable=False)
    service_id: Mapped[str] = mapped_column(String(32), nullable=False)
    capability: Mapped[str] = mapped_column(String(32), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    values: Mapped[dict] = mapped_column(Payload, nullable=False)
    selection: Mapped[dict] = mapped_column(Payload, nullable=False)
    task: Mapped[dict | None] = mapped_column(Payload, nullable=True)
