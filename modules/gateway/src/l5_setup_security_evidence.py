"""Read existing Security setup through the same Product API backend as the UI."""

from copy import deepcopy

from fastapi import HTTPException
from l5_services.setup_autofill import digest

from src.products.gitlab_snapshots import connection_id as source_connection_id


async def security_evidence(backend, product_id, project_id, selection, resolved, capability):
    choices = await backend.options(product_id, project_id, "security")
    if capability not in choices["capabilities"]:
        raise HTTPException(409, detail={"code": "security_capability_not_selected"})
    environment, _ = resolved[selection.environment_binding_id]
    references = [ref for ref in choices["connections"] if ref["record_id"] == environment.credential_id]
    if len(references) != 1 or environment.native_id not in choices["regions"]:
        raise HTTPException(409, detail={"code": "security_setup_target_unavailable"})
    target = references[0]
    result = [
        {
            "id": "security_target",
            "kind": "security_target",
            "value": {
                "connection_id": target["record_id"],
                "reference": deepcopy(target),
                "account_id": environment.namespace,
                "region": environment.native_id,
            },
        }
    ]
    repository = resolved.get(selection.repository_binding_id)
    for ref in choices["sources"]:
        if ref["record_type"] == "document" and capability == "threat_model":
            repo_id = None
        elif ref["record_type"] == "repository_commit" and capability != "threat_model" and repository:
            binding, _ = repository
            if ref["record_id"] != binding.native_id or ref["source_connection_id"] != source_connection_id(binding):
                continue
            repo_id = binding.id
        else:
            continue
        identity = "security_source:" + digest(ref)[:32]
        result.append(
            {
                "id": identity,
                "kind": "security_source",
                "value": {
                    "source_id": identity,
                    "reference": deepcopy(ref),
                    "repository_binding_id": repo_id,
                    **({"branch_selection_supported": binding.provider == "github"} if repo_id else {}),
                },
            }
        )
    if len(result) > 25:
        raise HTTPException(409, detail={"code": "security_setup_sources_incomplete"})
    try:
        _, version = await backend.current(product_id, project_id, "security")
    except HTTPException as error:
        if error.status_code != 404:
            raise
        result.append(
            {
                "id": "security_setup",
                "kind": "security_setup",
                "value": {
                    "configured": False,
                    "provider_contacted": False,
                    "gaps": choices["unavailable_reasons"],
                },
            }
        )
        return result
    settings = version.settings
    same_target = settings.get("connection_ref") == target and settings.get("region") == environment.native_id
    result.append(
        {
            "id": "security_setup",
            "kind": "security_setup",
            "value": {
                "configured": True,
                "configuration_revision": version.revision,
                "configuration_hash": version.hash,
                "same_target": same_target,
                "provider_contacted": False,
                "enabled": settings.get("enabled", False),
                "gaps": choices["unavailable_reasons"],
                "note": "Saved configuration is not fresh native readiness. Use the existing workspace verification before running.",
            },
        }
    )
    continuum = settings.get("continuum")
    if capability == "vulnerability_remediation" and same_target and continuum:
        ref = continuum["integration_ref"]
        if (ref["tenant_id"], ref["project_id"], ref["source_connection_id"]) == (
            target["tenant_id"],
            target["project_id"],
            target["source_connection_id"],
        ):
            result.append(
                {
                    "id": "continuum_integration",
                    "kind": "continuum_integration",
                    "value": {
                        "integration_id": ref["record_id"],
                        "integration_created_at": ref["record_revision"],
                        "source_bucket": continuum["source_bucket"],
                        "reference": deepcopy(ref),
                        "origin": "saved_configuration_requires_verification",
                    },
                }
            )
    return result


async def inspect_security(scope):
    from src.l5_integration import GatewayConfigurationBackend
    from src.l5_setup_autofill import Selection

    context = scope.context
    backend = GatewayConfigurationBackend(scope.db, scope.backend.actor)
    observed = await security_evidence(
        backend, context["product_id"], context["project_id"], Selection.model_validate(context["selection"]), scope.resolved, context["capability"]
    )
    original = [e for e in context["evidence"] if e["kind"] in {"security_target", "security_source", "security_setup", "continuum_integration"}]
    if observed != original:
        raise HTTPException(412, detail={"code": "setup_security_configuration_changed"})
    return observed
