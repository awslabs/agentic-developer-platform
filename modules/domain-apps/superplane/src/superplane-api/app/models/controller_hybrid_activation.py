"""Domain metadata for the operation-owned activation journal."""

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    Index,
    String,
    UniqueConstraint,
    func,
)

from app.database import Base


class ControllerHybridActivation(Base):
    __tablename__ = "controller_hybrid_activations"
    __table_args__ = (
        UniqueConstraint(
            "operation_id", "instance_id", name="uq_hybrid_activation_instance"
        ),
        CheckConstraint(
            "state IN ('prepared','creating','created','publishing','published','uncertain','cleaning','cleaned')",
            name="ck_hybrid_activation_state",
        ),
        CheckConstraint(
            "activation_id IS NULL OR state NOT IN ('prepared','creating')",
            name="ck_hybrid_activation_handle",
        ),
        Index(
            "ix_hybrid_activation_allocation", "org_id", "workspace_id", "allocation_id"
        ),
        {"info": {"postgresql_bootstrap_journal": True}},
    )
    reference = Column(String(255), primary_key=True)
    operation_id = Column(String(255), nullable=False)
    org_id = Column(String(255), nullable=False)
    workspace_id = Column(String(255), nullable=False)
    allocation_id = Column(String(255), nullable=False)
    plan_digest = Column(String(64), nullable=False)
    step_key = Column(String(255), nullable=False)
    instance_id = Column(String(32), nullable=False)
    region = Column(String(32), nullable=False)
    cluster_region = Column(String(32), nullable=False)
    account_id = Column(String(12), nullable=False)
    secret_ref = Column(String(255), nullable=False)
    activation_id = Column(String(64))
    state = Column(String(16), nullable=False, server_default="prepared")
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
