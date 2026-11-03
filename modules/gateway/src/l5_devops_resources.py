"""Authentic workload references retained by scoped resource verification."""

from datetime import UTC, datetime

from fastapi import HTTPException
from l5_services.devops.access_policy import PolicyUnavailable, access_policy_document
from l5_services.devops.resource_scope import policy_digest
from l5_services.devops.setup import original_setup
from l5_services.models.binding import Binding
from l5_services.models.configuration import Configuration, ConfigurationVersion
from sqlalchemy import select


def workload_refs(document):
    observed = document["resource_observation"]
    resource = observed["resource_selection"]
    if resource["workload_kind"] != "lambda" or observed.get("observations", {}).get("functions") != 1:
        raise PolicyUnavailable("resource_readback_unverified")
    if observed.get("association_readback") != {
        "associationId": observed.get("association_id"),
        "agentSpaceId": document["native_space_id"],
        "serviceId": "aws",
        "status": "valid",
        "configuration": {"aws": {"accountId": resource["account_id"], "accountType": "monitor", "assumableRoleArn": resource["role_arn"]}},
    }:
        raise PolicyUnavailable("association_readback_unverified")
    revision = policy_digest(observed)
    base = {**resource["connection_ref"], "record_revision": revision}
    return {
        "resource_refs": [{**base, "record_type": "resource", "record_id": resource["resource_arn"]}],
        "telemetry_refs": [{**base, "record_type": "telemetry", "record_id": resource["telemetry_arn"]}],
    }


async def resource_options(db, *, tenant_id, project_id, owner_id, settings, binding_id=None):
    """Only exact readbacks under this owner's unchanged Product environment."""
    from src.auth.l5_devops_resource_scope import current_resource_environment

    if not await current_resource_environment(db, tenant_id=tenant_id, project_id=project_id, settings=settings):
        return []
    selected = settings.get("devops") or {}
    rows = (
        await db.execute(
            select(Binding, Configuration)
            .join(Configuration, (Configuration.tenant_id == Binding.tenant_id) & (Configuration.configuration_id == Binding.configuration_id))
            .where(
                Binding.tenant_id == tenant_id,
                Binding.project_id == project_id,
                Binding.service_id == "devops",
                Configuration.owner_id == owner_id,
                Binding.binding_id == binding_id if binding_id is not None else True,
            )
        )
    ).all()
    result = []
    for binding, config in rows:
        if (
            binding.connection_ref != selected.get("hosting_connection_ref")
            or (binding.provider_identity or {}).get("region") != selected.get("region")
            or config.handoff_state != "linked"
        ):
            continue
        try:
            receipt = await original_setup(
                db, binding, configuration=config, settings=settings, require_setup_consent=binding.ownership == "customer_linked"
            )
        except (ValueError, TypeError, KeyError):
            continue
        original = await db.get(ConfigurationVersion, (tenant_id, config.configuration_id, receipt.configuration_revision))
        if original is None:
            continue

        # Resources can be added after their readback; environment authority cannot.
        def environments(value):
            return [
                (account.get("account_id"), [env.get("environment_ref") for env in account.get("environments", [])])
                for account in (value.get("devops") or {}).get("accounts", [])
            ]

        if environments(settings) != environments(original.settings):
            continue
        try:
            policy = access_policy_document(binding, receipt, now=datetime.now(UTC))
            refs = workload_refs(policy["document"])
        except PolicyUnavailable:
            continue
        resource = policy["document"]["resource_observation"]["resource_selection"]
        if (
            resource["connection_ref"] != {**binding.connection_ref, "record_type": "credential"}
            or resource["setup_role_arn"] != binding.provider_identity.get("role_arn")
            or resource["account_id"] != binding.provider_identity.get("account_id")
        ):
            continue
        result.append({"binding_id": binding.binding_id, "native_readiness": policy["native_readiness"], **refs})
    return result


async def require_workload_refs(db, *, tenant_id, project_id, owner_id, settings, binding_id=None):
    selected = settings.get("devops") or {}
    from l5_services.devops_configuration import _references

    requested = [ref for ref in _references(selected) if ref.get("record_type") in {"resource", "telemetry"}]
    if not requested:
        return []
    options = await resource_options(db, tenant_id=tenant_id, project_id=project_id, owner_id=owner_id, settings=settings, binding_id=binding_id)
    allowed = [ref for option in options for ref in option["resource_refs"] + option["telemetry_refs"]]
    if any(ref not in allowed for ref in requested):
        raise HTTPException(
            409,
            detail={
                "code": "resource_readback_changed",
                "message": "Verify the selected Lambda and log group again, then select the references returned by this binding.",
            },
        )
    return allowed
