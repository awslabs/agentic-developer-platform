"""Managed GitLab namespaces. Provider IDs survive Product renames and retries."""

from datetime import datetime

from sqlalchemy import JSON, BigInteger, Boolean, CheckConstraint, DateTime, ForeignKeyConstraint, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from src.shared.models.base import Base, utcnow


class ProductGitlabHome(Base):
    __tablename__ = "product_gitlab_homes"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "product_id"], ["products.tenant_id", "products.id"]),
        Index("ix_gitlab_home_reconcile", "checked_at", "tenant_id", "product_id"),
    )

    tenant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    instance_url: Mapped[str] = mapped_column(String(512), nullable=False)
    group_id: Mapped[int | None] = mapped_column(BigInteger)
    full_path: Mapped[str | None] = mapped_column(String(512))
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="preparing")
    error_code: Mapped[str | None] = mapped_column(String(64))
    membership_digest: Mapped[str | None] = mapped_column(String(64))
    # Canonical login user ID -> GitLab user ID. Contains no credentials.
    members: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class ProductGitlabAutomation(Base):
    """Product intent and safe progress only; provider credentials never enter SQL."""

    __tablename__ = "product_gitlab_automation"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "product_id"], ["products.tenant_id", "products.id"]),
        CheckConstraint(
            "credential_preparation_project_id IS NULL OR (credential_preparation_project_id > 0 AND NOT enabled)",
            name="ck_gitlab_credential_preparation_inert",
        ),
    )

    tenant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # Native repository ID, not an authority or an active enrollment. The home
    # worker may prepare its own Developer bot without creating a webhook.
    credential_preparation_project_id: Mapped[int | None] = mapped_column(BigInteger)
    default_project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    personas: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="preparing")
    error_code: Mapped[str | None] = mapped_column(String(64))
    repositories: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    updated_by: Mapped[str] = mapped_column(String(255), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ProductGitlabIntegrationCredential(Base):
    """Owner intent for a separate provider bot; never contains a token."""

    __tablename__ = "product_gitlab_integration_credentials"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "product_id"], ["products.tenant_id", "products.id"]),
        CheckConstraint("native_project_id > 0", name="ck_gitlab_integration_project"),
        CheckConstraint("purpose = 'aws_devops_code_review'", name="ck_gitlab_integration_purpose"),
    )

    tenant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    product_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    native_project_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    purpose: Mapped[str] = mapped_column(String(64), primary_key=True, default="aws_devops_code_review")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="preparing")
    repository: Mapped[str | None] = mapped_column(String(512))
    agent_user_id: Mapped[int | None] = mapped_column(BigInteger)
    credential_ref: Mapped[str | None] = mapped_column(String(1024))
    credential_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))
    updated_by: Mapped[str] = mapped_column(String(255), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
