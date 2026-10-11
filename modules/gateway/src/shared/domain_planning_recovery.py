"""Protected installer evidence for an unstarted, expired initial plan.

Only the infrastructure owner can write this namespace in the provider authority
table. This record attests a retained-state inspection; it is not human approval,
credential non-issuance, or a general declaration that cloud resources are absent.
"""

from datetime import UTC, datetime, timedelta

from src.shared.domain_provider_contract import digest

IDENTITY = ("org_id", "workspace_id", "operation_id", "plan_digest", "source_key", "source_fence")


def record_id(identity):
    return "sppr1:" + digest({key: identity[key] for key in IDENTITY})


def validate(value):
    if not isinstance(value, dict):
        raise ValueError("planning owner evidence unavailable")
    now = datetime.now(UTC)
    checked = datetime.fromisoformat(value["checked_at"])
    expiry = datetime.fromisoformat(value["expires_at"])
    if (
        value.get("version") != 1
        or value.get("evidence_kind") != "planning-start-barrier-v1"
        or value.get("planning_started") is not False
        or value.get("record_id") != record_id(value)
        or checked.tzinfo is None
        or expiry.tzinfo is None
        or not checked <= now < expiry <= checked + timedelta(hours=1)
        or type(value.get("source_fence")) is not int
        or not 1 <= value["source_fence"] <= 32
        or not value.get("source_principal")
        or not value.get("workload_binding")
        or not value.get("storage_uid")
        or not value.get("volume_uid")
        or not value.get("inspection_sha256")
        or not value.get("source_image")
    ):
        raise ValueError("planning owner evidence invalid or expired")
    return value
