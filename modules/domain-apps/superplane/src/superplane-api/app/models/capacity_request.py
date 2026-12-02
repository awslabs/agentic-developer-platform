"""One approved serving outcome and its independently owned native allocations."""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
)
from app.database import Base


class CapacityRequest(Base):
    __tablename__ = "capacity_requests"
    id = Column(String(36), primary_key=True)
    org_id = Column(String(255), nullable=False)
    workspace_id = Column(String(255), nullable=False)
    requester = Column(String(255), nullable=False)
    product_run_id = Column(String(255), nullable=False)
    approval_id = Column(String(64), nullable=False, unique=True)
    request_payload = Column(Text, nullable=False)
    plan_digest = Column(String(64), nullable=False)
    strategy_json = Column(Text, nullable=False)
    workload_receipt_json = Column(Text, nullable=True)
    workload_manifest_json = Column(Text, nullable=True)
    deadline = Column(DateTime(timezone=True), nullable=False)
    desired_nodes = Column(BigInteger, nullable=False)
    max_cost_micros = Column(BigInteger, nullable=False)
    revoked = Column(Boolean, nullable=False, default=False)
    __table_args__ = (CheckConstraint("desired_nodes > 0 AND max_cost_micros > 0"),)


class CapacityAllocation(Base):
    __tablename__ = "capacity_allocations"
    id = Column(String(36), primary_key=True)  # explicit derived authorization ID
    capacity_request_id = Column(
        String(36), ForeignKey("capacity_requests.id"), nullable=False
    )
    org_id = Column(String(255), nullable=False)
    workspace_id = Column(String(255), nullable=False)
    requester = Column(String(255), nullable=False)
    request_id = Column(String(36), nullable=False)
    request_digest = Column(String(64), nullable=False)
    request_payload = Column(Text, nullable=False)
    body_json = Column(Text, nullable=False)
    input_digest = Column(String(64), nullable=False)
    profile_id = Column(String(63), nullable=False)
    deployment_id = Column(String(36), nullable=False)
    operation_id = Column(String(36), nullable=True)
    allocation_id = Column(String(36), nullable=False)
    cluster_name = Column(String(63), nullable=False)
    nodes = Column(BigInteger, nullable=False)
    cost_micros = Column(BigInteger, nullable=False)
    resource_units = Column(BigInteger, nullable=False)
    runtime_seconds = Column(BigInteger, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    state = Column(String(16), nullable=False, default="reserved")
    __table_args__ = (
        UniqueConstraint(
            "org_id", "workspace_id", "request_id", name="uq_capacity_child_request"
        ),
        UniqueConstraint(
            "org_id",
            "workspace_id",
            "requester",
            "request_digest",
            name="uq_capacity_child_digest",
        ),
        CheckConstraint(
            "nodes > 0 AND cost_micros > 0 AND resource_units > 0 AND runtime_seconds > 0"
        ),
        CheckConstraint("state IN ('reserved','admitted','cleaned')"),
    )


class CapacitySlot(Base):
    __tablename__ = "capacity_slots"
    key = Column(String(64), primary_key=True)
    allocation_id = Column(
        String(36), ForeignKey("capacity_allocations.id"), nullable=False
    )
    cluster_arn = Column(String(255), nullable=False)
    gateway_instance_id = Column(String(64), nullable=False)
    gateway_vpc_ip = Column(String(64), nullable=False)
    node_tunnel_ip = Column(String(64), nullable=False)
    __table_args__ = (
        UniqueConstraint(
            "gateway_instance_id", "gateway_vpc_ip", name="uq_capacity_gateway_ip"
        ),
        UniqueConstraint(
            "gateway_instance_id", "node_tunnel_ip", name="uq_capacity_tunnel_ip"
        ),
    )
