"""Shared setup identities and atomic DevOps lifecycle registration."""

from dataclasses import asdict
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select

from l5_services.adapters.devops.spaces import SpaceSelection
from l5_services.models.devops_space import DevopsSpaceIntent


def setup_binding_id(intent):
    return str(uuid5(NAMESPACE_URL, f"l5:devops:{intent.tenant_id}:{intent.operation_id}"))


def setup_selection(intent, verified):
    return SpaceSelection(intent.tenant_id, intent.product_id, intent.project_id,
                          verified.get("binding_id") or intent.request.get("binding_id") or setup_binding_id(intent),
                          verified["account_id"], verified["region"])


async def record_setup(session, intent, binding, native):
    selection = setup_selection(intent, {**binding.provider_identity, "binding_id": binding.binding_id})
    observation = native["prevention_observation"]
    if (observation.get("scope_fingerprint") != selection.fingerprint()
            or observation.get("configuration_revision") != intent.request["configuration_revision"]
            or observation.get("native_space_id") != binding.native_resource_ref["record_id"]):
        raise ValueError("DevOps setup observation scope changed")
    if intent.request.get("action") == "check" and binding.creation_receipt:
        receipt = await session.get(DevopsSpaceIntent, (intent.tenant_id, binding.creation_receipt["operation_id"]))
        if receipt is None:
            raise ValueError("DevOps original setup receipt unavailable")
    else:
        receipt = (await session.scalars(select(DevopsSpaceIntent).where(
            DevopsSpaceIntent.tenant_id == intent.tenant_id,
            DevopsSpaceIntent.selection["binding_id"].as_string() == binding.binding_id,
            DevopsSpaceIntent.configuration_revision == intent.request["configuration_revision"],
        ))).one_or_none()
    if receipt is None:
        receipt = DevopsSpaceIntent(tenant_id=intent.tenant_id, operation_id=intent.operation_id,
                                   selection=asdict(selection), configuration_revision=intent.request["configuration_revision"],
                                   intent_hash=intent.intent_hash, state="succeeded", native_space_id=binding.native_resource_ref["record_id"],
                                   ownership=binding.ownership, scope_fingerprint=selection.fingerprint(),
                                   prevention_policy={"enabled": False}, prevention_observation=native["prevention_observation"])
        session.add(receipt)
    elif (receipt.selection != asdict(selection)
          or receipt.native_space_id != binding.native_resource_ref["record_id"]):
        raise ValueError("DevOps setup receipt changed")
    else:
        receipt.scope_fingerprint = selection.fingerprint()
        receipt.prevention_observation = observation
