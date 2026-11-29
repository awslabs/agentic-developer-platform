"""Explicit owner selection for Task-owned alarm setup and one verification run."""

from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import HTTPException
from l5_services.api.devops_access import ResourceSelectionInput
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from src.l5_devops_alarm_operations import CreateAlarm


class AlarmDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    metric: Literal["Errors", "Throttles", "CPUUtilization", "MemoryUtilization"]
    threshold: float = Field(ge=0, le=100000)
    period_seconds: int = Field(ge=60, le=3600, multiple_of=60)
    evaluation_periods: int = Field(ge=1, le=10)


class SetupExecutionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["configure_and_test", "configure_access"]
    expires_at: AwareDatetime
    alarm_definition: AlarmDefinition | None = None
    resource_access: ResourceSelectionInput | None = None


async def prepare_execution(backend, product_id, project_id, capability, request, evidence):
    """The authenticated owner opts in here; model output cannot create consent."""
    from src.auth.l5_owner_delegation import _owner
    from src.l5_backend_devops import DevopsService

    if capability != "investigation":
        raise HTTPException(422, detail={"code": "setup_execution_capability_unsupported"})
    if not datetime.now(UTC) + timedelta(minutes=5) < request.expires_at <= datetime.now(UTC) + timedelta(days=1):
        raise HTTPException(422, detail={"code": "setup_execution_expiry_invalid"})
    configuration, version = await _owner(backend, product_id, project_id, "devops")
    service = DevopsService(backend)
    binding = await service.binding(configuration, version, allow_blocked=request.mode == "configure_access")
    if request.mode == "configure_access":
        from src.l5_setup_access_execution import prepare_access

        return await prepare_access(backend, configuration, version, binding, request, evidence)
    if request.resource_access is not None:
        raise HTTPException(422, detail={"code": "setup_access_requires_separate_mode"})
    manual = [t for t in version.settings["devops"]["trigger_policies"] if t.get("kind") == "manual" and t.get("capability") == "investigation"]
    targets = [e for e in evidence if e["kind"] == "investigation_target"]
    if (
        version.settings.get("enabled") is not True
        or len(manual) != 1
        or len(manual[0]["resource_refs"]) != 1
        or not any(t["value"].get("resource_arn") == manual[0]["resource_refs"][0]["record_id"] for t in targets)
    ):
        raise HTTPException(409, detail={"code": "verified_investigation_workload_required"})
    if manual[0].get("paused") or manual[0].get("enabled") is not True:
        raise HTTPException(409, detail={"code": "investigation_paused"})
    if request.alarm_definition:
        CreateAlarm(configuration_revision=version.revision, **request.alarm_definition.model_dump())
    from src.auth.l5_owner_delegation import _query
    from src.shared.models.vault import CredentialServiceDelegation

    grants = (
        await backend.db.scalars(
            _query(backend, product_id, project_id, "devops").where(
                CredentialServiceDelegation.revoked_at.is_(None),
                CredentialServiceDelegation.expires_at > datetime.now(UTC),
                CredentialServiceDelegation.operation_id.is_(None),
            )
        )
    ).all()
    grants = [g for g in grants if (g.execution_scope or {}).get("purpose") != "devops_native_ui"]
    if len(grants) > 1:
        raise HTTPException(409, detail={"code": "setup_delegation_conflict"})
    return {
        **({"replace_delegation": {"id": grants[0].id, "revision": grants[0].revision}} if grants else {}),
        **request.model_dump(mode="json", exclude_none=True),
        "configuration_id": configuration.configuration_id,
        "configuration_revision": version.revision,
        "configuration_hash": version.hash,
        "binding_id": binding.binding_id,
        "binding_generation": binding.generation,
        "resource_arn": manual[0]["resource_refs"][0]["record_id"],
    }
