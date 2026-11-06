"""Platform-wide Smart Endpoint admission records."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from src.shared.models.base import Base, new_uuid, utcnow


class SmartEndpointOperation(Base):
    __tablename__ = "smart_endpoint_operations"
    __table_args__ = (
        CheckConstraint("action IN ('enable', 'disable')", name="ck_smart_endpoint_operation_action"),
        CheckConstraint("status IN ('pending', 'unknown', 'succeeded', 'failed')", name="ck_smart_endpoint_operation_status"),
        Index(
            "uq_smart_endpoint_active_operation",
            text("(1)"),
            unique=True,
            postgresql_where=text("status IN ('pending', 'unknown')"),
            sqlite_where=text("status IN ('pending', 'unknown')"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    request_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_user_id: Mapped[str] = mapped_column(String(255), ForeignKey("users.id"), nullable=False)
    progress: Mapped[str] = mapped_column(String(64), nullable=False, default="admitted")
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retries: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_class: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SmartEndpointEvent(Base):
    __tablename__ = "smart_endpoint_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    operation_id: Mapped[str] = mapped_column(String(36), ForeignKey("smart_endpoint_operations.id"), nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
