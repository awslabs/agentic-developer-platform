"""Read-only Product/DevOps evidence for the ordinary setup Task host."""

from copy import deepcopy

from fastapi import HTTPException

from src.l5_backend_devops import DevopsService


def candidates(binding_id, items, saved):
    """Keep workload/log pairings together; never infer a match from an account."""
    result = []
    if saved:
        result.append(
            {
                "id": "saved_workload",
                "kind": "investigation_target",
                "origin": "saved_setup_requires_verification",
                "value": {"binding_id": binding_id, **saved},
            }
        )
    for workload in items:
        if workload.get("kind") not in {"ecs", "lambda"} or not workload.get("workload"):
            continue
        logs = [item for item in items if item.get("kind") == "logs" and item.get("workload") == workload["workload"]]
        if len(logs) != 1:
            continue
        log_arn = logs[0]["arn"]
        value = {
            "binding_id": binding_id,
            "workload_kind": workload["kind"],
            "resource_arn": workload["arn"],
            "telemetry_arn": log_arn if log_arn.endswith(":*") else log_arn + ":*",
            "reader_mode": "managed",
        }
        if any(all(item["value"].get(key) == value[key] for key in ("resource_arn", "telemetry_arn")) for item in result):
            continue
        result.append({"id": "workload_" + str(len(result)), "kind": "investigation_target", "origin": "product_aws_tags", "value": value})
    if len(result) > 25:
        raise HTTPException(409, detail={"code": "setup_workload_options_incomplete"})
    return result


async def incident_evidence(backend, product_id, project_id, environment, *, access_profile=None):
    service = DevopsService(backend)
    configuration, version = await service.current(product_id, project_id)
    binding = await service.binding(configuration, version, allow_blocked=True)
    binding_id = binding.binding_id
    identity = deepcopy(binding.provider_identity)
    if (
        environment.credential_id != binding.connection_ref["record_id"]
        or environment.namespace != identity["account_id"]
        or environment.native_id != identity["region"]
    ):
        raise HTTPException(409, detail={"code": "setup_environment_differs_from_devops_binding"})
    fence = deepcopy((version.hash, binding.generation, binding.connection_ref, binding.provider_identity))
    resource = next((item.get("observation", {}) for item in binding.readiness or [] if item.get("kind") == "resource_access"), {})
    # Previously saved settings are useful input, not fresh access verification.
    saved = None
    if resource.get("resource_arn") and resource.get("telemetry_arn") and resource.get("role_arn"):
        selection = resource.get("resource_selection") or {}
        managed = selection.get("manage_role") is True
        kind = selection.get("workload_kind") or ("lambda" if ":lambda:" in resource["resource_arn"] else "ecs")
        saved = {
            "workload_kind": kind,
            "resource_arn": resource["resource_arn"],
            "telemetry_arn": resource["telemetry_arn"],
            "reader_mode": "managed" if managed else "existing",
            **({} if managed else {"role_arn": resource["role_arn"]}),
        }
    discovery = await backend.devops_workload_options(product_id, project_id, binding_id)
    backend.db.expire_all()
    latest, latest_version = await service.current(product_id, project_id)
    current = await service.binding(latest, latest_version, binding_id, allow_blocked=True)
    if fence != (latest_version.hash, current.generation, current.connection_ref, current.provider_identity):
        raise HTTPException(412, detail={"code": "setup_configuration_changed"})
    targets = candidates(current.binding_id, discovery["items"], saved)
    if access_profile is not None:
        for item in targets:
            item["value"]["access_profile"] = access_profile
            if access_profile == "diagnostics":
                # Proposed access is not proof that the existing reader has it.
                item["value"]["reader_mode"] = "managed"
                item["value"].pop("role_arn", None)
                item["origin"] = "selected_diagnostic_access_requires_verification"
    return [
        {
            "id": "incident_setup",
            "kind": "devops_setup",
            "value": {
                "configuration_hash": fence[0],
                "binding_id": current.binding_id,
                "binding_generation": current.generation,
                "enabled": latest_version.settings["enabled"],
                "region": identity["region"],
                "account_id": identity["account_id"],
                "native_space_id": current.native_resource_ref["record_id"],
                "supported_entry": "investigation",
                "workload_count": len(discovery["items"]),
                "activation_requires": ["current_resource_verification", "current_execution_consent"],
                "automatic_incident_routing": "select_verified_alarms_then_enable",
            },
        },
        *targets,
    ]
