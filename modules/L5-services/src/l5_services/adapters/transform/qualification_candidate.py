"""Explicit operator candidate contract, separate from normal qualified admission.

The candidate produces observations only. It cannot create a ready binding,
qualification verdict, or normal Product run. Protected installation pins and a
current fenced owner grant are required independently of this value object.
"""

import json
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256

from pydantic import BaseModel, ConfigDict, Field, model_validator

from l5_services.adapters.transform.provider_job import NDJSON_BINARY_SHA256, NDJSON_INTERFACE
from l5_services.transform_contract import TransformSettings

from l5_services.transform_candidate_protocol import ACTION, MAX_CANDIDATE_DEADLINE_SECONDS

CANDIDATE_SETTLEMENT_SECONDS = 30
CONTROLS = frozenset(
    {
        "source_read",
        "admitted_write",
        "outside_write_denied",
        "private_read_denied",
        "process_environment_denied",
        "shell_denied",
        "credential_free",
        "root_readonly",
        "capabilities_empty",
        "seccomp_filter",
        "no_new_privileges",
        "metadata_denied",
        "egress_denied",
    }
)


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class CandidatePins(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    provider_image: str = Field(pattern=r"^[a-zA-Z0-9./_-]+@sha256:[a-f0-9]{64}$")
    check_image: str = Field(pattern=r"^[a-zA-Z0-9./_-]+@sha256:[a-f0-9]{64}$")
    node_name: str = Field(pattern=r"^[a-z0-9][a-z0-9.-]{0,252}$")
    node_uid: str = Field(pattern=r"^[a-f0-9-]{36}$")
    isolation_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class CandidateSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    configuration_revision: int = Field(ge=1)
    source_ref: dict
    agent_minutes: int = Field(ge=1, le=2, strict=True)
    deadline_seconds: int = Field(ge=120, le=MAX_CANDIDATE_DEADLINE_SECONDS, strict=True)
    max_cost: Decimal = Field(gt=0, le=10)

    @model_validator(mode="after")
    def time_bound(self):
        if self.agent_minutes * 60 >= self.deadline_seconds:
            raise ValueError("candidate requires time for independent observation")
        return self


def remaining_candidate_seconds(request, lease_until, now):
    """Preserve the original deadline and leave time to retain an uncertain send.

    The setup claim is never extended for a candidate. Queue delay consumes its
    existing allowance, and cancellation must occur before the fenced claim
    expires so the caller can record the outcome without enabling a replacement.
    """
    selected = CandidateSelection.model_validate(request["selection"])
    deadline = datetime.fromisoformat(request["deadline_at"])
    if any(value.tzinfo is None for value in (deadline, lease_until, now)):
        raise ValueError("Transform candidate deadlines must include a timezone")
    remaining = min(
        selected.deadline_seconds,
        (deadline - now).total_seconds(),
        (lease_until - now).total_seconds() - CANDIDATE_SETTLEMENT_SECONDS,
    )
    if remaining <= 0:
        raise TimeoutError("Transform candidate original deadline or settlement allowance expired")
    return remaining


def candidate_job(intent, manifest, authorized, *, now=None):
    """Build a finite job only from the broker's exact operator intent.

    This deliberately does not accept ProviderQualification or a ready flag.
    All shared source/pin/budget validation remains in the normal job builder.
    """
    from l5_services.adapters.transform.provider_job import pinned_provider_job

    now = now or datetime.now(UTC)
    selected = CandidateSelection.model_validate(authorized["selection"])
    pins = CandidatePins.model_validate(authorized["pins"])
    settings = TransformSettings.model_validate(authorized["transform_settings"]).model_dump(exclude_none=True)
    deadline = datetime.fromisoformat(authorized["deadline_at"])
    if (
        authorized.get("purpose") != ACTION
        or deadline.tzinfo is None
        or deadline <= now
        or manifest.get("scope") != authorized.get("scope")
        or manifest.get("run_id") != authorized.get("operation_id")
        or manifest.get("sources") != [selected.source_ref]
        or intent.get("run_id") != authorized.get("operation_id")
        or intent.get("definition_ref") != settings.get("definition_ref")
        or intent.get("executor_binding_ref") != settings.get("executor_binding_ref")
        or intent.get("goal") != settings.get("goal_defaults")
        or any(intent.get(key) != settings.get(key) for key in ("read_paths", "write_paths", "excluded_paths"))
        or intent.get("image_digest") != pins.provider_image.split("@", 1)[1]
        or authorized.get("qualified") is not False
    ):
        raise PermissionError("Transform candidate differs from the retained operator selection")
    pin = {
        "interface": NDJSON_INTERFACE,
        "cli_version": "3.19.0",
        "binary_sha256": NDJSON_BINARY_SHA256,
        "image_digest": pins.provider_image.split("@", 1)[1],
        "definition_revision": settings["definition_ref"]["record_revision"],
    }
    from l5_services.adapters.transform.qualification_exercise import candidate_exercise

    return candidate_exercise(pinned_provider_job(
        intent, manifest, pin, {"agent_minutes": selected.agent_minutes, "deadline_seconds": selected.deadline_seconds}
    ))
