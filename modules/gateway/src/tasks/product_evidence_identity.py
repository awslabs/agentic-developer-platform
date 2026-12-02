"""Internal, package-scoped read identity; never a login or execution authority."""

from datetime import UTC, datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict

from src.products.models import ProductOperation


class TaskEvidenceReader(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    user_id: str
    org_id: str
    cognito_username: str = ""
    # Package readers do not inherit token-time team/department sharing claims.
    team_id: Literal[""] = ""
    department_id: Literal[""] = ""
    account_type: Literal["human"] = "human"
    auth_source: Literal["task_evidence"] = "task_evidence"
    token_use: Literal[""] = ""
    is_admin: Literal[False] = False
    product_id: str
    package_id: str
    package_actor_id: str
    package_digest: str
    expires_at: AwareDatetime

    async def permits(self, db, *, tenant_id, product_id, contribution_id, destination, action):
        if (
            action != "read"
            or destination != "product-context"
            or tenant_id != self.org_id
            or product_id != self.product_id
            or self.expires_at <= datetime.now(UTC)
        ):
            return False
        operation = await db.get(ProductOperation, (tenant_id, self.package_id), populate_existing=True)
        if operation is None or operation.expires_at is None:
            return False
        expiry = operation.expires_at.replace(tzinfo=operation.expires_at.tzinfo or UTC)
        return (
            operation.operation == "prepareTaskContext"
            and operation.state == "succeeded"
            and operation.actor_id == self.package_actor_id
            and operation.product_id == product_id
            and operation.request_hash == self.package_digest
            and expiry == self.expires_at
            and any(
                claim.get("kind") == "service" and claim.get("source_id") == contribution_id
                for claim in (operation.receipt or {}).get("content", {}).get("evidence", [])
            )
        )
