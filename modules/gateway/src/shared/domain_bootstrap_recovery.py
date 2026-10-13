"""Protected source qualification for a bootstrap that never acquired authority."""

import re
from datetime import UTC, datetime, timedelta

from src.shared.domain_bootstrap_boundary import SOURCE_HASHES, SOURCE_IMAGE_DIGEST, SOURCE_REVISION
from src.shared.domain_provider_contract import digest

IDENTITY = ("org_id", "workspace_id", "operation_id", "plan_digest", "source_key", "source_fence")


def record_id(value):
    return "sppr1:bootstrap:" + digest({key: value[key] for key in IDENTITY})


def validate(value):
    checked = datetime.fromisoformat(value["checked_at"])
    expiry = datetime.fromisoformat(value["expires_at"])
    if (
        value.get("version") != 1
        or value.get("evidence_kind") != "bootstrap-journal-barrier-v1"
        or value.get("record_id") != record_id(value)
        or checked.tzinfo is None
        or expiry.tzinfo is None
        or not checked <= datetime.now(UTC) < expiry <= checked + timedelta(hours=1)
        or value.get("source_revision") != SOURCE_REVISION
        or value.get("source_hashes") != SOURCE_HASHES
        or value.get("source_pod_uid") != value.get("workload_binding")
        or value.get("source_image", "").rsplit("@", 1)[-1] != SOURCE_IMAGE_DIGEST
        or type(value.get("source_fence")) is not int
        or not 1 <= value["source_fence"] <= 32
        or not re.fullmatch(r"[^\s]+@sha256:[a-f0-9]{64}", value.get("source_image", ""))
        or any(
            not value.get(key)
            for key in (
                "source_principal",
                "source_acquired_at",
                "source_pod_name",
                "source_pod_uid",
                "workload_binding",
                "source_audit",
                "installation_id",
                "credential_id",
                "account_id",
                "region",
                "adp_org_id",
                "policy_sha256",
            )
        )
        or "attempt_extension" in value
    ):
        raise ValueError("bootstrap source boundary is unavailable or expired")
    return value
