"""Product identity, governed Projects, and immutable operation history."""

from datetime import datetime

from sqlalchemy import JSON, BigInteger, CheckConstraint, DateTime, ForeignKeyConstraint, Index, String, Text, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.shared.models.base import Base, new_uuid, utcnow

ProfileJSON = JSON().with_variant(JSONB(), "postgresql")


class Product(Base):
    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("revision >= 1"),
        Index("ix_products_created", "tenant_id", "created_at", "id"),
        Index("ix_products_owner", "tenant_id", "owner_user_id", "id"),
        Index("ix_products_team", "tenant_id", "team_id", "id"),
    )

    tenant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    intended_users: Mapped[list] = mapped_column(ProfileJSON, nullable=False)
    owner_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    team_id: Mapped[str | None] = mapped_column(String(255))
    starting_point: Mapped[str] = mapped_column(String(20), nullable=False)
    lifecycle_status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft", server_default="draft")
    domain: Mapped[str | None] = mapped_column(String(200))
    goals: Mapped[list] = mapped_column(ProfileJSON, nullable=False, default=list)
    provenance: Mapped[list] = mapped_column(ProfileJSON, nullable=False, default=list)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1, server_default="1")
    schema_version: Mapped[str] = mapped_column(String(16), nullable=False, default="1.0", server_default="1.0")
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (Index("ix_projects_created", "tenant_id", "created_at", "id"),)

    tenant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    id: Mapped[str] = mapped_column(String(255), primary_key=True, default=new_uuid)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    owner_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="registered", server_default="registered")
    configuration: Mapped[dict] = mapped_column(ProfileJSON, nullable=False, default=dict)
    provenance: Mapped[list] = mapped_column(ProfileJSON, nullable=False, default=list)
    execution_policy_ref: Mapped[dict | None] = mapped_column(ProfileJSON)
    budget_policy_ref: Mapped[dict | None] = mapped_column(ProfileJSON)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ProductProjectBinding(Base):
    __tablename__ = "product_project_bindings"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "product_id"], ["products.tenant_id", "products.id"]),
        ForeignKeyConstraint(["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"]),
        CheckConstraint("valid_to IS NULL OR valid_to > valid_from"),
        Index("ix_bindings_product", "tenant_id", "product_id", "valid_to", "project_id"),
        Index(
            "uq_bindings_current_project",
            "tenant_id",
            "project_id",
            unique=True,
            postgresql_where=text("valid_to IS NULL"),
            sqlite_where=text("valid_to IS NULL"),
        ),
    )

    tenant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    product_id: Mapped[str] = mapped_column(String(36), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    relationship_revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    supersedes_revision: Mapped[int | None] = mapped_column(BigInteger)
    mapping_version: Mapped[str] = mapped_column(String(64), nullable=False, default="profile-registry-1")
    source_connection_id: Mapped[str] = mapped_column(String(255), nullable=False, default="adp.profile")
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    provenance: Mapped[dict] = mapped_column(ProfileJSON, nullable=False)


class ProductOperation(Base):
    __tablename__ = "product_operations"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "product_id"], ["products.tenant_id", "products.id"]),
        ForeignKeyConstraint(["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"]),
        ForeignKeyConstraint(["tenant_id", "session_id"], ["product_onboarding_sessions.tenant_id", "product_onboarding_sessions.id"]),
        UniqueConstraint("tenant_id", "actor_id", "operation", "key_hash"),
    )

    tenant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    product_id: Mapped[str | None] = mapped_column(String(36))
    project_id: Mapped[str | None] = mapped_column(String(255))
    session_id: Mapped[str | None] = mapped_column(String(36))
    actor_id: Mapped[str] = mapped_column(String(255), nullable=False)
    operation: Mapped[str] = mapped_column(String(64), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="succeeded")
    request: Mapped[dict] = mapped_column(ProfileJSON, nullable=False)
    receipt: Mapped[dict | None] = mapped_column(ProfileJSON)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


def initial_onboarding_steps() -> dict:
    return {section: {"status": "not_started", "evidence_refs": []} for section in ("information", "basic", "advanced", "financials")}


class ProductOnboardingSession(Base):
    __tablename__ = "product_onboarding_sessions"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "product_id"], ["products.tenant_id", "products.id"]),
        ForeignKeyConstraint(["tenant_id", "project_id"], ["projects.tenant_id", "projects.id"]),
        CheckConstraint("state IN ('open', 'waiting_external', 'completed', 'cancelled')"),
        CheckConstraint("last_product_revision >= 1"),
        Index("ix_onboarding_actor_state", "tenant_id", "project_id", "actor_user_id", "state", "id"),
        Index(
            "uq_onboarding_active_actor",
            "tenant_id",
            "product_id",
            "project_id",
            "actor_user_id",
            unique=True,
            postgresql_where=text("state IN ('open', 'waiting_external')"),
            sqlite_where=text("state IN ('open', 'waiting_external')"),
        ),
    )

    tenant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    product_id: Mapped[str] = mapped_column(String(36), nullable=False)
    project_id: Mapped[str] = mapped_column(String(255), nullable=False)
    actor_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False, default="open", server_default="open")
    steps: Mapped[dict] = mapped_column(ProfileJSON, nullable=False, default=initial_onboarding_steps)
    proposals: Mapped[list] = mapped_column(ProfileJSON, nullable=False, default=list)
    rule_version: Mapped[str] = mapped_column(String(32), nullable=False, default="profile-1", server_default="profile-1")
    last_product_revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class ProductChange(Base):
    __tablename__ = "product_changes"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "product_id"], ["products.tenant_id", "products.id"]),
        ForeignKeyConstraint(["tenant_id", "operation_id"], ["product_operations.tenant_id", "product_operations.id"]),
        UniqueConstraint("tenant_id", "product_id", "revision"),
    )

    tenant_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_uuid)
    product_id: Mapped[str] = mapped_column(String(36), nullable=False)
    project_id: Mapped[str | None] = mapped_column(String(255))
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False)
    schema_version: Mapped[str] = mapped_column(String(16), nullable=False, default="1.0")
    actor_id: Mapped[str] = mapped_column(String(255), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(36), nullable=False)
    changed_paths: Mapped[list] = mapped_column(ProfileJSON, nullable=False)
    snapshot: Mapped[dict] = mapped_column(ProfileJSON, nullable=False)
    source_revisions: Mapped[list] = mapped_column(ProfileJSON, nullable=False, default=list)
    relationship_versions: Mapped[list] = mapped_column(ProfileJSON, nullable=False, default=list)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
