"""Owned activation, managed-node and secret dependencies survive worker loss."""

import asyncio
import hashlib
import re

from harness_jobs.execution_plan import admitted_steps, step_key
from harness_jobs.identity import OperationRefused
from harness_jobs.inventory import (
    AllocationResource,
    ResourceObservation,
    ResourcePresence,
)
from harness_jobs.store import _record

from .hybrid_secret_contract import parameter_name
from .node_command import ssm_client
from .node_command_inventory import authorize, terminated
from .node_command_plan import digest


async def rows(provider, operation):
    lease = operation.grant.lease
    source = operation.request.parameters.get(
        "controller_source_operation_id", lease.operation_id
    )
    allocation = operation.request.parameters["allocation_id"]
    async with provider.domain_pool.acquire() as connection:
        found = await connection.fetch(
            "SELECT * FROM controller_hybrid_activations WHERE operation_id=$1 AND org_id=$2 "
            "AND workspace_id=$3 AND allocation_id=$4 ORDER BY reference LIMIT 17",
            source,
            lease.org_id,
            lease.workspace_id,
            allocation,
        )
    if not found:
        return []
    if len(found) > 16:
        raise OperationRefused("original hybrid activation inventory exceeds bound")
    async with provider.execution_pool.acquire() as connection:
        original = await connection.fetchrow(
            "SELECT * FROM harness_operations WHERE operation_id=$1", source
        )
        intents = await connection.fetch(
            "SELECT * FROM harness_provider_call_intent WHERE operation_id=$1 AND org_id=$2 "
            "AND workspace_id=$3 AND operation_kind='run-node-bootstrap'",
            source,
            lease.org_id,
            lease.workspace_id,
        )
    if (
        original is None
        or original["org_id"] != lease.org_id
        or original["workspace_id"] != lease.workspace_id
    ):
        raise OperationRefused("original hybrid source operation unavailable")
    record = _record(original)
    if record.admitted_request().parameters.get("allocation_id") != allocation:
        raise OperationRefused("original hybrid allocation differs")
    expected = {step_key(record, step): step for step in admitted_steps(record)}
    by_key = {intent["idempotency_key"]: intent for intent in intents}
    for row in found:
        fields = [
            lease.org_id,
            lease.workspace_id,
            source,
            allocation,
            row["instance_id"],
        ]
        step = expected.get(row["step_key"])
        intent = by_key.get(row["step_key"])
        if (
            row["plan_digest"] != original["plan_digest"]
            or row["reference"] != "superplane-hybrid-activation:" + digest(fields)
            or row["secret_ref"] != parameter_name(*fields)
            or intent is None
            or step is None
            or step.provider != "aws"
            or step.operation_kind != "run-node-bootstrap"
            or (intent["provider"], intent["operation_kind"], intent["target"])
            != (step.provider, step.operation_kind, step.target)
            or intent["allocation_id"] != allocation
        ):
            raise OperationRefused("original hybrid activation provenance differs")
    return found


async def discover(provider, operation):
    return {
        row["reference"]: AllocationResource(
            row["reference"],
            "aws",
            row["reference"],
            "hybrid_activation",
            frozenset({row["step_key"]}),
        )
        for row in await rows(provider, operation)
    }


async def inventory(provider, operation, plan, row, callback):
    if (
        row["cluster_region"] != plan.cluster_region
        or row["account_id"] != plan.data["provider_account_id"]
        or plan.join_path(row["region"]) != "hybrid"
    ):
        raise OperationRefused("original hybrid target differs")
    await callback()
    session, _ = await provider.session_for(operation, plan)
    ssm = ssm_client(session, row["cluster_region"])
    tags = {
        "superplane-org": row["org_id"],
        "superplane-workspace": row["workspace_id"],
        "superplane-operation": row["operation_id"],
        "superplane-allocation": row["allocation_id"],
        "superplane-instance": row["instance_id"],
    }
    name = "sp-" + row["reference"].split(":", 1)[1][:32]

    async def read(method, **kwargs):
        await callback()
        result = await asyncio.to_thread(method, **kwargs)
        await callback()
        return result

    response = await read(
        ssm.describe_activations,
        Filters=[{"FilterKey": "DefaultInstanceName", "FilterValues": [name]}],
        MaxResults=5,
    )
    activations = response.get("ActivationList")
    if (
        response.get("NextToken")
        or not isinstance(activations, list)
        or len(activations) > 1
    ):
        raise OperationRefused("original hybrid activation inventory ambiguous")
    activation_id = row["activation_id"]
    if activations:
        activation = activations[0]
        actual_tags = activation.get("Tags", [])
        if (
            activation.get("DefaultInstanceName") != name
            or activation.get("IamRole")
            != plan.node_bootstrap["hybrid"]["role_arn"].rsplit("/", 1)[-1]
            or activation.get("RegistrationLimit") != 1
            or len(actual_tags) != len(tags)
            or {item.get("Key"): item.get("Value") for item in actual_tags} != tags
            or not re.fullmatch(r"[a-f0-9-]{36}", activation.get("ActivationId", ""))
            or (
                activation_id is not None
                and activation["ActivationId"] != activation_id
            )
        ):
            raise OperationRefused("original hybrid activation ownership differs")
        activation_id = activation["ActivationId"]
    managed = []
    if activation_id:
        response = await read(
            ssm.describe_instance_information,
            Filters=[{"Key": "ActivationIds", "Values": [activation_id]}],
            MaxResults=5,
        )
        managed = response.get("InstanceInformationList")
        if (
            response.get("NextToken")
            or not isinstance(managed, list)
            or len(managed) > 1
            or any(
                item.get("ActivationId") != activation_id
                or item.get("ResourceType") != "ManagedInstance"
                or not re.fullmatch(
                    r"mi-[a-f0-9]{10}(?:[a-f0-9]{7})?", item.get("InstanceId", "")
                )
                for item in managed
            )
        ):
            raise OperationRefused("original hybrid managed-node inventory differs")
    response = await read(
        ssm.describe_parameters,
        ParameterFilters=[
            {"Key": "Name", "Option": "Equals", "Values": [row["secret_ref"]]}
        ],
        MaxResults=5,
    )
    parameters = response.get("Parameters")
    if (
        response.get("NextToken")
        or not isinstance(parameters, list)
        or len(parameters) > 1
    ):
        raise OperationRefused("original hybrid secret inventory ambiguous")
    if parameters:
        parameter = parameters[0]
        secret_tags = (
            await read(
                ssm.list_tags_for_resource,
                ResourceType="Parameter",
                ResourceId=row["secret_ref"],
            )
        ).get("TagList", [])
        expected_tags = {
            **tags,
            "superplane-instance-arn": plan.resource_reference(
                "instance", row["instance_id"], row["region"]
            ),
        }
        if (
            parameter.get("Name") != row["secret_ref"]
            or parameter.get("Type") != "SecureString"
            or parameter.get("KeyId") != plan.node_bootstrap["hybrid"]["secret_key_arn"]
            or parameter.get("Version") != 1
            or len(secret_tags) != len(expected_tags)
            or {item.get("Key"): item.get("Value") for item in secret_tags}
            != expected_tags
        ):
            raise OperationRefused("original hybrid secret ownership differs")
    if activation_id is None and row["state"] not in {"prepared", "cleaned"}:
        raise OperationRefused("lost hybrid activation handle requires reconciliation")
    return ssm, activation_id, bool(activations), managed, bool(parameters)


async def observe(provider, operation, plan, resource):
    try:
        found = [
            row
            for row in await rows(provider, operation)
            if row["reference"] == resource.provider_reference
        ]
        if len(found) != 1:
            raise OperationRefused("original hybrid dependency unavailable")
        _, _, activation, managed, secret = await inventory(
            provider, operation, plan, found[0], lambda: authorize(provider, operation)
        )
        presence = (
            ResourcePresence.PRESENT
            if activation or managed or secret
            else ResourcePresence.ABSENT
        )
        return ResourceObservation(
            presence,
            resource.provider_reference,
            "owned hybrid dependencies"
            if presence is ResourcePresence.PRESENT
            else None,
        )
    except Exception:
        return ResourceObservation(
            ResourcePresence.UNKNOWN,
            resource.provider_reference,
            detail="original hybrid dependencies unobserved",
        )


async def cleanup(provider, operation, plan, callback):
    for original in await rows(provider, operation):
        key = int.from_bytes(
            hashlib.sha256(original["reference"].encode()).digest()[:8],
            "big",
            signed=True,
        )
        async with provider.domain_pool.acquire() as connection:
            if not await connection.fetchval(
                "SELECT pg_try_advisory_lock($1::bigint)", key
            ):
                raise OperationRefused("original hybrid activation already in progress")
            try:
                row = await connection.fetchrow(
                    "SELECT * FROM controller_hybrid_activations WHERE reference=$1",
                    original["reference"],
                )
                if row is None or any(
                    row[field] != original[field]
                    for field in original.keys()
                    if field not in {"state", "activation_id"}
                ):
                    raise OperationRefused("original hybrid cleanup binding changed")
                await cleanup_locked(
                    provider, operation, plan, row, callback, connection
                )
            finally:
                await connection.execute("SELECT pg_advisory_unlock($1::bigint)", key)


async def cleanup_locked(provider, operation, plan, row, callback, connection):
    if not await terminated(provider, operation, plan, row, callback):
        raise OperationRefused(
            "hybrid credential cleanup requires original EC2 termination"
        )
    ssm, activation_id, activation, managed, secret = await inventory(
        provider, operation, plan, row, callback
    )
    await callback()
    await connection.execute(
        "UPDATE controller_hybrid_activations SET state='cleaning',activation_id=$2 WHERE reference=$1",
        row["reference"],
        activation_id,
    )
    effects = []
    if activation:
        effects.append((ssm.delete_activation, {"ActivationId": activation_id}))
    effects.extend(
        (ssm.deregister_managed_instance, {"InstanceId": item["InstanceId"]})
        for item in managed
    )
    if secret:
        effects.append((ssm.delete_parameter, {"Name": row["secret_ref"]}))
    for method, arguments in effects:
        await callback()
        await asyncio.to_thread(method, **arguments)
        await callback()
    latest = dict(row, activation_id=activation_id, state="cleaning")
    _, _, activation, managed, secret = await inventory(
        provider, operation, plan, latest, callback
    )
    if activation or managed or secret:
        raise OperationRefused("original hybrid cleanup is still pending")
    await callback()
    await connection.execute(
        "UPDATE controller_hybrid_activations SET state='cleaned' WHERE reference=$1",
        row["reference"],
    )
