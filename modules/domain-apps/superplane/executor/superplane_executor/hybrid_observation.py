"""Read-only correlation of an owned activation, SSM registration and EKS node."""

import asyncio
import ipaddress
import re
import uuid
from datetime import UTC, datetime
from urllib.parse import quote

from harness_jobs.identity import OperationRefused

from .node_command import ssm_client
from .node_inventory import hybrid_provider_id
from .workspace import Workspace


async def require_original_instance(provider, operation, plan, instance, authorize):
    lease = operation.grant.lease
    region = instance["SuperplaneRegion"]
    binding = next(
        (item for item in plan.region_bindings if item["region"] == region), None
    )
    if binding is None or plan.join_path(region) != "hybrid":
        raise OperationRefused("hybrid compute region is outside approval")
    tags = instance.get("Tags")
    if not isinstance(tags, list) or not all(isinstance(tag, dict) for tag in tags):
        raise OperationRefused("original hybrid instance tags or profile differ")
    tag_values = {tag.get("Key"): tag.get("Value") for tag in tags}
    profile = instance.get("IamInstanceProfile")
    if (
        len(tag_values) != len(tags)
        or tag_values.get("ray-cluster-name") != plan.cloud_cluster_name
        or any(
            tag_values.get(key) != value
            for key, value in (
                ("superplane-org", lease.org_id),
                ("superplane-workspace", lease.workspace_id),
            )
        )
        or not isinstance(profile, dict)
        or profile.get("Arn")
        != f"arn:aws:iam::{plan.data['provider_account_id']}:instance-profile/{binding['instance_profile']}"
    ):
        raise OperationRefused("original hybrid instance tags or profile differ")
    source = operation.request.parameters.get(
        "controller_source_operation_id", lease.operation_id
    )
    await authorize()
    async with provider.execution_pool.acquire() as connection:
        rows = await connection.fetch(
            """SELECT DISTINCT r.provider_reference
 FROM harness_allocation_resource r JOIN harness_provider_call_intent i
 ON i.idempotency_key=ANY(r.operation_keys) AND i.operation_id=r.operation_id
 AND i.org_id=r.org_id AND i.workspace_id=r.workspace_id
 WHERE r.org_id=$1 AND r.workspace_id=$2 AND r.allocation_id=$3 AND r.operation_id=$4
 AND r.provider='aws' AND r.kind='instance' AND i.provider='aws' AND i.operation_kind='launch'""",
            lease.org_id,
            lease.workspace_id,
            operation.request.parameters["allocation_id"],
            source,
        )
    await authorize()
    references = {row["provider_reference"] for row in rows}
    prefix = f"arn:aws:ec2:{region}:{plan.data['provider_account_id']}:instance/"
    if (
        len(rows) != len(references)
        or len(references) != plan.data["node_count"]
        or any(
            not isinstance(reference, str)
            or not reference.startswith(prefix)
            or not re.fullmatch(
                r"i-[a-f0-9]{8}(?:[a-f0-9]{9})?", reference[len(prefix) :]
            )
            for reference in references
        )
        or plan.resource_reference("instance", instance["InstanceId"], region)
        not in references
    ):
        raise OperationRefused(
            "hybrid instance differs from original launch membership"
        )


async def observe(
    provider,
    operation,
    target,
    plan,
    instance,
    activation_id,
    authorize,
    *,
    require_ready=True,
):
    """Observe one hybrid node only after verifying original launch membership."""
    lease = operation.grant.lease
    region = instance.get("SuperplaneRegion")
    instance_id = instance.get("InstanceId")
    try:
        activation = str(uuid.UUID(activation_id)) == activation_id
    except (ValueError, TypeError, AttributeError):
        activation = False
    if (
        not activation
        or target.get("cluster_arn") != plan.data["cluster_arn"]
        or not isinstance(plan.node_bootstrap, dict)
        or not isinstance(plan.node_bootstrap.get("hybrid"), dict)
        or not isinstance(instance_id, str)
        or not re.fullmatch(r"i-[a-f0-9]{8}(?:[a-f0-9]{9})?", instance_id)
        or region not in {binding["region"] for binding in plan.region_bindings}
        or plan.join_path(region) != "hybrid"
        or (require_ready and instance.get("State", {}).get("Name") != "running")
        or instance.get("ImageId")
        != next(
            binding["image_id"]
            for binding in plan.region_bindings
            if binding["region"] == region
        )
        or (require_ready and datetime.now(UTC) >= plan.operation_deadline(operation))
    ):
        raise OperationRefused("original hybrid instance or deadline unavailable")
    zone = instance.get("Placement", {}).get("AvailabilityZone")
    address = instance.get("PrivateIpAddress")
    try:
        ip = ipaddress.ip_address(address)
        if (
            not isinstance(zone, str)
            or not re.fullmatch(re.escape(region) + r"[a-z]", zone)
            or ip.version != 4
            or ip.is_unspecified
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
        ):
            raise ValueError()
    except (ValueError, TypeError):
        raise OperationRefused("routable original hybrid address unavailable") from None

    await require_original_instance(provider, operation, plan, instance, authorize)
    await authorize()
    session, _ = await provider.session_for(operation, plan)
    await authorize()
    ssm = ssm_client(session, plan.cluster_region)
    described = await asyncio.to_thread(
        ssm.describe_activations,
        Filters=[{"FilterKey": "ActivationIds", "FilterValues": [activation_id]}],
        MaxResults=5,
    )
    await authorize()
    activations = described.get("ActivationList")
    if (
        described.get("NextToken")
        or not isinstance(activations, list)
        or len(activations) != 1
        or not isinstance(activations[0], dict)
    ):
        raise OperationRefused("original hybrid activation unavailable")
    activation = activations[0]
    expected_tags = {
        "superplane-org": lease.org_id,
        "superplane-workspace": lease.workspace_id,
        "superplane-operation": operation.request.parameters.get(
            "controller_source_operation_id", lease.operation_id
        ),
        "superplane-allocation": operation.request.parameters["allocation_id"],
        "superplane-instance": instance_id,
    }
    tag_list = activation.get("Tags")
    expiry = activation.get("ExpirationDate")
    if (
        activation.get("ActivationId") != activation_id
        or activation.get("IamRole")
        != plan.node_bootstrap["hybrid"]["role_arn"].rsplit("/", 1)[-1]
        or type(activation.get("RegistrationLimit")) is not int
        or activation["RegistrationLimit"] != 1
        or type(activation.get("RegistrationsCount")) is not int
        or not 0 <= activation["RegistrationsCount"] <= 1
        or not isinstance(expiry, datetime)
        or expiry.tzinfo is None
        or (require_ready and expiry > plan.operation_deadline(operation))
        or (
            require_ready
            and activation.get("Expired") is True
            and activation["RegistrationsCount"] == 0
        )
        or not isinstance(tag_list, list)
        or len(tag_list) != len(expected_tags)
        or {
            tag.get("Key"): tag.get("Value")
            for tag in tag_list
            if isinstance(tag, dict)
        }
        != expected_tags
    ):
        raise OperationRefused("original hybrid activation ownership differs")

    info = await asyncio.to_thread(
        ssm.describe_instance_information,
        Filters=[{"Key": "ActivationIds", "Values": [activation_id]}],
        MaxResults=5,
    )
    await authorize()
    records = info.get("InstanceInformationList")
    if info.get("NextToken") or not isinstance(records, list) or len(records) > 1:
        raise OperationRefused("exact hybrid SSM registration unavailable")
    if not records:
        return None
    if activation["RegistrationsCount"] != 1:
        raise OperationRefused("original hybrid registration count differs")
    managed = records[0]
    if not isinstance(managed, dict) or not isinstance(managed.get("InstanceId"), str):
        raise OperationRefused("original hybrid SSM identity differs")
    managed_id = managed["InstanceId"]
    if (
        not isinstance(managed_id, str)
        or not re.fullmatch(r"mi-[a-f0-9]{10}(?:[a-f0-9]{7})?", managed_id)
        or managed.get("ActivationId") != activation_id
        or managed.get("ResourceType") != "ManagedInstance"
        or managed.get("AgentVersion")
        != plan.node_bootstrap["runtime_manifest"]["ssm_agent_version"]
    ):
        raise OperationRefused("original hybrid SSM identity differs")
    if managed.get("PlatformType") != "Linux" or (
        require_ready and managed.get("PingStatus") != "Online"
    ):
        return None

    await authorize()
    response = await provider.workspace.request(
        operation, target, "GET", "/api/v1/nodes/" + quote(managed_id, safe="")
    )
    await authorize()
    if response.status_code == 404:
        return None
    if response.status_code != 200:
        raise OperationRefused("exact hybrid node observation unavailable")
    node = response.json()
    if not isinstance(node, dict) or any(
        not isinstance(node.get(field), dict)
        for field in ("metadata", "spec", "status")
    ):
        raise OperationRefused("original hybrid node identity unavailable")
    metadata, spec, status = node["metadata"], node["spec"], node["status"]
    labels = metadata.get("labels", {})
    addresses = status.get("addresses", [])
    if (
        metadata.get("name") != managed_id
        or not isinstance(metadata.get("uid"), str)
        or not metadata["uid"]
        or metadata.get("deletionTimestamp") is not None
        or spec.get("providerID")
        != hybrid_provider_id(plan.data["cluster_arn"], managed_id)
        or not isinstance(labels, dict)
        or any(
            labels.get(key) != value
            for key, value in {
                "eks.amazonaws.com/compute-type": "hybrid",
                "superplane.ai/capacity": plan.cluster_name,
                "superplane.ai/workspace": lease.workspace_id,
                "topology.kubernetes.io/region": region,
                "topology.kubernetes.io/zone": zone,
            }.items()
        )
        or not isinstance(addresses, list)
        or {
            item.get("address")
            for item in addresses
            if isinstance(item, dict) and item.get("type") == "InternalIP"
        }
        != {address}
    ):
        raise OperationRefused(
            "original hybrid node identity or routable address differs"
        )
    conditions = status.get("conditions", [])
    if not isinstance(conditions, list):
        raise OperationRefused("original hybrid node conditions unavailable")
    ready = [
        condition.get("status")
        for condition in conditions
        if isinstance(condition, dict) and condition.get("type") == "Ready"
    ]
    if require_ready and (
        ready != ["True"]
        or Workspace._allocatable_gpus(node)
        < max(1, plan.data["workload"]["gpu_count"])
    ):
        return None
    if require_ready and datetime.now(UTC) >= plan.operation_deadline(operation):
        raise OperationRefused("original hybrid observation deadline exhausted")
    return managed_id, metadata["uid"], address


async def wait_for_join(
    provider,
    operation,
    target,
    plan,
    instance,
    activation_id,
    authorize,
    *,
    deadline=None,
):
    """Wait only for the original activation's exact Ready GPU node."""
    while True:
        limit = plan.operation_deadline(operation)
        if deadline is not None:
            limit = min(limit, deadline)
        if datetime.now(UTC) >= limit:
            raise OperationRefused("original hybrid join deadline exhausted")
        result = await observe(
            provider, operation, target, plan, instance, activation_id, authorize
        )
        limit = plan.operation_deadline(operation)
        if deadline is not None:
            limit = min(limit, deadline)
        if datetime.now(UTC) >= limit:
            raise OperationRefused("original hybrid join deadline exhausted")
        if result is not None:
            return result
        await authorize()
        remaining = (limit - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            raise OperationRefused("original hybrid join deadline exhausted")
        await asyncio.sleep(min(2, remaining))
