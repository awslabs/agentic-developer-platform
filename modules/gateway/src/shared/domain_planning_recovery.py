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


def validate(value, *, completion=False):
    if not isinstance(value, dict):
        raise ValueError("planning owner evidence unavailable")
    now = datetime.now(UTC)
    checked = datetime.fromisoformat(value["checked_at"])
    expiry = datetime.fromisoformat(value["expires_at"])
    if (
        value.get("version") != 1
        or value.get("evidence_kind") != ("saved-plan-finalization-v1" if completion else "planning-start-barrier-v1")
        or value.get("planning_started") is not completion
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
    if completion:
        import re

        boundary = value.get("preparation_boundary", {})
        observation = boundary.get("observation", {})
        files = observation.get("files", {})
        if (
            value.get("apply_started") is not False
            or "attempt_extension" in value
            or boundary.get("kind") != "saved-plan-finalization-v1"
            or observation.get("version") != 1
            or observation.get("terraform_version") != "1.9.8"
            or observation.get("initial_create_only") is not True
            or observation.get("offline_guard_passed") is not True
            or set(files)
            != {
                "workspace.tfplan",
                "workspace-plan.json",
                "workspace-inventory.json",
                "workspace-estimate.json",
                "workspace-authorization.proposed.json",
            }
            or any(not isinstance(v, str) or not re.fullmatch(r"[a-f0-9]{64}", v) for v in files.values())
            or any(boundary.get("entries", {}).get("review/" + name) != {"kind": "file", "sha256": digest} for name, digest in files.items())
            or any(observation.get("target", {}).get(k) != value[k] for k in ("account_id", "org_id", "workspace_id"))
            or observation.get("target", {}).get("aws_region") != value["region"]
        ):
            raise ValueError("saved plan completion evidence is incomplete")
    return value
