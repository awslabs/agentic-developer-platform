"""Original-issue hybrid execution over existing SkyPilot requests and journals.

All retained data is public provider identity or progress. Activation material is
passed once in memory to the backend's encrypted native request envelope.
"""

import asyncio
import base64
import hashlib
import ipaddress
import json
import logging
import re
import shlex
import socket
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

import httpx
from harness_jobs.execution import CallOutcome, read_call
from harness_jobs.execution_plan import admitted_steps, step_key
from harness_jobs.identity import OperationRefused, OperationState
from harness_jobs.inventory import (
    AllocationResource,
    ProviderEnumeration,
    ResourceObservation,
    ResourcePresence,
)
from harness_jobs.leases import lock_lease
from superplane_executor.inventory import Finalizer
from superplane_executor.nebius_backend import NebiusBackend
from superplane_executor.node_inventory import hybrid_provider_id
from superplane_executor.plan import Plan
from superplane_executor.provider import Provider
from superplane_executor.skypilot import SkyPilot

from app.config import settings
from app.services.capacity_submission import complete_submission

KINDS = {
    "instances": ("instance_ids", "instance"),
    "disks": ("disk_ids", "volume"),
    "security_groups": ("security_group_ids", "security_group"),
    "gpu_clusters": ("gpu_cluster_ids", "gpu_cluster"),
}
ACTIVE = {"PENDING", "WAITING", "RUNNING"}
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


async def timed_observation(provider, row, phase, call):
    started = time.monotonic()
    outcome = "interrupted"
    try:
        result = await call
        outcome = "completed"
        return result
    finally:
        logger.info(
            "execution observation: operation_id=%s action=%s phase=%s duration_ms=%.1f outcome=%s",
            provider.context.record.operation_id,
            row["operation_kind"],
            phase,
            (time.monotonic() - started) * 1000,
            outcome,
        )


def require(value, message="Original hybrid execution binding differs"):
    if not value:
        raise OperationRefused(message)


def verify_gateway_interfaces(hybrid, interfaces):
    gateway = hybrid["gateway"]
    require(
        len(interfaces)
        == len({n.get("gateway_interface", gateway)["eni_id"] for n in hybrid["nodes"]})
    )
    # Existing single-interface inputs remain valid. New rosters may use
    # other interfaces on the same gateway, each with its own verified IPs.
    for node in hybrid["nodes"]:
        selected = node.get("gateway_interface", gateway)
        matches = [
            i for i in interfaces if i["NetworkInterfaceId"] == selected["eni_id"]
        ]
        require(len(matches) == 1)
        interface = matches[0]
        require(
            interface["Attachment"]["InstanceId"] == gateway["instance_id"]
            and interface["MacAddress"] == selected["eni_mac"]
            and interface["SourceDestCheck"] is False
            and node["gateway_vpc_ip"]
            in {p["PrivateIpAddress"] for p in interface["PrivateIpAddresses"]},
            "Gateway IP/interface prerequisites are not installed",
        )


def allowed_action(action):
    return isinstance(action, str) and (
        action in {"launch", "down"}
        or bool(
            re.fullmatch(
                r"(?:wireguard-node|wireguard-gateway|join-node|finalize-node|cleanup-node)-(?:0|[1-9][0-9]*)",
                action,
            )
        )
    )


class IssueNebiusProvider(Provider):
    compute_provider = "nebius"
    metadata_key = "nebius_execution"
    kinds = KINDS

    @property
    def compute_region(self):
        return self.plan.data["region"]

    def make_backend(self, sky, plan, context):
        return NebiusBackend(
            sky,
            {**plan.data["compute_connection"], "region": self.compute_region},
            context.verify,
        )

    def launch_config(self):
        return {
            "nebius": {
                "tenant_id": self.plan.data["compute_connection"]["tenant_id"],
                "project_id": self.plan.data["compute_connection"]["project_id"],
                "use_static_ip_address": False,
            }
        }

    def retained_resources(self):
        for _, (ids_key, kind) in self.kinds.items():
            for provider_id in self.meta["retention"][ids_key]:
                yield kind, provider_id, self.compute_region

    async def capture_before_down(self, rows, statuses):
        await capture_failed_launch_membership(self, rows, statuses)

    async def reconcile_failure(self, observations):
        resolved, changed = await reconcile_failed_launch(self, observations)
        if resolved:
            return resolved, changed
        resolved, changed = await reconcile_unstarted_hybrid(self, observations)
        if resolved:
            return resolved, changed
        return await reconcile_failed_step(self, observations)

    def finalizer(self):
        return NebiusFinalizer(self, self.context)

    def __init__(self, context, sky, plan):
        from app.services.direct_execution import IssueWorkspace

        super().__init__(
            sky=sky,
            workspace=IssueWorkspace(context),
            domain_pool=SimpleNamespace(acquire=context.owner.domain_connect),
            execution_pool=SimpleNamespace(acquire=context.owner.operation_connect),
        )
        self.context = self.registry = context
        self.workspace.provider = self
        self.plan = plan
        self.backend = self.make_backend(sky, plan, context)
        lease = context.operation.grant.lease
        self.scope = {
            "org_id": lease.org_id,
            "workspace_id": lease.workspace_id,
            "allocation_id": context.original.request.parameters["allocation_id"],
            "operation_id": context.original.request.parameters.get(
                "controller_source_operation_id", lease.operation_id
            ),
            "cluster_name": plan.cluster_name,
        }
        self.meta = {}
        self.observation = None

    async def load(self):
        async with self.domain_pool.acquire() as connection:
            raw = await connection.fetchval(
                "SELECT observation FROM controller_execution_accounting WHERE operation_id=$1 AND org_id::text=$2 AND workspace_id::text=$3",
                self.context.record.operation_id,
                self.scope["org_id"],
                self.scope["workspace_id"],
            )
            if (
                raw is None
                and self.scope["operation_id"] != self.context.record.operation_id
            ):
                # The new approved teardown owns its own journal and lease.
                # Retain only the fenced source's original resource identities.
                raw = await connection.fetchval(
                    "SELECT observation FROM controller_execution_accounting WHERE operation_id=$1 AND org_id::text=$2 AND workspace_id::text=$3",
                    self.scope["operation_id"],
                    self.scope["org_id"],
                    self.scope["workspace_id"],
                )
        if isinstance(raw, str):
            raw = json.loads(raw)
        self.meta = (raw or {}).get(self.metadata_key, {})
        require(isinstance(self.meta, dict))

    async def save(self):
        # The caller holds the existing operation advisory lock. Retain metadata
        # under the same live fenced lease used by inventory/accounting writes.
        async with self.execution_pool.acquire() as shared, shared.transaction():
            require(
                await lock_lease(shared, self.context.operation.grant.lease),
                "Original execution lease expired",
            )
            async with self.domain_pool.acquire() as connection:
                await connection.execute(
                    "INSERT INTO controller_execution_accounting(operation_id,org_id,workspace_id,observation) VALUES($1,$2::text::uuid,$3::text::uuid,$4::json) ON CONFLICT(operation_id) DO UPDATE SET observation=(controller_execution_accounting.observation::jsonb || EXCLUDED.observation::jsonb)::json",
                    self.context.record.operation_id,
                    self.scope["org_id"],
                    self.scope["workspace_id"],
                    json.dumps({self.metadata_key: self.meta}),
                )

    async def session_for(self, operation, plan):
        session = await self.context.session()
        return session, session._superplane_role_arn

    async def aws(self, service, method, **arguments):
        mutation = method in {
            "create_activation",
            "send_command",
            "delete_activation",
            "deregister_managed_instance",
        }
        if mutation:
            await self.context.verify()
        session = await self.context.session()
        result = await asyncio.to_thread(
            getattr(
                session.client(service, region_name=self.plan.cluster_region), method
            ),
            **arguments,
        )
        if mutation:
            await self.context.verify()
        return result

    async def cloud(self, operation, plan):
        await self.backend.identity()
        cluster = (
            await self.aws(
                "eks",
                "describe_cluster",
                name=plan.data["cluster_arn"].rsplit("/", 1)[1],
            )
        )["cluster"]
        hybrid = plan.hybrid
        require(
            cluster["arn"] == plan.data["cluster_arn"]
            and cluster["endpoint"] == plan.data["endpoint"]
            and cluster["status"] == "ACTIVE"
            and cluster["version"] == hybrid["kubernetes_version"]
            and cluster["certificateAuthority"]["data"]
            == plan.data["certificate_authority"]
            and cluster["kubernetesNetworkConfig"]["serviceIpv4Cidr"]
            == plan.data["service_cidr"]
        )
        require(
            [
                c
                for n in cluster.get("remoteNetworkConfig", {}).get(
                    "remoteNodeNetworks", []
                )
                for c in n["cidrs"]
            ]
            == hybrid["eks_remote_node_cidrs"]
        )
        if "remote_pod_cidr" in hybrid:
            require(
                self.context.target.get("membership_credential") is not None,
                "Routed Pod setup requires installed management authority",
            )
            require(
                [
                    c
                    for n in cluster.get("remoteNetworkConfig", {}).get(
                        "remotePodNetworks", []
                    )
                    for c in n["cidrs"]
                ]
                == [hybrid["remote_pod_cidr"]],
                "Installed remote Pod ranges differ",
            )
        role = (
            await self.aws(
                "iam", "get_role", RoleName=hybrid["role_arn"].rsplit("/", 1)[1]
            )
        )["Role"]
        require(
            role["Arn"] == hybrid["role_arn"]
            and role["RoleId"] == hybrid["role_id"]
            and hashlib.sha256(
                json.dumps(
                    role["AssumeRolePolicyDocument"],
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            == hybrid["trust_sha256"]
        )
        access = (
            await self.aws(
                "eks",
                "describe_access_entry",
                clusterName=cluster["name"],
                principalArn=hybrid["role_arn"],
            )
        )["accessEntry"]
        require(
            access["principalArn"] == hybrid["role_arn"]
            and access["type"] == "HYBRID_LINUX"
        )
        gateway = hybrid["gateway"]
        reservations = (
            await self.aws(
                "ec2", "describe_instances", InstanceIds=[gateway["instance_id"]]
            )
        )["Reservations"]
        nodes = [i for r in reservations for i in r["Instances"]]
        require(
            len(nodes) == 1
            and nodes[0]["State"]["Name"] == "running"
            and nodes[0]["PublicIpAddress"] == gateway["endpoint"]
            and nodes[0]["SourceDestCheck"] is False
        )
        selected_interfaces = {
            n.get("gateway_interface", gateway)["eni_id"] for n in hybrid["nodes"]
        }
        interfaces = (
            await self.aws(
                "ec2",
                "describe_network_interfaces",
                NetworkInterfaceIds=sorted(selected_interfaces),
            )
        )["NetworkInterfaces"]
        verify_gateway_interfaces(hybrid, interfaces)

    async def inventory(self, *, fresh=False):
        if self.observation is not None and not fresh:
            return self.observation
        previous = self.meta.get("retention")
        if previous is None:
            previous = self.backend.inventory_seed(
                self.scope, self.plan.cloud_cluster_name
            )
        result = await self.backend.inventory(self.scope, previous=previous)
        self.meta["retention"] = result["retention"]
        self.observation = result["observation"]
        await self.save()
        return self.observation

    def allocated(self, index):
        ids = self.meta.get("allocated_instance_ids", [])
        require(
            len(ids) == self.plan.data["node_count"] and 0 <= index < len(ids),
            "Original node allocation has not been observed",
        )
        return ids[index]

    async def expected_gpus(self, index):
        # Nebius profiles retain their existing fixed physical shape. AWS
        # overrides this with the observed instance chosen by SkyPilot.
        return self.plan.data["max_gpus_per_node"]

    async def managed(self, index):
        original = self.meta.get("activations", {}).get(str(index))
        require(
            original and original.get("activation_id"),
            "Original activation is unavailable",
        )
        answer = await self.aws(
            "ssm",
            "describe_instance_information",
            Filters=[{"Key": "ActivationIds", "Values": [original["activation_id"]]}],
            MaxResults=5,
        )
        records = answer.get("InstanceInformationList")
        require(
            not answer.get("NextToken")
            and isinstance(records, list)
            and len(records) <= 1
        )
        if not records:
            return None
        item = records[0]
        require(
            item.get("ActivationId") == original["activation_id"]
            and item.get("ResourceType") == "ManagedInstance"
            and re.fullmatch(r"mi-[0-9a-f]{17}", item.get("InstanceId", ""))
        )
        return item

    async def observe_node(self, index, *, include_document=False):
        managed = await self.managed(index)
        if managed is None:
            return None
        name = managed["InstanceId"]
        response = await self.workspace.request(
            self.context.operation, self.context.target, "GET", "/api/v1/nodes/" + name
        )
        if response.status_code == 404:
            return None
        require(response.status_code == 200)
        node = response.json()
        require(
            node["metadata"]["name"] == name
            and node["metadata"].get("uid")
            and node.get("spec", {}).get("providerID")
            == hybrid_provider_id(self.plan.data["cluster_arn"], name)
        )
        require(
            node["metadata"].get("labels", {}).get("eks.amazonaws.com/compute-type")
            == "hybrid"
        )
        require(
            {
                a["address"]
                for a in node.get("status", {}).get("addresses", [])
                if a["type"] == "InternalIP"
            }
            == {self.plan.hybrid["nodes"][index]["gateway_vpc_ip"]}
        )
        saved = self.meta.setdefault("nodes", {}).get(str(index))
        require(
            saved is None or saved["uid"] == node["metadata"]["uid"],
            "Original Kubernetes node was replaced",
        )
        result = {
            "name": name,
            "uid": node["metadata"]["uid"],
            "provider_id": node["spec"]["providerID"],
            "managed_instance_id": name,
            "instance_id": self.allocated(index),
            "gateway_vpc_ip": self.plan.hybrid["nodes"][index]["gateway_vpc_ip"],
            "ready": any(
                c.get("type") == "Ready" and c.get("status") == "True"
                for c in node.get("status", {}).get("conditions", [])
            ),
            "gpus": int(
                node.get("status", {}).get("allocatable", {}).get("nvidia.com/gpu", "0")
            ),
        }
        self.meta["nodes"][str(index)] = result
        await self.save()
        if hasattr(self, "_node_documents"):
            self._node_documents[name] = node
        # Preparation can use this same fresh, validated read. Do not persist
        # the document or reuse it across execution requests.
        return (result, node) if include_document else result


class NebiusFinalizer(Finalizer):
    async def observe_resources(self, operation, target, plan, resources):
        # AWS adapters construct clients on the event loop; Kubernetes constructs
        # its EKS client in a thread using the same boto3 Session. Finish the AWS
        # group before serial Kubernetes checks, which also share a SQL session.
        await self.provider.context.session()
        resources = tuple(resources)
        slots = asyncio.Semaphore(3)

        async def read(resource):
            async with slots:
                value = await self.observe(operation, target, plan, resource)
                return resource, value

        # TaskGroup drains coroutines on failure/cancellation, preventing partial
        # publication. Already-running to_thread AWS reads may finish later;
        # those read-only calls do not write journals or publish their results.
        # Nebius resources use the current discover snapshot, as before.
        async with asyncio.TaskGroup() as group:
            tasks = {
                index: group.create_task(read(resource))
                for index, resource in enumerate(resources)
                if resource.kind != "kubernetes_node"
            }
        observed = {index: task.result() for index, task in tasks.items()}
        for index, resource in enumerate(resources):
            if resource.kind == "kubernetes_node":
                observed[index] = (
                    resource,
                    await self.observe(operation, target, plan, resource),
                )
        return [observed[index] for index in range(len(resources))]

    def token_for(self, operation):
        return "current-issue-request"

    async def capture_cleanup(self, *args):
        return None

    async def listing_providers(self, operation):
        return tuple(dict.fromkeys((self.provider.compute_provider, "aws")))

    async def accounting_with_costs(self, operation, target, calls, assessment=None):
        result = self.accounting(operation, calls, assessment)
        result[self.provider.metadata_key] = self.provider.meta
        if self.provider.meta.get("unstarted_hybrid_cost_unknown"):
            result["release_permitted"] = False
        return result

    async def discover(self, operation, target, plan, calls):
        await self.provider.inventory(fresh=True)
        resources = await self.known(
            operation.grant.lease, operation.request.parameters["allocation_id"]
        )
        bykind = {c["operation_kind"]: c["idempotency_key"] for c in calls}
        removal = operation.request.action == "teardown"
        launch_key = "delete_cluster" if removal else "launch"
        launch = (
            frozenset({bykind[launch_key]}) if launch_key in bykind else frozenset()
        )

        def node_call(index):
            return bykind[("cleanup-node-" if removal else "join-node-") + str(index)]

        for kind, provider_id, region in self.provider.retained_resources():
            ref = plan.resource_reference(kind, provider_id, region)
            resources.setdefault(
                ref,
                AllocationResource(
                    ref, self.provider.compute_provider, ref, kind, launch
                ),
            )
        for i, a in self.provider.meta.get("activations", {}).items():
            if a.get("activation_id"):
                ref = f"arn:aws:ssm:{plan.cluster_region}:{plan.data['provider_account_id']}:activation/{a['activation_id']}"
                resources.setdefault(
                    ref,
                    AllocationResource(
                        ref,
                        "aws",
                        ref,
                        "hybrid_activation",
                        frozenset({node_call(i)}),
                    ),
                )
        for i, node in self.provider.meta.get("nodes", {}).items():
            ref = "node:" + node["name"] + ":" + node["uid"]
            resources.setdefault(
                ref,
                AllocationResource(
                    ref,
                    "aws",
                    ref,
                    "kubernetes_node",
                    frozenset({node_call(i)}),
                ),
            )
        # Cleanup can learn a managed node's name after a failed join without
        # ever observing its UID. Retain that identity after SSM removal so the
        # independent finalizer must still see a fresh Kubernetes 404.
        for i, name in self.provider.meta.get("cleanup_node_names", {}).items():
            ref = "node:" + name + ":"
            resources.setdefault(
                ref,
                AllocationResource(
                    ref,
                    "aws",
                    ref,
                    "kubernetes_node",
                    frozenset({node_call(i)}),
                ),
            )
        for i, s in self.provider.meta.get("steps", {}).items():
            if i.startswith("wireguard-gateway-") and s.get("request_id"):
                ref = f"arn:aws:ssm:{plan.cluster_region}:{plan.data['provider_account_id']}:command/{s['request_id']}"
                resources.setdefault(
                    ref,
                    AllocationResource(
                        ref,
                        "aws",
                        ref,
                        "gateway_binding",
                        frozenset(
                            {node_call(i.rsplit("-", 1)[1]) if removal else bykind[i]}
                        ),
                    ),
                )
        return resources

    async def observe(self, operation, target, plan, resource):
        presence = ResourcePresence.UNKNOWN
        if resource.provider == self.provider.compute_provider and resource.kind in {
            kind for _, kind in self.provider.kinds.values()
        }:
            observed = self.provider.observation or await self.provider.inventory()
            current = {
                plan.resource_reference(kind, item["id"], self.provider.compute_region)
                for collection, (_, kind) in self.provider.kinds.items()
                for item in observed[collection]
            }
            presence = (
                ResourcePresence.PRESENT
                if resource.provider_reference in current
                else ResourcePresence.ABSENT
            )
        elif resource.kind == "hybrid_activation":
            aid = resource.provider_reference.rsplit("/", 1)[1]
            result = await self.provider.aws(
                "ssm",
                "describe_activations",
                Filters=[{"FilterKey": "ActivationIds", "FilterValues": [aid]}],
                MaxResults=5,
            )
            managed = await self.provider.aws(
                "ssm",
                "describe_instance_information",
                Filters=[{"Key": "ActivationIds", "Values": [aid]}],
                MaxResults=5,
            )
            require(not result.get("NextToken") and not managed.get("NextToken"))
            presence = (
                ResourcePresence.PRESENT
                if result["ActivationList"] or managed["InstanceInformationList"]
                else ResourcePresence.ABSENT
            )
        elif resource.kind == "kubernetes_node":
            _, name, uid = resource.provider_reference.split(":")
            response = await self.provider.workspace.request(
                operation, target, "GET", "/api/v1/nodes/" + quote(name, safe="")
            )
            if response.status_code == 404:
                presence = ResourcePresence.ABSENT
            elif (
                response.status_code == 200
                and response.json()["metadata"]["uid"] == uid
            ):
                presence = ResourcePresence.PRESENT
        elif resource.kind == "gateway_binding":
            request_id = resource.provider_reference.rsplit("/", 1)[1]
            for action, step in self.provider.meta.get("steps", {}).items():
                if (
                    action.startswith("wireguard-gateway-")
                    and step.get("request_id") == request_id
                ):
                    cleanup = self.provider.meta.get("steps", {}).get(
                        "cleanup-node-" + action.rsplit("-", 1)[1], {}
                    )
                    presence = ResourcePresence.PRESENT
                    if cleanup.get("cleaned"):
                        receipt = await self.provider.aws(
                            "ssm",
                            "get_command_invocation",
                            CommandId=cleanup["request_id"],
                            InstanceId=plan.hybrid["gateway"]["instance_id"],
                        )
                        require(
                            receipt["CommandId"] == cleanup["request_id"]
                            and receipt["InstanceId"]
                            == plan.hybrid["gateway"]["instance_id"]
                        )
                        if (
                            receipt.get("Status") == "Success"
                            and receipt.get("ResponseCode") == 0
                        ):
                            result = json.loads(
                                receipt.get("StandardOutputContent", "")
                            )
                            require(
                                result
                                == {
                                    "status": "gateway-peer-removed",
                                    "shared_gateway_preserved": True,
                                }
                            )
                            presence = ResourcePresence.ABSENT
        return ResourceObservation(
            presence,
            resource.provider_reference,
            None
            if presence is ResourcePresence.UNKNOWN
            else "exact original allocation observation",
            detail="Original resource identity or provider observation unavailable"
            if presence is ResourcePresence.UNKNOWN
            else "",
        )


async def fail_interrupted_listings(finalizer, context):
    """Called only while execute owns the original operation's dispatch lock.

    The previous serialized callback has ended. Its exact unfinished queries
    failed; they prove no absence and must be replaced by fresh provider reads.
    """
    await context.verify(require_active=True)
    lease = context.operation.grant.lease
    require(not context.record.is_terminal)
    allocation = context.operation.request.parameters["allocation_id"]
    async with context.owner.operation_connect() as connection:
        rows = await connection.fetch(
            "SELECT * FROM harness_provider_listing "
            "WHERE org_id=$1 AND workspace_id=$2 AND allocation_id=$3 "
            "AND state='in_progress'",
            lease.org_id,
            lease.workspace_id,
            allocation,
        )
        if not rows:
            return
        generation = await connection.fetchval(
            "SELECT generation FROM harness_allocation_epoch "
            "WHERE org_id=$1 AND workspace_id=$2 AND allocation_id=$3",
            lease.org_id,
            lease.workspace_id,
            allocation,
        )
        # A seal closes membership, not provider observations. Finalizer retries
        # can start a new listing after sealing; an interrupted one still needs
        # its exact native failure transition before another fresh listing.
        # Check every token before failing any; never adopt another operation
        # or an earlier grant, even when it targets this same allocation.
        for row in rows:
            require(
                (
                    row["operation_id"],
                    row["attempt_id"],
                    row["executor_id"],
                    row["fence_token"],
                    row["generation"],
                )
                == (
                    lease.operation_id,
                    lease.attempt_id,
                    lease.holder,
                    lease.fence_token,
                    generation if generation is not None else 0,
                )
                and row["provider"] in {"nebius", "aws"},
                "Interrupted listing does not belong to the current execution",
            )
        for row in rows:
            await finalizer.authority.fail_provider_enumeration(
                connection,
                lease,
                attempt=ProviderEnumeration(
                    row["query_id"], row["provider"], row["generation"]
                ),
            )


async def capture_failed_launch_membership(provider, rows, statuses):
    """Capture real owned handles before down; never reconstruct an empty past."""
    if (
        len(rows) != 1
        or rows[0]["operation_kind"] != "launch"
        or statuses != ["FAILED"]
    ):
        return
    inventory = await provider.inventory(fresh=True)
    if not any(inventory[k] for k in provider.kinds):
        return
    context, plan = provider.context, provider.plan
    finalizer = provider.finalizer()
    resources = await finalizer.discover(context.operation, context.target, plan, rows)
    require(bool(resources), "Failed launch ownership is unavailable")
    await context.verify()
    async with context.owner.operation_connect() as connection:
        await finalizer.authority.enumerate_resources(
            connection,
            context.operation.grant.lease,
            resources=tuple(resources.values()),
        )
    provider.meta["failed_launch_cleanup"] = {
        "request_id": rows[0]["request_id"],
        "membership": sorted(resources),
    }
    await provider.save()


def unused_cleanup_journal(rows):
    return tuple(
        sorted(
            tuple(
                row[key]
                for key in (
                    "idempotency_key",
                    "operation_id",
                    "org_id",
                    "workspace_id",
                    "operation_kind",
                    "cluster_name",
                    "request_id",
                )
            )
            for row in rows
        )
    )


async def unstarted_hybrid_absent(provider, *, inventory=None):
    """Prove no hybrid submission and fresh compute absence; preserve all journals."""
    context = provider.context
    if any(
        provider.meta.get(key)
        for key in (
            "steps",
            "activations",
            "nodes",
            "cleanup_node_names",
        )
    ):
        return False
    rows = await context.journal()
    bykind = {row["operation_kind"]: row for row in rows}
    if (
        len(bykind) != len(rows)
        or not {"launch", "delete_cluster"} <= set(bykind)
        or any(
            kind not in {"launch", "delete_cluster"}
            and not kind.startswith("cleanup-node-")
            for kind in bykind
        )
        or any(not bykind[kind]["request_id"] for kind in ("launch", "delete_cluster"))
        or any(
            row["request_id"]
            for kind, row in bykind.items()
            if kind.startswith("cleanup-node-")
        )
    ):
        return False
    expected = {
        step_key(context.record, step): step for step in admitted_steps(context.record)
    }
    journal = {row["idempotency_key"]: row for row in rows}
    async with context.owner.operation_connect() as connection:
        calls = await connection.fetch(
            "SELECT * FROM harness_provider_call_intent WHERE operation_id=$1",
            context.record.operation_id,
        )
        if {call["idempotency_key"] for call in calls} != {
            row["idempotency_key"] for row in rows
        }:
            return False
        for call in calls:
            step = expected.get(call["idempotency_key"])
            row = journal[call["idempotency_key"]]
            if (
                step is None
                or (call["org_id"], call["workspace_id"])
                != (provider.scope["org_id"], provider.scope["workspace_id"])
                or (call["provider"], call["operation_kind"], call["target"])
                != (step.provider, step.operation_kind, step.target)
                or (row["operation_kind"], row["cluster_name"])
                != (call["operation_kind"], call["target"])
            ):
                return False
        if await connection.fetchval(
            "SELECT EXISTS(SELECT 1 FROM harness_allocation_resource WHERE org_id=$1 AND workspace_id=$2 AND allocation_id=$3 AND (provider<>$4 OR kind<>ALL($5::text[])))",
            provider.scope["org_id"],
            provider.scope["workspace_id"],
            provider.scope["allocation_id"],
            provider.compute_provider,
            [kind for _, kind in provider.kinds.values()],
        ):
            return False
    proof = unused_cleanup_journal(rows)
    outcomes = {
        CallOutcome(call["outcome"].split(":", 1)[0]) if call["outcome"] else None
        for call in calls
    }
    effects_resolved = CallOutcome.ABSENT in outcomes and outcomes <= {
        CallOutcome.ABSENT,
        CallOutcome.SUCCEEDED,
    }
    # A prior request already proved these exact effects absent. The finalizer
    # independently rediscovers, enumerates and queries fresh inventory below;
    # repeating this earlier proof would consume its bounded request deadline.
    if (
        not effects_resolved
        and getattr(provider, "unused_cleanup_proof", None) != proof
    ):
        # A terminal down response alone is insufficient. Read both original
        # request outcomes and a fresh complete listing before closing a step.
        for kind in ("launch", "delete_cluster"):
            status, _ = await status_for(provider, bykind[kind])
            if status not in {"FAILED", "SUCCEEDED"}:
                return False
        if inventory is None:
            inventory = await provider.inventory(fresh=True)
        if any(inventory[kind] for kind in provider.kinds):
            return False
    # Provider instances live for one advisory-locked API invocation only.
    # Recheck journals, workloads and authority even when reusing that proof.
    async with context.owner.domain_connect() as connection:
        if await connection.fetchval(
            "SELECT EXISTS(SELECT 1 FROM controller_workload_submissions WHERE operation_id=$1 OR (org_id=$2 AND workspace_id=$3 AND allocation_id=$4))",
            context.record.operation_id,
            provider.scope["org_id"],
            provider.scope["workspace_id"],
            provider.scope["allocation_id"],
        ):
            return False
    await context.verify()
    provider.unused_cleanup_proof = proof
    return True


async def observe_unused_cleanup(provider, row):
    if row["request_id"] or not await unstarted_hybrid_absent(provider):
        return False
    await record_unused_cleanup(provider, row)
    return True


async def record_unused_cleanup(provider, row):
    await provider.context.runtime.observe(
        idempotency_key=row["idempotency_key"],
        outcome=CallOutcome.ABSENT,
        detail="No hybrid submission; original terminal down and fresh compute absence",
        provider_ref=None,
    )


async def reconcile_unstarted_hybrid(provider, observations):
    """Close failed startup without inventing historical resources or spend."""
    # Existing captured-membership and AWS two-request settlement paths retain
    # their own proof. Extend them only for an unused cleanup intent.
    if len(observations) == 2 and (
        provider.compute_provider != "nebius"
        or provider.meta.get("failed_launch_cleanup")
    ):
        return False, False
    byaction = {item["action"]: item for item in observations}
    launch, down = byaction.get("launch", {}), byaction.get("down", {})
    if (
        launch.get("status") not in {"FAILED", "SUCCEEDED"}
        or down.get("status") not in {"FAILED", "SUCCEEDED"}
        or (launch["status"] == "SUCCEEDED" and not launch.get("observed"))
        or (down["status"] == "SUCCEEDED" and not down.get("observed"))
        or any(
            item["status"] != "ABSENT"
            for name, item in byaction.items()
            if name not in {"launch", "down"}
        )
        or (launch["status"] == "SUCCEEDED" and len(observations) == 2)
        or not await unstarted_hybrid_absent(provider)
    ):
        return False, False
    if launch["status"] == "FAILED" and not provider.meta.get(
        "unstarted_hybrid_cost_unknown"
    ):
        provider.meta["unstarted_hybrid_cost_unknown"] = True
        await provider.save()
    changed = False
    for row in await provider.context.journal():
        action = (
            "down"
            if row["operation_kind"] == "delete_cluster"
            else row["operation_kind"]
        )
        if byaction[action]["status"] != "FAILED":
            continue
        async with provider.context.owner.operation_connect() as connection:
            call = await read_call(connection, idempotency_key=row["idempotency_key"])
        if call.outcome is CallOutcome.ABSENT:
            continue
        require(call.outcome is None, "Original failed request outcome changed")
        await provider.context.runtime.observe(
            idempotency_key=row["idempotency_key"],
            outcome=CallOutcome.ABSENT,
            detail="Original terminal failed request; no hybrid submission and fresh compute absence",
            provider_ref=None,
        )
        changed = True
    return True, changed


async def reconcile_failed_launch(provider, observations):
    """Resolve an actual failed launch only after its captured allocation is gone."""
    captured = provider.meta.get("failed_launch_cleanup")
    if not captured or len(observations) != 2:
        return False, False
    launch, down = observations
    if (
        launch["action"] != "launch"
        or launch["status"] != "FAILED"
        or launch["request_id"] != captured.get("request_id")
        or down["action"] != "down"
        or down["status"] != "SUCCEEDED"
        or not down["observed"]
    ):
        return False, False
    context = provider.context
    finalizer = provider.finalizer()
    resources = await finalizer.known(
        context.operation.grant.lease,
        context.operation.request.parameters["allocation_id"],
    )
    require(
        bool(resources) and sorted(resources) == captured.get("membership"),
        "Failed launch original membership changed",
    )
    inventory = await provider.inventory(fresh=True)
    if any(inventory[k] for k in provider.kinds):
        return False, False
    rows = await context.journal()
    require(
        [row["operation_kind"] for row in rows] == ["launch", "delete_cluster"]
        and rows[0]["request_id"] == captured["request_id"]
        and rows[1]["request_id"] == down["request_id"],
        "Failed launch original requests changed",
    )
    await context.verify()
    async with context.owner.operation_connect() as connection:
        call = await read_call(connection, idempotency_key=rows[0]["idempotency_key"])
    require(call is not None, "Original launch intent is unavailable")
    if call.outcome is CallOutcome.ABSENT:
        return True, False
    require(call.outcome is None, "Original launch outcome changed")
    await context.runtime.observe(
        idempotency_key=rows[0]["idempotency_key"],
        outcome=CallOutcome.ABSENT,
        detail="Terminal failed launch and captured owned provider allocation absent",
        provider_ref=None,
    )
    return True, True


async def reconcile_failed_step(provider, observations):
    """Resolve failed hybrid effects only after their entire allocation is gone.

    A successful launch can be followed by failed node or gateway setup. The
    original terminal request remains FAILED; ABSENT describes its cleaned-up
    effects, never successful execution or an invented provider response. The
    original down may itself fail (for example, an already removed cluster),
    but its failure alone is never evidence that owned resources are absent.
    """
    if (
        not observations
        or observations[0]["action"] != "launch"
        or observations[0]["status"] != "SUCCEEDED"
        or not observations[0]["observed"]
    ):
        return False, False
    failed = [item for item in observations if item["status"] == "FAILED"]
    if not failed or any(
        item["action"] != "down"
        and not item["action"].startswith(
            ("wireguard-node-", "wireguard-gateway-", "join-node-", "finalize-node-")
        )
        for item in failed
    ):
        return False, False
    # A join may partially register a node. Its original cleanup must first
    # verify Node absence while the original activation still identifies it,
    # then remove the gateway peer and SSM registration. Do not infer that
    # sequence from empty compute inventory or erased activation metadata.
    joined = (
        {
            item["action"].rsplit("-", 1)[1]
            for item in observations
            if item["action"].startswith(("join-node-", "finalize-node-"))
        }
        | set(provider.meta.get("activations", {}))
        | set(provider.meta.get("nodes", {}))
    )
    cleaned = {
        item["action"].rsplit("-", 1)[1]
        for item in observations
        if item["action"].startswith("cleanup-node-") and item["observed"]
    }
    if not joined <= cleaned:
        return False, False
    if not any(
        item["action"] == "down" and (item["status"] == "FAILED" or item["observed"])
        for item in observations
    ) or any(
        item["status"] != "FAILED"
        and (item["status"] != "SUCCEEDED" or not item["observed"])
        for item in observations
    ):
        return False, False
    context, plan = provider.context, provider.plan
    rows = await context.journal()
    require(
        len(rows) == len(observations)
        and all(
            bool(row["request_id"])
            and row["request_id"] == item["request_id"]
            and row["operation_kind"]
            == ("delete_cluster" if item["action"] == "down" else item["action"])
            for row, item in zip(rows, observations, strict=True)
        ),
        "Original failed bootstrap requests changed",
    )
    # A prior GET may have settled the failed effects before finalization timed
    # out. The finalizer below still independently rediscovers and observes every
    # resource; repeating this earlier proof would consume its request budget.
    await context.verify()
    async with context.owner.operation_connect() as connection:
        failed_calls = [
            await read_call(connection, idempotency_key=row["idempotency_key"])
            for row, item in zip(rows, observations, strict=True)
            if item["status"] == "FAILED"
        ]
    if all(
        call is not None and call.outcome is CallOutcome.ABSENT for call in failed_calls
    ):
        return True, False
    finalizer = provider.finalizer()
    # discover includes retained provider IDs, activations, nodes and gateway
    # bindings. Empty listings alone must not manufacture historical ownership.
    resources = await finalizer.discover(context.operation, context.target, plan, rows)
    if not resources:
        return False, False
    observed = await finalizer.observe_resources(
        context.operation, context.target, plan, resources.values()
    )
    if (
        len(observed) != len(resources)
        or {resource.resource_id for resource, _ in observed} != set(resources)
        or any(
            resource != resources.get(resource.resource_id)
            or value.queried_by != resource.provider_reference
            or value.presence is not ResourcePresence.ABSENT
            for resource, value in observed
        )
    ):
        return False, False
    await context.verify()
    changed = False
    for row, item in zip(rows, observations, strict=True):
        if item["status"] != "FAILED":
            continue
        async with context.owner.operation_connect() as connection:
            call = await read_call(connection, idempotency_key=row["idempotency_key"])
        require(call is not None, "Original failed bootstrap intent is unavailable")
        if call.outcome is CallOutcome.ABSENT:
            continue
        require(call.outcome is None, "Original failed bootstrap outcome changed")
        await context.runtime.observe(
            idempotency_key=row["idempotency_key"],
            outcome=CallOutcome.ABSENT,
            detail="Terminal failed bootstrap; original owned allocation observed absent",
            provider_ref=None,
        )
        changed = True
    return True, changed


async def execute(context, action, *, provider_type=None):
    if action is not None:
        require(allowed_action(action))
    plan = Plan.read(context.operation, context.target)
    sky = SkyPilot(
        settings.superplane_direct_skypilot_url,
        settings.superplane_direct_skypilot_token_file,
        client=httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False),
    )
    provider = (provider_type or IssueNebiusProvider)(context, sky, plan)
    provider._node_documents = {}
    provider._node_preparation_attempted = False
    finalizer = provider.finalizer()
    try:
        async with context.owner.operation_connect() as lock:
            key = "harness-provider-dispatch:" + context.record.operation_id
            require(
                await lock.fetchval(
                    "SELECT pg_try_advisory_lock(hashtextextended($1,0))", key
                ),
                "Original issue execution call is already active",
            )
            try:
                await provider.load()
                if action is not None:
                    if action.startswith("cleanup-node-"):
                        # Cleanup may need several original SSM/Node absence
                        # reads before recording its intent. Keep that finite
                        # preparation and submission joined under this lock.
                        await complete_submission(
                            lambda: submit(provider, action),
                            deadline=min(
                                context.operation.grant.lease.expires_at,
                                plan.operation_deadline(context.operation),
                            ),
                        )
                    else:
                        await submit(provider, action)
                observations = []
                newly_observed = False
                finalized_nodes = []
                for row in await context.journal():
                    status, result = await timed_observation(
                        provider, row, "provider-status", status_for(provider, row)
                    )
                    observations.append(
                        {
                            "action": "down"
                            if row["operation_kind"] == "delete_cluster"
                            else row["operation_kind"],
                            "request_id": row["request_id"],
                            "status": status,
                        }
                    )
                    changed = await timed_observation(
                        provider,
                        row,
                        "native-observation",
                        observe(provider, row, status, result),
                    )
                    newly_observed = newly_observed or bool(changed)
                    async with context.owner.operation_connect() as connection:
                        confirmed = await read_call(
                            connection, idempotency_key=row["idempotency_key"]
                        )
                    observations[-1]["observed"] = bool(
                        confirmed and confirmed.outcome is CallOutcome.SUCCEEDED
                    )
                    if (
                        not changed
                        and observations[-1]["observed"]
                        and row["operation_kind"].startswith("finalize-node-")
                    ):
                        finalized_nodes.append(
                            int(row["operation_kind"].rsplit("-", 1)[1])
                        )
                failed_cleaned, failure_changed = await provider.reconcile_failure(
                    observations
                )
                newly_observed = newly_observed or failure_changed
                if (
                    action is None
                    and not newly_observed
                    and observations
                    and (
                        failed_cleaned
                        or (
                            all(item["observed"] for item in observations)
                            and len(observations) == len(admitted_steps(context.record))
                        )
                    )
                ):

                    async def finish_cleanup():
                        await fail_interrupted_listings(finalizer, context)
                        assessment = await finalizer(context.operation.grant, {})
                        if assessment is not None and assessment.may_mark_released:
                            from app.services.direct_settlement import settle

                            await settle(
                                context,
                                state=OperationState.FAILED
                                if failed_cleaned
                                else OperationState.SUCCEEDED,
                                detail="Failed hybrid execution; original owned allocation observed absent"
                                if failed_cleaned
                                else "Compute allocation and hybrid dependencies observed absent",
                            )

                    await complete_submission(
                        finish_cleanup,
                        deadline=min(
                            context.operation.grant.lease.expires_at,
                            plan.operation_deadline(context.operation),
                        ),
                    )
                node_observations = {}
                if context.target.get("membership_credential") is not None:
                    from app.services.management_nodes import (
                        observations as observe_nodes,
                        prepare,
                    )

                    # A serving CSR may arrive after finalize was observed.
                    # Keep the same original-node preparation on live GETs,
                    # never on teardown or after the operation has closed.
                    if (
                        action is None
                        and finalized_nodes
                        and not provider._node_preparation_attempted
                        and not context.record.is_terminal
                        and not getattr(context, "settled", False)
                        and not any(
                            item["action"] == "down"
                            or item["action"].startswith("cleanup-node-")
                            for item in observations
                        )
                        and not await lock.fetchval(
                            "SELECT EXISTS (SELECT 1 FROM harness_provider_call_intent "
                            "WHERE operation_id=$1 AND (operation_kind='delete_cluster' "
                            "OR operation_kind LIKE 'cleanup-node-%'))",
                            context.record.operation_id,
                        )
                    ):
                        await context.verify(require_active=True)
                        # Rotate the late-CSR check across original nodes. Do
                        # not multiply preparation work by the allocation size.
                        cursor = provider.meta.get("node_preparation_cursor", 0)
                        index = finalized_nodes[cursor % len(finalized_nodes)]
                        await prepare(provider, index)
                        provider.meta["node_preparation_cursor"] = (cursor + 1) % len(
                            finalized_nodes
                        )
                        await provider.save()
                    node_observations = {
                        "node_observations": await observe_nodes(provider)
                    }
                from app.services.hybrid_setup_progress import snapshot

                return {
                    **node_observations,
                    "deployment_id": str(context.intent.id),
                    **(
                        {"management_namespace": True}
                        if context.target.get("membership_credential") is not None
                        else {}
                    ),
                    "operation_id": context.record.operation_id,
                    "cluster_name": plan.cluster_name,
                    "requests": observations,
                    "workload_kind": context.intent.workload_kind,
                    "operation_state": ("failed" if failed_cleaned else "succeeded")
                    if getattr(context, "settled", False)
                    else context.record.state.value,
                    "cleanup_confirmed": bool(getattr(context, "settled", False)),
                    "budget_released": bool(getattr(context, "budget_released", False)),
                    "target": {
                        k: context.target["registered_binding"][k]
                        for k in (
                            "cluster_arn",
                            "endpoint",
                            "namespace",
                            "region",
                            "credential_reference_id",
                            "role_arn",
                        )
                    },
                    "workload": provider.workspace.approved_workload(
                        context.operation, context.target, plan
                    ),
                    "nodes": list(provider.meta.get("nodes", {}).values()),
                    "setup_progress": snapshot(
                        provider.meta,
                        observations,
                        plan.data["node_count"],
                        routed="remote_pod_cidr" in plan.hybrid,
                    ),
                    **(
                        {"compute_connection": plan.data["compute_connection"]}
                        if "compute_connection" in plan.data
                        else {
                            "compute": {
                                "provider": provider.compute_provider,
                                "region": provider.compute_region,
                                "account_id": plan.data["provider_account_id"],
                            }
                        }
                    ),
                    "next_actions": [
                        s.operation_kind
                        for s in admitted_steps(context.record)
                        if s.operation_kind
                        not in {r["operation_kind"] for r in await context.journal()}
                    ],
                }
            finally:
                await lock.execute(
                    "SELECT pg_advisory_unlock(hashtextextended($1,0))", key
                )
    finally:
        from app.services.management_nodes import close

        try:
            await close(context)
        finally:
            await sky.aclose()


async def provider_private_routes(provider, inventory):
    """Preserve actual allocation peers when a management route covers them."""
    hybrid = provider.plan.hybrid
    allowed = [ipaddress.IPv4Network(c) for c in hybrid["allowed_cidrs"]]
    peers = {
        str(address)
        for instance in inventory["instances"]
        for raw in instance["addresses"]
        if (address := ipaddress.ip_address(raw)).version == 4
        and address.is_private
        and any(address in network for network in allowed)
    }
    if not peers:
        return []
    require(len(peers) <= 64, "Provider peer address inventory exceeds its bound")
    # A peer /32 may preserve provider traffic, but must not hide an actual
    # management destination. Use current EKS DNS and all signed gateway aliases.
    destinations = {
        hybrid["gateway"]["tunnel_ip"],
        hybrid["gateway"]["endpoint"],
        *(node["gateway_vpc_ip"] for node in hybrid["nodes"]),
        *(node["node_tunnel_ip"] for node in hybrid["nodes"]),
    }
    try:
        answers = await asyncio.to_thread(
            socket.getaddrinfo,
            urlsplit(provider.plan.data["endpoint"]).hostname,
            443,
            socket.AF_INET,
            socket.SOCK_STREAM,
        )
    except OSError:
        raise OperationRefused(
            "EKS API addresses unavailable for provider peer routing"
        ) from None
    require(answers, "EKS API addresses unavailable for provider peer routing")
    destinations.update(answer[4][0] for answer in answers)
    require(
        peers.isdisjoint(destinations),
        "Provider peer address collides with an actual management destination",
    )
    return sorted(peers)


async def submit(provider, action):
    context, plan = provider.context, provider.plan
    kind = "delete_cluster" if action == "down" else action
    rows = await context.journal()
    existing = next((r for r in rows if r["operation_kind"] == kind), None)
    if existing is not None:
        if kind.startswith("wireguard-node-"):
            await resume_missing_wireguard(provider, existing)
        return
    steps = admitted_steps(context.record)
    selected = next((s for s in steps if s.operation_kind == kind), None)
    require(selected is not None, "Requested hybrid action is not approved")
    # Original issue advances a single confirmed prefix. A lost response never
    # creates a fresh intent or a different provider request.
    async with context.owner.operation_connect() as connection:
        for previous in steps:
            if previous == selected or kind == "delete_cluster":
                break
            if (
                kind.startswith("cleanup-node-")
                and previous.operation_kind != "delete_cluster"
                and not previous.operation_kind.startswith("cleanup-node-")
            ):
                continue
            call = await read_call(
                connection, idempotency_key=step_key(context.record, previous)
            )
            if (
                kind.startswith("cleanup-node-")
                and previous.operation_kind == "delete_cluster"
                and call is not None
                and call.outcome in {None, CallOutcome.ABSENT}
            ):
                down = [r for r in rows if r["operation_kind"] == "delete_cluster"]
                require(
                    len(down) == 1
                    and down[0]["idempotency_key"] == call.idempotency_key
                    and down[0]["operation_id"] == context.record.operation_id
                    and down[0]["cluster_name"] == call.target
                    and bool(down[0]["request_id"]),
                    "Original failed down request is unavailable",
                )
                status, _ = await status_for(provider, down[0])
                require(
                    status == "FAILED", "Original down request is not terminal failed"
                )
                # This only permits the existing cleanup branch below to check
                # fresh complete compute absence before any mutation. The failed
                # down remains unresolved until the full resource finalizer.
                continue
            require(
                call is not None
                and (
                    call.outcome is CallOutcome.SUCCEEDED
                    or kind.startswith("cleanup-node-")
                    and previous.operation_kind.startswith("cleanup-node-")
                    and call.outcome is CallOutcome.ABSENT
                ),
                "Observe the preceding original action before advancing",
            )
        require(
            await read_call(
                connection, idempotency_key=step_key(context.record, selected)
            )
            is None,
            "Original provider intent is unresolved",
        )
    await context.verify()
    if kind == "delete_cluster":
        rows = await context.journal(source=True)
        require(
            any(row["operation_kind"] == "launch" for row in rows),
            "Original launch has not been attempted",
        )
        statuses = []
        for row in rows:
            status, _ = await status_for(provider, row)
            statuses.append(status)
            require(
                status not in ACTIVE and status != "UNKNOWN",
                "An original provider request is still active or unresolved",
            )
        await provider.capture_before_down(rows, statuses)
    if kind == "launch":
        await provider.cloud(context.operation, plan)
        await provider.workspace.verify(context.operation, context.target)
        inventory = await provider.inventory()
        require(
            not any(inventory[k] for k in provider.kinds),
            "Original compute allocation already exists",
        )
    elif kind == "delete_cluster" and plan.native_aws:
        # The exact native Sky handle owns teardown even before EC2 discovery
        # can return instance metadata. This path proves no resource absence.
        inventory = None
    else:
        inventory = await provider.inventory(fresh=kind.startswith("cleanup-node-"))
    index = (
        None if kind in {"launch", "delete_cluster"} else int(kind.rsplit("-", 1)[1])
    )
    if index is not None and not kind.startswith("cleanup-node-"):
        instance = provider.allocated(index)
        current = [i for i in inventory["instances"] if i["id"] == instance]
        require(
            len(current) == 1 and current[0]["state"] == "RUNNING",
            "Original allocated instance is not running",
        )
        # The maintained node helper preserves these exact physical peer routes
        # before adding WireGuard; neither the signed tunnel scope nor the
        # provider allocation changes. Later steps retain the same collision check.
        provider.private_route_ips = await provider_private_routes(provider, inventory)
    unused_cleanup = False
    if kind.startswith("cleanup-node-"):
        require(
            not any(inventory[k] for k in provider.kinds),
            "Observe complete compute resource deletion before hybrid cleanup",
        )
        if context.target.get("membership_credential") is not None:
            from app.services.management_nodes import delete

            await delete(provider, index)
        node = provider.meta.get("nodes", {}).get(str(index))
        if not node and provider.meta.get("activations", {}).get(str(index), {}).get(
            "activation_id"
        ):
            managed = await provider.managed(index)
            if managed is not None:
                node = {"name": managed["InstanceId"]}
                provider.meta.setdefault("cleanup_node_names", {})[str(index)] = node[
                    "name"
                ]
                await provider.save()
            else:
                # A failed join may have registered before losing its response.
                # Empty SSM now is not proof that it never created a Node. Before
                # erasing the activation, require its actual unused counter.
                aid = provider.meta["activations"][str(index)]["activation_id"]
                answer = await provider.aws(
                    "ssm",
                    "describe_activations",
                    Filters=[{"FilterKey": "ActivationIds", "FilterValues": [aid]}],
                    MaxResults=5,
                )
                entries = answer.get("ActivationList")
                require(
                    not answer.get("NextToken")
                    and isinstance(entries, list)
                    and len(entries) == 1
                    and entries[0].get("ActivationId") == aid
                    and type(entries[0].get("RegistrationsCount")) is int
                    and entries[0]["RegistrationsCount"] == 0,
                    "Original node registration absence is unresolved",
                )
        if node:
            response = await provider.workspace.request(
                context.operation,
                context.target,
                "GET",
                "/api/v1/nodes/" + node["name"],
            )
            require(
                response.status_code == 404,
                "Delete the original UID-bound Kubernetes node before hybrid cleanup",
            )
        unused_cleanup = await unstarted_hybrid_absent(provider, inventory=inventory)
        if not unused_cleanup:
            # Missing gateway prerequisites must fail before a new cleanup
            # intent is committed. Existing uncertain intents remain intact.
            gateway_command(plan, provider.scope, provider.meta, index, remove=True)
    await complete_submission(
        lambda: submit_recorded(
            provider, selected, index, unused_cleanup=unused_cleanup
        ),
        deadline=min(
            context.operation.grant.lease.expires_at,
            plan.operation_deadline(context.operation),
        ),
    )


async def resume_missing_wireguard(provider, row):
    """Retry a refused submission using its original, still-valid request ID."""
    status, _ = await status_for(provider, row)
    if status != "NOT_FOUND":
        return
    context, plan = provider.context, provider.plan
    kind = row["operation_kind"]
    handle = provider.meta["steps"][kind]["handle"]
    require(time.time() < handle["deadline"], "Original node request deadline expired")
    async with context.owner.operation_connect() as connection:
        call = await read_call(connection, idempotency_key=row["idempotency_key"])
    require(call is not None and call.outcome is None, "Original node intent differs")
    await context.verify()
    inventory = await provider.inventory(fresh=True)
    index = int(kind.rsplit("-", 1)[1])
    require(
        any(
            i["id"] == provider.allocated(index) and i["state"] == "RUNNING"
            for i in inventory["instances"]
        ),
        "Original allocated instance is not running",
    )
    provider.private_route_ips = await provider_private_routes(provider, inventory)
    payload = await node_input(provider, call, index)
    expected = provider.backend.hybrid_handle(
        provider.scope,
        provider.allocated(index),
        "hybrid_wireguard",
        payload["action"],
        row["request_id"],
        handle["deadline"],
    )
    require(expected == handle, "Original node request differs")
    await context.verify()
    # The backend atomically reconciles this exact ID; never create another intent.
    await complete_submission(
        lambda: provider.backend.submit_hybrid_action(
            provider.scope,
            provider.allocated(index),
            "hybrid_wireguard",
            payload,
            request_id=row["request_id"],
            deadline=handle["deadline"],
        ),
        deadline=min(
            context.operation.grant.lease.expires_at,
            plan.operation_deadline(context.operation),
            datetime.fromtimestamp(handle["deadline"], UTC),
        ),
    )


async def submit_recorded(provider, selected, index, *, unused_cleanup=False):
    context, plan = provider.context, provider.plan
    kind = selected.operation_kind
    call = await context.runtime.record_intent(
        idempotency_key=step_key(context.record, selected),
        provider=selected.provider,
        operation_kind=kind,
        target=selected.target,
    )
    if kind == "launch":
        async with context.owner.domain_connect() as connection:
            require(
                await connection.fetchval(
                    "INSERT INTO controller_capacity(org_id,workspace_id,cluster_name,state) VALUES($1,$2,$3,'creating') ON CONFLICT DO NOTHING RETURNING cluster_name",
                    call.org_id,
                    call.workspace_id,
                    plan.cluster_name,
                ),
                "Capacity journal already exists",
            )
    await provider.remember(call, plan)
    await context.verify()
    if kind in {"launch", "delete_cluster"}:
        if kind == "launch":
            body = {
                "task": plan.task(context.operation),
                "cluster_name": plan.cluster_name,
                "retry_until_up": False,
                "down": True,
                "idle_minutes_to_autostop": 0,
                "env_vars": plan.request_environment,
                "override_skypilot_config": provider.launch_config(),
            }
        else:
            body = {
                "cluster_name": plan.cluster_name,
                "purge": False,
                "env_vars": plan.request_environment,
            }
        request_id = await provider.sky.submit(
            "/launch" if kind == "launch" else "/down", body
        )
        await provider.remember(call, plan, request_id, provider.compute_region)
        provider.observation = None
        return
    if kind.startswith(("wireguard-gateway-", "cleanup-node-")):
        if kind.startswith("cleanup-node-"):
            rows = await context.journal()
            row = next(
                row for row in rows if row["idempotency_key"] == call.idempotency_key
            )
            if unused_cleanup:
                # Preflight proved absence before this no-effect intent. The
                # only journal addition is the cleanup row just remembered.
                await record_unused_cleanup(provider, row)
                provider.unused_cleanup_proof = unused_cleanup_journal(rows)
                return
        await gateway_submit(
            provider, call, index, remove=kind.startswith("cleanup-node-")
        )
        return
    payload = await node_input(provider, call, index)
    script = "hybrid_wireguard" if kind.startswith("wireguard-node-") else "hybrid_node"
    deadline = int(
        min(
            plan.operation_deadline(context.operation),
            datetime.now(UTC) + timedelta(seconds=900),
        ).timestamp()
    )
    request_id = str(uuid.uuid4())
    handle = provider.backend.hybrid_handle(
        provider.scope,
        provider.allocated(index),
        script,
        payload["action"],
        request_id,
        deadline,
    )
    # Persist the preselected native SkyPilot request ID before submission. The
    # backend reconciles this same ID and does not enqueue it twice.
    provider.meta.setdefault("steps", {})[kind] = {
        "handle": handle,
        "request_id": request_id,
    }
    await provider.save()
    await provider.remember(call, plan, request_id, provider.compute_region)
    await provider.backend.submit_hybrid_action(
        provider.scope,
        provider.allocated(index),
        script,
        payload,
        request_id=request_id,
        deadline=deadline,
    )


async def node_input(provider, call, index):
    plan, scope = provider.plan, provider.scope
    h = plan.hybrid
    gateway = h["gateway"]
    node = h["nodes"][index]
    if call.operation_kind.startswith("wireguard-node-"):
        return {
            "operation_id": scope["operation_id"],
            "role": "node",
            "action": "add",
            **{key: node[key] for key in ("gateway_vpc_ip", "node_tunnel_ip")},
            "gateway_vpc_cidr": gateway["vpc_cidr"],
            "gateway_public_key": gateway["public_key"],
            "gateway_tunnel_ip": gateway["tunnel_ip"],
            "gateway_endpoint": gateway["endpoint"],
            "port": gateway["port"],
            "allowed_cidrs": h["allowed_cidrs"],
            **(
                {"provider_private_ips": provider.private_route_ips}
                if getattr(provider, "private_route_ips", None)
                else {}
            ),
            **(
                {"private_api_dns": h["private_api_dns"]}
                if "private_api_dns" in h
                else {}
            ),
        }
    common = {
        "operation_id": scope["operation_id"],
        "gateway_node_ip": node["gateway_vpc_ip"],
        "gateway_vpc_cidr": gateway["vpc_cidr"],
        "network_mode": "wireguard-dnat",
        "eks_remote_node_cidrs": h["eks_remote_node_cidrs"],
        "region": plan.cluster_region,
        "nodeadm_validation_skips": h["nodeadm_validation_skips"],
    }
    if call.operation_kind.startswith("finalize-node-"):
        managed = await provider.managed(index)
        require(managed is not None, "Original SSM registration is not yet available")
        return {
            **common,
            "action": "finalize",
            "managed_node_id": managed["InstanceId"],
        }
    expected_gpus = await provider.expected_gpus(index)
    activation = await create_activation(provider, call, index)
    return {
        **common,
        "action": "join",
        "cluster_name": plan.data["cluster_arn"].rsplit("/", 1)[1],
        "activation_id": activation["ActivationId"],
        "activation_code": activation["ActivationCode"],
        "nodeadm_sha256": h["nodeadm_sha256"],
        "expected_gpus": expected_gpus,
    }


async def create_activation(provider, call, index):
    entries = provider.meta.setdefault("activations", {})
    require(
        str(index) not in entries,
        "Original activation intent exists; do not create another",
    )
    instance = provider.allocated(index)
    tags = {
        "superplane-org": provider.scope["org_id"],
        "superplane-workspace": provider.scope["workspace_id"],
        "superplane-operation": provider.scope["operation_id"],
        "superplane-allocation": provider.scope["allocation_id"],
        "superplane-instance": instance,
    }
    name = (
        "sp-"
        + hashlib.sha256(
            json.dumps([provider.scope, instance], sort_keys=True).encode()
        ).hexdigest()[:32]
    )
    entries[str(index)] = {
        "state": "creating",
        "name": name,
        "tags": tags,
        "instance_id": instance,
        "step_key": call.idempotency_key,
    }
    await provider.save()
    result = await provider.aws(
        "ssm",
        "create_activation",
        IamRole=provider.plan.hybrid["role_arn"].rsplit("/", 1)[1],
        RegistrationLimit=1,
        ExpirationDate=provider.plan.operation_deadline(provider.context.operation),
        DefaultInstanceName=name,
        Tags=[{"Key": k, "Value": v} for k, v in tags.items()],
    )
    require(
        str(uuid.UUID(result["ActivationId"])) == result["ActivationId"]
        and isinstance(result["ActivationCode"], str)
        and 1 <= len(result["ActivationCode"]) <= 256
    )
    entries[str(index)].update(activation_id=result["ActivationId"], state="created")
    await provider.save()
    return result


def gateway_command(plan, scope, metadata, index, *, remove, pod_cidr=None):
    """Build the reviewed exact gateway command for execution and receipt checks."""
    from superplane_executor.nebius_backend import SCRIPT_DIGESTS

    h = plan.hybrid
    gateway = h["gateway"]
    original = (
        metadata.get("steps", {}).get(f"wireguard-node-{index}", {}).get("result", {})
    )
    public_key = original.get("node_public_key")
    require(
        isinstance(public_key, str)
        and len(base64.b64decode(public_key, validate=True)) == 32,
        "Original WireGuard node key unavailable",
    )
    payload = {
        "operation_id": scope["operation_id"],
        "role": "gateway",
        "action": "remove" if remove else "add",
        **{key: h["nodes"][index][key] for key in ("gateway_vpc_ip", "node_tunnel_ip")},
        "gateway_vpc_cidr": gateway["vpc_cidr"],
        "node_public_key": public_key,
        "gateway_eni_mac": h["nodes"][index].get("gateway_interface", gateway)[
            "eni_mac"
        ],
    }
    if pod_cidr is not None:
        require(not remove and "remote_pod_cidr" in h)
        payload.update(
            action="route", pod_cidr=pod_cidr, remote_pod_cidr=h["remote_pod_cidr"]
        )
    import superplane_executor

    code = (
        Path(superplane_executor.__file__).parent
        / "hybrid_scripts"
        / "hybrid_wireguard.py"
    ).read_bytes()
    require(hashlib.sha256(code).hexdigest() == SCRIPT_DIGESTS["hybrid_wireguard"])
    boot = (
        "import base64;exec(compile(base64.b64decode("
        + repr(base64.b64encode(code).decode())
        + "),'<reviewed-gateway-step>','exec'))"
    )
    command = (
        "printf %s "
        + shlex.quote(base64.b64encode(json.dumps(payload).encode()).decode())
        + " | base64 -d | sudo -n python3 -I -c "
        + shlex.quote(boot)
    )
    return command, payload


async def gateway_submit(provider, call, index, *, remove):
    command, payload = gateway_command(
        provider.plan, provider.scope, provider.meta, index, remove=remove
    )
    gateway = provider.plan.hybrid["gateway"]
    provider.meta.setdefault("steps", {})[call.operation_kind] = {
        "gateway_instance_id": gateway["instance_id"],
        "action": payload["action"],
        "node_public_key": payload["node_public_key"],
    }
    await provider.save()
    result = await provider.aws(
        "ssm",
        "send_command",
        InstanceIds=[gateway["instance_id"]],
        DocumentName="AWS-RunShellScript",
        Parameters={"commands": [command], "executionTimeout": ["120"]},
        TimeoutSeconds=120,
        Comment="ADP original hybrid operation " + provider.scope["operation_id"],
    )
    request_id = result["Command"]["CommandId"]
    require(str(uuid.UUID(request_id)) == request_id)
    provider.meta["steps"][call.operation_kind]["request_id"] = request_id
    await provider.save()
    await provider.remember(
        call, provider.plan, request_id, provider.plan.cluster_region
    )


async def prepare_pod_route(provider, index):
    """Complete the original finalize step only after its gateway route receipt."""
    from app.services.management_nodes import pod_range

    binding = await pod_range(provider, index)
    if binding is None:
        return False
    entries = provider.meta.setdefault("pod_routes", {})
    saved = entries.get(str(index))
    require(
        saved is None or saved["binding"] == binding,
        "Original Cilium Pod assignment changed",
    )
    import ipaddress

    for key, other in entries.items():
        if key != str(index):
            require(
                not ipaddress.IPv4Network(binding["pod_cidr"]).overlaps(
                    ipaddress.IPv4Network(other["binding"]["pod_cidr"])
                ),
                "Original nodes have overlapping Pod ranges",
            )
    if saved is None:
        saved = {"binding": binding}
        entries[str(index)] = saved
        await provider.save()
    gateway = provider.plan.hybrid["gateway"]
    if not saved.get("request_id"):
        command, _ = gateway_command(
            provider.plan,
            provider.scope,
            provider.meta,
            index,
            remove=False,
            pod_cidr=binding["pod_cidr"],
        )
        # The host journals ownership before adding the exact idempotent peer
        # prefix and route. Retrying a lost SendCommand response cannot reassign
        # another peer or replace a route, even when the first command succeeded.
        result = await provider.aws(
            "ssm",
            "send_command",
            InstanceIds=[gateway["instance_id"]],
            DocumentName="AWS-RunShellScript",
            Parameters={"commands": [command], "executionTimeout": ["120"]},
            TimeoutSeconds=120,
            Comment="ADP original hybrid Pod route "
            + provider.scope["operation_id"]
            + ":"
            + str(index),
        )
        request_id = result["Command"]["CommandId"]
        require(str(uuid.UUID(request_id)) == request_id)
        saved["request_id"] = request_id
        await provider.save()
        return False
    try:
        result = await provider.aws(
            "ssm",
            "get_command_invocation",
            CommandId=saved["request_id"],
            InstanceId=gateway["instance_id"],
        )
    except Exception as exc:
        if (
            getattr(exc, "response", {}).get("Error", {}).get("Code")
            == "InvocationDoesNotExist"
        ):
            return False
        raise
    require(
        result["CommandId"] == saved["request_id"]
        and result["InstanceId"] == gateway["instance_id"]
    )
    if result["Status"] in {"Pending", "InProgress", "Delayed"}:
        return False
    require(
        result["Status"] == "Success" and result["ResponseCode"] == 0,
        "Original gateway Pod route failed",
    )
    output = result.get("StandardOutputContent", "")
    require(len(output) <= 16384)
    require(
        json.loads(output)
        == {"status": "gateway-pod-route-configured", "pod_cidr": binding["pod_cidr"]},
        "Gateway Pod route receipt differs",
    )
    saved["configured"] = True
    await provider.save()
    return True


async def status_for(provider, row):
    async with provider.execution_pool.acquire() as connection:
        call = await read_call(connection, idempotency_key=row["idempotency_key"])
    if call and call.outcome is CallOutcome.SUCCEEDED:
        return "SUCCEEDED", None
    if row["operation_kind"].startswith("cleanup-node-"):
        if call and call.outcome is CallOutcome.ABSENT:
            return "ABSENT", None
        if not row["request_id"] and await observe_unused_cleanup(provider, row):
            return "ABSENT", None
    if not row["request_id"]:
        return "UNKNOWN", None
    kind = row["operation_kind"]
    if kind in {"launch", "delete_cluster"}:
        return await provider.sky.status(row["request_id"]), None
    step = provider.meta.get("steps", {}).get(kind, {})
    require(step.get("request_id") == row["request_id"])
    if kind.startswith(("wireguard-gateway-", "cleanup-node-")):
        try:
            result = await provider.aws(
                "ssm",
                "get_command_invocation",
                CommandId=row["request_id"],
                InstanceId=provider.plan.hybrid["gateway"]["instance_id"],
            )
        except Exception as exc:
            if (
                getattr(exc, "response", {}).get("Error", {}).get("Code")
                == "InvocationDoesNotExist"
            ):
                return "PENDING", None
            raise
        require(
            result["CommandId"] == row["request_id"]
            and result["InstanceId"] == provider.plan.hybrid["gateway"]["instance_id"]
        )
        state = result["Status"]
        if state in {"Pending", "InProgress", "Delayed"}:
            return "RUNNING", None
        if state != "Success" or result["ResponseCode"] != 0:
            return "FAILED", None
        output = result.get("StandardOutputContent", "")
        require(len(output) <= 16384)
        public = json.loads(output)
        expected = (
            "gateway-peer-removed"
            if kind.startswith("cleanup-node-")
            else "gateway-peer-configured"
        )
        require(public.get("status") == expected)
        return "SUCCEEDED", public
    result = await provider.backend.hybrid_action_status(step["handle"])
    envelope = result.get("result")
    return result["status"], envelope.get("result") if isinstance(
        envelope, dict
    ) else None


async def observe(provider, row, status, result):
    if status != "SUCCEEDED":
        return
    context, plan = provider.context, provider.plan
    async with provider.execution_pool.acquire() as connection:
        call = await read_call(connection, idempotency_key=row["idempotency_key"])
    require(call is not None)
    if call.outcome is CallOutcome.SUCCEEDED:
        return
    kind = row["operation_kind"]
    reference = None
    if kind == "launch":
        inventory = await provider.inventory()
        nodes = inventory["instances"]
        if len(nodes) != plan.data["node_count"] or any(
            n["state"] != "RUNNING" for n in nodes
        ):
            return
        ids = sorted(n["id"] for n in nodes)
        require(
            "allocated_instance_ids" not in provider.meta
            or provider.meta["allocated_instance_ids"] == ids
        )
        provider.meta["allocated_instance_ids"] = ids
        reference = plan.resource_reference("instance", ids[0], provider.compute_region)
        await provider.save()
    elif kind == "delete_cluster":
        inventory = await provider.inventory()
        if any(inventory[k] for k in provider.kinds):
            return
    elif kind.startswith("cleanup-node-"):
        index = int(kind.rsplit("-", 1)[1])
        await cleanup_activation(provider, index)
        provider.meta["steps"][kind]["cleaned"] = True
        await provider.save()
    else:
        require(isinstance(result, dict), "Original hybrid result is unavailable")
        provider.meta.setdefault("steps", {}).setdefault(kind, {})["result"] = result
        await provider.save()
        if kind.startswith(("join-node-", "finalize-node-")):
            managed = await provider.managed(int(kind.rsplit("-", 1)[1]))
            if managed is None:
                return
            require(
                result.get("managed_node_id") == managed["InstanceId"],
                "Hybrid result differs from the original SSM registration",
            )
        if kind.startswith("finalize-node-"):
            if context.target.get("membership_credential") is not None:
                from app.services.management_nodes import prepare

                if getattr(provider, "_node_preparation_attempted", False):
                    return
                step = provider.meta["steps"][kind]
                if not step.get("node_prepared"):
                    if await prepare(provider, int(kind.rsplit("-", 1)[1])):
                        step["node_prepared"] = True
                        await provider.save()
                    # Routing/readiness gets its own poll, including when no
                    # certificate needed approval. Original UID checks remain
                    # fresh there; late CSRs are handled after finalization.
                    return
                provider._node_preparation_attempted = True
            if "remote_pod_cidr" in plan.hybrid:
                require(
                    context.target.get("membership_credential") is not None,
                    "Routed Pod setup requires installed management authority",
                )
                if not await prepare_pod_route(provider, int(kind.rsplit("-", 1)[1])):
                    return
            node = await provider.observe_node(int(kind.rsplit("-", 1)[1]))
            if (
                node is None
                or not node["ready"]
                or node["gpus"]
                != await provider.expected_gpus(int(kind.rsplit("-", 1)[1]))
            ):
                return
    await context.verify()
    await context.runtime.observe(
        idempotency_key=row["idempotency_key"],
        outcome=CallOutcome.SUCCEEDED,
        detail="Exact original provider request and allocation observed",
        provider_ref=reference,
    )
    return True


async def cleanup_activation(provider, index):
    original = provider.meta.get("activations", {}).get(str(index))
    if original is None:
        # No activation intent was written, so this operation could not create one.
        return
    require(original.get("activation_id"), "Original activation creation is unresolved")
    aid = original["activation_id"]
    described = await provider.aws(
        "ssm",
        "describe_activations",
        Filters=[{"FilterKey": "ActivationIds", "FilterValues": [aid]}],
        MaxResults=5,
    )
    require(not described.get("NextToken") and len(described["ActivationList"]) <= 1)
    if described["ActivationList"]:
        a = described["ActivationList"][0]
        require(
            a["ActivationId"] == aid
            and a["DefaultInstanceName"] == original["name"]
            and a["IamRole"] == provider.plan.hybrid["role_arn"].rsplit("/", 1)[1]
            and {t["Key"]: t["Value"] for t in a.get("Tags", [])} == original["tags"]
        )
    managed = await provider.managed(index)
    original["state"] = "cleaning"
    await provider.save()
    if managed:
        await provider.aws(
            "ssm", "deregister_managed_instance", InstanceId=managed["InstanceId"]
        )
    if described["ActivationList"]:
        await provider.aws("ssm", "delete_activation", ActivationId=aid)
    remaining = await provider.aws(
        "ssm",
        "describe_activations",
        Filters=[{"FilterKey": "ActivationIds", "FilterValues": [aid]}],
        MaxResults=5,
    )
    require(
        not remaining.get("NextToken")
        and remaining["ActivationList"] == []
        and await provider.managed(index) is None,
        "Original hybrid credential cleanup pending",
    )
    original["state"] = "cleaned"
    await provider.save()
