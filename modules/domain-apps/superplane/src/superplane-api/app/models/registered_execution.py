"""Domain metadata for retained serving observations."""

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import UUID

from app.database import Base


class ControllerOperationReport(Base):
    __tablename__ = "controller_operation_reports"
    __table_args__ = {"info": {"postgresql_bootstrap_journal": True}}
    operation_id = Column(String(255), primary_key=True)
    org_id = Column(UUID(as_uuid=False), ForeignKey("organizations.id"), nullable=False)
    workspace_id = Column(
        UUID(as_uuid=False), ForeignKey("workspaces.id"), nullable=False
    )
    plan_digest = Column(String(64), nullable=False)
    product_run_id = Column(String(255), nullable=False)
    delivery_target_json = Column(Text, nullable=True)
    delivery_pending_json = Column(Text, nullable=True)
    delivery_receipt_json = Column(Text, nullable=True)
    delivery_attempts = Column(Integer, nullable=False, server_default="0")
    delivery_error = Column(String(80), nullable=True)
    delivery_after = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ControllerServingResult(Base):
    __tablename__ = "controller_serving_results"
    __table_args__ = (
        CheckConstraint("octet_length(content)<=4096", name="ck_serving_result_size"),
        CheckConstraint(
            "octet_length(placement_json)<=2048",
            name="ck_serving_result_placement_size",
        ),
        CheckConstraint(
            "octet_length(sizing_json)<=2048", name="ck_serving_result_sizing_size"
        ),
        {"info": {"postgresql_bootstrap_journal": True}},
    )
    operation_id = Column(String(255), primary_key=True)
    org_id = Column(UUID(as_uuid=False), ForeignKey("organizations.id"), nullable=False)
    workspace_id = Column(
        UUID(as_uuid=False), ForeignKey("workspaces.id"), nullable=False
    )
    deployment_id = Column(
        UUID(as_uuid=False), ForeignKey("deployments.id"), nullable=False
    )
    allocation_id = Column(String(255), nullable=False)
    plan_digest = Column(String(64), nullable=False)
    deployment_uid = Column(String(255), nullable=False)
    pod_uid = Column(String(255), nullable=False)
    model_name = Column(String(500), nullable=False)
    placement_json = Column(Text, nullable=False)
    sizing_json = Column(Text, nullable=False)
    content = Column(Text, nullable=False)
    sha256 = Column(String(64), nullable=False)
    redacted = Column(Boolean, nullable=False)
    product_run_id = Column(String(255), nullable=True)
    delivery_target_json = Column(Text, nullable=True)
    delivery_pending_json = Column(Text, nullable=True)
    delivery_receipt_json = Column(Text, nullable=True)
    delivery_attempts = Column(Integer, nullable=False, server_default="0")
    delivery_error = Column(String(80), nullable=True)
    delivery_after = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    captured_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
