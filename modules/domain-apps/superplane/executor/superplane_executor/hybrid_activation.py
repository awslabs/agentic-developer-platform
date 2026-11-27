"""One fenced hybrid activation and protected secret per original EC2 instance."""

import asyncio
import hashlib
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime

from harness_jobs.identity import OperationRefused
from harness_jobs.inventory import AllocationResource, InventoryAuthority

from .hybrid_observation import require_original_instance
from .hybrid_secret_contract import parameter_name
from .node_command import ssm_client
from .node_command_plan import digest


def matching_activation(activation, public, plan, operation):
    tags = activation.get("Tags") if isinstance(activation, dict) else None
    return (
        isinstance(activation, dict)
        and activation.get("DefaultInstanceName") == public["name"]
        and activation.get("IamRole")
        == plan.node_bootstrap["hybrid"]["role_arn"].rsplit("/", 1)[-1]
        and type(activation.get("RegistrationLimit")) is int
        and activation["RegistrationLimit"] == 1
        and isinstance(activation.get("ExpirationDate"), datetime)
        and activation["ExpirationDate"].tzinfo is not None
        and datetime.now(activation["ExpirationDate"].tzinfo)
        < activation["ExpirationDate"]
        <= plan.operation_deadline(operation)
        and (
            activation.get("Expired") is not True
            or activation.get("RegistrationsCount") == 1
        )
        and isinstance(tags, list)
        and len(tags) == len(public["tags"])
        and {tag.get("Key"): tag.get("Value") for tag in tags if isinstance(tag, dict)}
        == {tag["Key"]: tag["Value"] for tag in public["tags"]}
        and isinstance(activation.get("ActivationId"), str)
        and bool(re.fullmatch(r"[a-f0-9-]{36}", activation["ActivationId"]))
    )


async def reconcile(ssm, connection, row, public, plan, operation, authorize):
    await authorize()
    result = await asyncio.to_thread(
        ssm.describe_activations,
        Filters=[
            {"FilterKey": "DefaultInstanceName", "FilterValues": [public["name"]]}
        ],
        MaxResults=5,
    )
    await authorize()
    activations = result.get("ActivationList")
    if (
        result.get("NextToken")
        or not isinstance(activations, list)
        or len(activations) > 1
    ):
        raise OperationRefused("original hybrid activation reconciliation ambiguous")
    if activations and not matching_activation(activations[0], public, plan, operation):
        raise OperationRefused("original hybrid activation ownership differs")
    if row["state"] == "creating":
        raise OperationRefused("original hybrid activation code lost; cleanup required")
    if not activations or activations[0]["ActivationId"] != row["activation_id"]:
        raise OperationRefused("original hybrid activation reconciliation ambiguous")
    await authorize()
    described = await asyncio.to_thread(
        ssm.describe_parameters,
        ParameterFilters=[
            {"Key": "Name", "Option": "Equals", "Values": [public["secret_ref"]]}
        ],
        MaxResults=5,
    )
    await authorize()
    parameters = described.get("Parameters")
    if (
        described.get("NextToken")
        or not isinstance(parameters, list)
        or len(parameters) != 1
    ):
        raise OperationRefused("original hybrid secret reconciliation ambiguous")
    parameter = parameters[0]
    if (
        parameter.get("Name") != public["secret_ref"]
        or parameter.get("Type") != "SecureString"
        or parameter.get("KeyId") != plan.node_bootstrap["hybrid"]["secret_key_arn"]
        or parameter.get("Version") != 1
    ):
        raise OperationRefused("original hybrid secret identity differs")
    await authorize()
    tags = await asyncio.to_thread(
        ssm.list_tags_for_resource,
        ResourceType="Parameter",
        ResourceId=public["secret_ref"],
    )
    await authorize()
    expected = [
        *public["tags"],
        {
            "Key": "superplane-instance-arn",
            "Value": plan.resource_reference(
                "instance", row["instance_id"], row["region"]
            ),
        },
    ]
    tag_list = tags.get("TagList")
    if (
        not isinstance(tag_list, list)
        or len(tag_list) != len(expected)
        or {
            tag.get("Key"): tag.get("Value")
            for tag in tag_list
            if isinstance(tag, dict)
        }
        != {tag["Key"]: tag["Value"] for tag in expected}
    ):
        raise OperationRefused("original hybrid secret ownership differs")
    if row["state"] == "publishing":
        await connection.execute(
            """UPDATE controller_hybrid_activations SET state='published'
 WHERE reference=$1 AND state='publishing'""",
            public["reference"],
        )
    return row["activation_id"], public["secret_ref"]


def identity(operation, plan, instance):
    lease = operation.grant.lease
    instance_id = instance["InstanceId"]
    allocation_id = operation.request.parameters["allocation_id"]
    region = instance["SuperplaneRegion"]
    hybrid = (plan.node_bootstrap or {}).get("hybrid")
    if not isinstance(hybrid, dict):
        raise OperationRefused("approved hybrid secret prerequisites unavailable")
    key = hybrid.get("secret_key_arn")
    if (
        plan.join_path(region) != "hybrid"
        or not isinstance(key, str)
        or not re.fullmatch(
            rf"arn:aws:kms:{re.escape(plan.cluster_region)}:{plan.data['provider_account_id']}:key/[a-f0-9-]{{36}}",
            key,
        )
        or not re.fullmatch(r"[a-f0-9]{64}", hybrid.get("wrapper_sha256", ""))
    ):
        raise OperationRefused("approved hybrid secret prerequisites unavailable")
    fields = [
        lease.org_id,
        lease.workspace_id,
        lease.operation_id,
        allocation_id,
        instance_id,
    ]
    hash_id = digest(fields)
    return {
        "reference": "superplane-hybrid-activation:" + hash_id,
        "name": "sp-" + hash_id[:32],
        "secret_ref": parameter_name(*fields),
        "tags": [
            {"Key": name, "Value": value}
            for name, value in (
                ("superplane-org", lease.org_id),
                ("superplane-workspace", lease.workspace_id),
                ("superplane-operation", lease.operation_id),
                ("superplane-allocation", allocation_id),
                ("superplane-instance", instance_id),
            )
        ],
    }


@asynccontextmanager
async def locked(provider, operation, plan, call, instance, public, authorize):
    lease = operation.grant.lease
    key = int.from_bytes(
        hashlib.sha256(public["reference"].encode()).digest()[:8],
        "big",
        signed=True,
    )
    async with provider.domain_pool.acquire() as connection:
        if not await connection.fetchval(
            "SELECT pg_try_advisory_lock($1::bigint)", key
        ):
            raise OperationRefused("original hybrid activation already in progress")
        try:
            await authorize()
            await connection.execute(
                """INSERT INTO controller_hybrid_activations
 (reference,operation_id,org_id,workspace_id,allocation_id,plan_digest,step_key,
 instance_id,region,cluster_region,account_id,secret_ref)
 VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12)
 ON CONFLICT DO NOTHING""",
                public["reference"],
                lease.operation_id,
                lease.org_id,
                lease.workspace_id,
                operation.request.parameters["allocation_id"],
                operation.plan_digest,
                call.idempotency_key,
                instance["InstanceId"],
                instance["SuperplaneRegion"],
                plan.cluster_region,
                plan.data["provider_account_id"],
                public["secret_ref"],
            )
            row = await connection.fetchrow(
                "SELECT * FROM controller_hybrid_activations WHERE reference=$1",
                public["reference"],
            )
            if row is None or any(
                row[field] != value
                for field, value in (
                    ("operation_id", lease.operation_id),
                    ("org_id", lease.org_id),
                    ("workspace_id", lease.workspace_id),
                    ("allocation_id", operation.request.parameters["allocation_id"]),
                    ("plan_digest", operation.plan_digest),
                    ("step_key", call.idempotency_key),
                    ("instance_id", instance["InstanceId"]),
                    ("region", instance["SuperplaneRegion"]),
                    ("cluster_region", plan.cluster_region),
                    ("account_id", plan.data["provider_account_id"]),
                    ("secret_ref", public["secret_ref"]),
                )
            ):
                raise OperationRefused("original hybrid activation binding changed")
            inventory = InventoryAuthority(
                connect=provider.execution_pool.acquire,
                authenticate=provider.registry.authenticate,
            )
            async with provider.execution_pool.acquire() as shared:
                await inventory.enumerate_resources(
                    shared,
                    lease,
                    resources=(
                        AllocationResource(
                            public["reference"],
                            "aws",
                            public["reference"],
                            "hybrid_activation",
                            frozenset({call.idempotency_key}),
                        ),
                    ),
                )
            await authorize()
            yield connection, row
        finally:
            await connection.execute("SELECT pg_advisory_unlock($1::bigint)", key)


async def create(provider, operation, plan, call, instance, authorize):
    public = identity(operation, plan, instance)
    await require_original_instance(provider, operation, plan, instance, authorize)
    session, _ = await provider.session_for(operation, plan)
    ssm = ssm_client(session, plan.cluster_region)
    async with locked(provider, operation, plan, call, instance, public, authorize) as (
        connection,
        row,
    ):
        if row["state"] in {"creating", "publishing", "published"}:
            return await reconcile(
                ssm, connection, row, public, plan, operation, authorize
            )
        if row["state"] != "prepared":
            raise OperationRefused("original hybrid activation needs cleanup")
        await authorize()
        observed = await asyncio.to_thread(
            ssm.describe_activations,
            Filters=[
                {"FilterKey": "DefaultInstanceName", "FilterValues": [public["name"]]}
            ],
            MaxResults=5,
        )
        await authorize()
        if observed.get("NextToken") or observed.get("ActivationList") != []:
            raise OperationRefused("hybrid activation already exists or is unresolved")
        state = await connection.fetchval(
            """UPDATE controller_hybrid_activations SET state='creating'
 WHERE reference=$1 AND state='prepared' RETURNING state""",
            public["reference"],
        )
        if state != "creating":
            raise OperationRefused("hybrid activation intent already consumed")
        await authorize()
        try:
            response = await asyncio.to_thread(
                ssm.create_activation,
                IamRole=plan.node_bootstrap["hybrid"]["role_arn"].rsplit("/", 1)[-1],
                RegistrationLimit=1,
                ExpirationDate=plan.operation_deadline(operation),
                DefaultInstanceName=public["name"],
                Tags=public["tags"],
            )
        except Exception:
            raise OperationRefused(
                "hybrid activation outcome unknown; reconcile before retry"
            ) from None
        activation_id = response.get("ActivationId")
        try:
            valid = str(uuid.UUID(activation_id)) == activation_id
        except (TypeError, ValueError, AttributeError):
            valid = False
        if not valid:
            raise OperationRefused("hybrid activation handle unavailable")
        await connection.execute(
            """UPDATE controller_hybrid_activations SET state='created',activation_id=$2
 WHERE reference=$1 AND state='creating'""",
            public["reference"],
            activation_id,
        )
        code = response.get("ActivationCode")
        if not isinstance(code, str) or not re.fullmatch(
            r"[A-Za-z0-9+=/._-]{12,256}", code
        ):
            raise OperationRefused("hybrid activation credential unavailable")
        await authorize()
        await connection.execute(
            """UPDATE controller_hybrid_activations SET state='publishing'
 WHERE reference=$1 AND state='created'""",
            public["reference"],
        )
        try:
            result = await asyncio.to_thread(
                ssm.put_parameter,
                Name=public["secret_ref"],
                Value=code,
                Type="SecureString",
                KeyId=plan.node_bootstrap["hybrid"]["secret_key_arn"],
                Overwrite=False,
                Tags=[
                    *public["tags"],
                    {
                        "Key": "superplane-instance-arn",
                        "Value": plan.resource_reference(
                            "instance",
                            instance["InstanceId"],
                            instance["SuperplaneRegion"],
                        ),
                    },
                ],
            )
        except Exception:
            raise OperationRefused(
                "hybrid secret publication uncertain; reconcile before retry"
            ) from None
        if type(result.get("Version")) is not int or result["Version"] != 1:
            raise OperationRefused("hybrid secret publication uncertain")
        await connection.execute(
            """UPDATE controller_hybrid_activations SET state='published'
 WHERE reference=$1 AND state='publishing'""",
            public["reference"],
        )
        await authorize()
        return activation_id, public["secret_ref"]
