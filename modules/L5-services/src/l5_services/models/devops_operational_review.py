"""Native custom-agent definitions and one-invocation schedule journals."""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKeyConstraint, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base
from .configuration import Payload


class DevopsOperationalReview(Base):
    __tablename__ = "l5_devops_operational_reviews"
    __table_args__ = (
        UniqueConstraint("tenant_id", "binding_id", "name"),
        ForeignKeyConstraint(["tenant_id", "binding_id"], ["l5_service_bindings.tenant_id", "l5_service_bindings.binding_id"]),
    )
    tenant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    review_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(255), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    binding_id: Mapped[str] = mapped_column(String(36), nullable=False)
    configuration_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    binding_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    definition: Mapped[dict] = mapped_column(Payload, nullable=False)
    definition_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    prompt: Mapped[str] = mapped_column(String(50000), nullable=False)
    native_space_id: Mapped[str] = mapped_column(String(255), nullable=False)
    native_asset_ref: Mapped[dict | None] = mapped_column(Payload)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    last_error: Mapped[dict | None] = mapped_column(Payload)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class DevopsOperationalReviewRun(Base):
    __tablename__ = "l5_devops_operational_review_runs"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "review_id"], ["l5_devops_operational_reviews.tenant_id", "l5_devops_operational_reviews.review_id"]),
        ForeignKeyConstraint(["tenant_id", "run_id"], ["l5_service_runs.tenant_id", "l5_service_runs.run_id"]),
    )
    tenant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    run_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    review_id: Mapped[str] = mapped_column(String(36), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    request: Mapped[dict] = mapped_column(Payload, nullable=False)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    native_trigger_id: Mapped[str | None] = mapped_column(String(255))
    native_task_id: Mapped[str | None] = mapped_column(String(255))
    native_execution_id: Mapped[str | None] = mapped_column(String(255))
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    cleanup_state: Mapped[str] = mapped_column(String(32), nullable=False, default="not_created")
    last_error: Mapped[dict | None] = mapped_column(Payload)
    result_id: Mapped[str | None] = mapped_column(String(36))
