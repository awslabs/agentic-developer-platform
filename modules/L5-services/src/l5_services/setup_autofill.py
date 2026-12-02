"""Typed, inert service setup drafts. These values never authorize native work."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .security_setup_autofill import (
    SECURITY_CAPABILITIES,
    SECURITY_FIELDS,
    validate_security_values,
)

DEVOPS_CAPABILITIES = ("investigation", "release_readiness", "release_verification")
CAPABILITIES = (*DEVOPS_CAPABILITIES, *SECURITY_CAPABILITIES)
SCHEMA_VERSION = "l5.setup-autofill.v1"
PERSONA = "agent-task-gpt-l5-service-setup"
SETUP_PERSONAS = frozenset({PERSONA, "agent-task-l5-setup"})


def service_for(capability):
    return "security" if capability in SECURITY_CAPABILITIES else "devops"

class SetupValues(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    connection_id: str | None = Field(default=None, min_length=1, max_length=255)
    region: str | None = Field(default=None, min_length=1, max_length=32)
    source_id: str | None = Field(default=None, min_length=1, max_length=128)
    integration_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    integration_created_at: str | None = Field(default=None, min_length=1, max_length=128)
    source_bucket: str | None = Field(default=None, min_length=3, max_length=63, pattern=r"^[a-z0-9][a-z0-9.-]+[a-z0-9]$")
    binding_id: str | None = Field(default=None, min_length=1, max_length=36)
    workload_kind: Literal["lambda", "ecs"] | None = None
    resource_arn: str | None = Field(default=None, min_length=1, max_length=2048)
    telemetry_arn: str | None = Field(default=None, min_length=1, max_length=2048)
    reader_mode: Literal["managed", "existing"] | None = None
    access_profile: Literal["workload", "diagnostics"] | None = None
    role_arn: str | None = Field(default=None, min_length=1, max_length=2048)
    alarm_arns: list[Annotated[str, Field(min_length=1, max_length=2048)]] | None = Field(default=None, max_length=10)
    investigation_guidance: str | None = Field(default=None, min_length=1, max_length=2000)
    branch: str | None = Field(default=None, min_length=1, max_length=255)
    base_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{40}$")
    head_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{40}$")
    pipeline: str | None = Field(default=None, min_length=1, max_length=512)
    deployment_target: str | None = Field(default=None, min_length=1, max_length=1024)
    target_url: str | None = Field(default=None, min_length=1, max_length=2048)
    test_profile_id: str | None = Field(default=None, min_length=1, max_length=512)
    test_profile_version: str | None = Field(default=None, min_length=1, max_length=128)
    credential_reference: str | None = Field(default=None, min_length=1, max_length=512)
    scenario_paths: list[str] | None = Field(default=None, max_length=20)

    @model_validator(mode="after")
    def safe_values(self):
        from urllib.parse import urlsplit

        if self.target_url:
            parsed = urlsplit(self.target_url)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.fragment
            ):
                raise ValueError(
                    "Target must be an HTTPS URL without credentials or a fragment"
                )
        for path in self.scenario_paths or []:
            if (
                not path
                or len(path) > 512
                or path.startswith("/")
                or ".." in path.split("/")
            ):
                raise ValueError("Scenarios must be repository-relative file paths")
        return self


FIELDS = {
    **SECURITY_FIELDS,
    "investigation": (
        "binding_id", "workload_kind", "resource_arn", "telemetry_arn", "reader_mode", "role_arn", "access_profile",
        "alarm_arns", "investigation_guidance",
    ),
    "release_readiness": (
        "branch",
        "base_revision",
        "head_revision",
        "pipeline",
        "deployment_target",
    ),
    "release_verification": (
        "branch",
        "head_revision",
        "deployment_target",
        "target_url",
        "test_profile_id",
        "test_profile_version",
        "credential_reference",
        "scenario_paths",
    ),
}
RUNTIME_GAPS = {
    **{capability: ["security_configuration_and_binding_verification_required"] for capability in SECURITY_CAPABILITIES},
    "investigation": ["resource_verification_and_execution_consent_required"],
    "release_readiness": ["release_readiness_provider_contract_unqualified"],
    "release_verification": [
        "verification_executor_unavailable",
        "test_profile_schema_unqualified",
        "deployment_evidence_producer_required",
    ],
}


def values_for(capability: str, values: dict) -> dict:
    if capability not in CAPABILITIES:
        raise ValueError("Unsupported setup capability")
    result = SetupValues.model_validate(values).model_dump(exclude_none=True)
    if set(result) - set(FIELDS[capability]):
        raise ValueError("Field belongs to another service capability")
    if result.get("base_revision") and result.get("base_revision") == result.get(
        "head_revision"
    ):
        raise ValueError("Base and head revisions must differ")
    return result


def digest(value) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


def task_request(context: dict, instructions: str) -> dict:
    """The ordinary Task API admits this request using the caller's own policy."""
    return {
        "schema_version": "1.0",
        "persona": PERSONA,
        "product_id": context["product_id"],
        "project_id": context["project_id"],
        "instructions": instructions
        or "Fill missing setup values from the selected Product evidence for the selected capability.",
        "inputs": {"l5_setup": context},
        "external_reference": "l5-setup:" + context["context_id"],
        "acceptance_criteria": [
            "Return setup-autofill.json with typed values and evidence references for the selected capability.",
            "Keep unsupported or unknown values missing; field population does not establish native readiness.",
            ("Install and verify only the prepared workload reader and diagnostic access; close its setup consent. Start no investigation."
             if context.get("execution", {}).get("mode") == "configure_access" else
             "Validate and apply the authorized setup through the Task setup tools, then verify one controlled alarm investigation and its retained result."
             if context.get("execution") else "Populate fields only. Do not save configuration or launch provider work."),
        ],
    }


class AutofillDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal["l5.setup-autofill.v1"]
    context_id: str = Field(min_length=1, max_length=64)
    capability: Literal["investigation", "release_readiness", "release_verification", "threat_model", "code_review", "vulnerability_remediation"]
    values: SetupValues
    sources: dict[str, str]
    notes: list[Annotated[str, Field(max_length=1000)]] = Field(max_length=20)


def validate_document(document: dict, context: dict) -> dict:
    parsed = AutofillDocument.model_validate(document)
    if (
        parsed.context_id != context["context_id"]
        or parsed.capability != context["capability"]
    ):
        raise ValueError("Autofill result belongs to a different setup selection")
    values = values_for(parsed.capability, parsed.values.model_dump(exclude_none=True))
    evidence = {item["id"] for item in context["evidence"]}
    if set(parsed.sources) != set(values) or any(
        source not in evidence for source in parsed.sources.values()
    ):
        raise ValueError("Autofill values must cite the supplied setup evidence")
    if parsed.capability in SECURITY_CAPABILITIES:
        validate_security_values(values, parsed.sources, context)
    if parsed.capability == "investigation" and values:
        required = {"binding_id", "workload_kind", "resource_arn", "telemetry_arn", "reader_mode"}
        if values.get("reader_mode") == "existing":
            required.add("role_arn")
        if not required.issubset(values) or not any(
            item.get("kind") == "investigation_target"
            and all(item.get("value", {}).get(key) == value and parsed.sources[key] == item["id"]
                    for key, value in values.items() if key not in {"alarm_arns", "investigation_guidance"})
            for item in context["evidence"]
        ):
            raise ValueError("Investigation values must match one complete evidenced workload and its logs")
        if "alarm_arns" in values and (len(values["alarm_arns"]) != len(set(values["alarm_arns"])) or not any(
            item.get("kind") == "workload_alarms" and parsed.sources["alarm_arns"] == item["id"]
            and item.get("value", {}).get("resource_arn") == values["resource_arn"]
            and item.get("value", {}).get("complete") is True
            and set(values["alarm_arns"]) <= {a["alarm_arn"] for a in item["value"].get("alarms", [])}
            for item in context["evidence"]
        )):
            raise ValueError("Alarm selection must match a complete read of the selected workload's alarms")
    repository = next(
        (
            item.get("value", {})
            for item in context["evidence"]
            if item.get("id") == "repository" and item.get("kind") == "repository"
        ),
        {},
    )
    if any(
        field in values and values[field] != repository.get(field)
        for field in ("branch", "head_revision")
    ):
        raise ValueError(
            "Autofill branch and candidate must match the selected repository evidence"
        )
    base = values.get("base_revision")
    if (
        base
        and base != context.get("current_values", {}).get("base_revision")
        and not any(
            item.get("kind") == "deployment"
            and item.get("value", {}).get("base_revision") == base
            for item in context["evidence"]
        )
    ):
        raise ValueError(
            "The comparison base requires explicit user or deployment evidence"
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "context_id": parsed.context_id,
        "capability": parsed.capability,
        "values": values,
        "sources": parsed.sources,
        "notes": parsed.notes,
    }
