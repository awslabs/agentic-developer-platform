"""Trusted AWS/SkyPilot hook. All worker effects enter through OperationExecutor."""

import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime

import boto3
from harness_jobs.execution import CallOutcome
from harness_jobs.execution_plan import admitted_steps, step_key
from superplane_contracts.registered_request import is_registered_aws_request
from harness_jobs.identity import OperationRefused
from harness_jobs.store import OperationStore

from .plan import Plan


def launch_overrides(plan):
    """Keep single-region AWS binding on the API surface SkyPilot preserves."""
    if plan.native_aws:
        return {
            "aws": {
                "remote_identity": plan.native_aws["instance_profile"],
                "disk_encrypted": True,
            }
        }
    binding = plan.data
    if binding["version"] == 4:
        if not (plan.spot_only and plan.node_bootstrap is None):
            return None
        regions = binding["regions"]
        if len(regions) != 1 or (
            plan.hybrid is None and regions[0]["region"] != plan.cluster_region
        ):
            raise OperationRefused("native SkyPilot launch requires the cluster region")
        binding = regions[0]
    return {
        "aws": {
            "remote_identity": binding["instance_profile"],
            "vpc_name": binding["vpc_name"],
            "security_group_name": binding["security_group"],
            "disk_encrypted": True,
        }
    }


def require_native_eks_image(image, kubernetes_version):
    """The simple bootstrap runs only the vendor's pinned native GPU image."""
    if (
        image.get("OwnerId") != "602401143452"
        or image.get("Architecture") != "x86_64"
        or image.get("State") != "available"
        or image.get("RootDeviceType") != "ebs"
        or not re.fullmatch(
            r"amazon-eks-node-al2023-x86_64-nvidia-"
            + re.escape(kubernetes_version)
            + r"-v[0-9]{8}",
            image.get("Name", ""),
        )
    ):
        raise OperationRefused(
            "native SkyPilot bootstrap requires the selected AWS EKS NVIDIA image"
        )


def verify_sky_identity(identity, plan, role):
    data = plan.data
    if (
        identity.get("version") != 1
        or identity.get("provider") != "aws"
        or identity.get("account_id") != data["provider_account_id"]
        or identity.get("role_arn") != role
        or identity.get("credential_source") != "web_identity"
        or identity.get("allocation_tags")
        != ["instance", "volume", "network-interface"]
        or (data["version"] == 4 and identity.get("regional_binding_guard") != 1)
        or (
            data["version"] in (3, 4)
            and identity.get("capacity_constraints") != ["physical_gpu_limit"]
        )
        or (
            (plan.spot_only or plan.native_aws is not None)
            and identity.get("spot_guard") != 1
        )
    ):
        raise OperationRefused("SkyPilot provider identity mismatch")


def require_node_access(plan, region, access, principal_arn=None):
    expected_type = (
        "HYBRID_LINUX" if plan.join_path(region) == "hybrid" else "EC2_LINUX"
    )
    if access.get("type") != expected_type or (
        principal_arn is not None and access.get("principalArn") != principal_arn
    ):
        raise OperationRefused(
            "approved AWS/EKS prerequisites do not match provider truth"
        )


def access_principal(plan, region, profile, iam):
    if plan.join_path(region) == "native":
        return profile["Roles"][0]["Arn"]
    hybrid = (plan.node_bootstrap or {}).get("hybrid")
    if not isinstance(hybrid, dict):
        raise OperationRefused("approved hybrid activation role unavailable")
    role_arn = hybrid.get("role_arn")
    account = plan.data["provider_account_id"]
    if not isinstance(role_arn, str) or not re.fullmatch(
        rf"arn:aws:iam::{re.escape(account)}:role/[A-Za-z0-9+=,.@_-]{{1,64}}",
        role_arn,
    ):
        raise OperationRefused("approved hybrid activation role identity differs")
    role_name = role_arn.rsplit("/", 1)[1]
    role = iam.get_role(RoleName=role_name)["Role"]
    trust = role.get("AssumeRolePolicyDocument")
    if (
        not isinstance(trust, dict)
        or set(trust) != {"Version", "Statement"}
        or trust["Version"] != "2012-10-17"
        or trust["Statement"]
        != [
            {
                "Effect": "Allow",
                "Principal": {"Service": "ssm.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
        ]
        or role.get("Arn") != role_arn
        or role.get("RoleId") != hybrid.get("role_id")
        or hashlib.sha256(
            json.dumps(trust, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        != hybrid.get("trust_sha256")
    ):
        raise OperationRefused("approved hybrid activation role trust differs")
    return role_arn


class Provider:
    def __init__(self, *, sky, workspace, domain_pool, execution_pool, session=None):
        self.sky, self.workspace = sky, workspace
        self.domain_pool, self.execution_pool = domain_pool, execution_pool
        self.session = session or boto3.Session()
        self.registry = None

    async def validate_plan(self, operation, target):
        Plan.read(operation, target)
        await self.workspace.verify(operation, target)
        health = await self.sky.request("GET", "/api/health")
        return {
            "skypilot_healthy": health.status_code == 200,
            "checked_at": datetime.now(UTC).isoformat(),
        }

    async def session_for(self, operation, plan):
        if is_registered_aws_request(operation.request.parameters):
            from .provider_session import session_for

            session = await session_for(
                self.registry.authority, operation, plan.cluster_region
            )
            if (
                session._superplane_role_arn.split(":")[4]
                != plan.data["provider_account_id"]
            ):
                raise OperationRefused(
                    "registered provider account differs from approved plan"
                )
            return session, session._superplane_role_arn
        # Re-read the admitted vault role, never select a provider from ambient
        # profiles. Temporary AWS credentials stay in this trusted process only.
        # STS is queried in the cluster's own (fixed) region; the returned
        # session is not region-pinned -- every call below passes its own
        # explicit region_name, since a multi-region plan has more than one.
        role = await self.registry.authority.delivery_role(operation)
        account = plan.data["provider_account_id"]
        role_arn = role.get("role_arn")
        if not isinstance(role_arn, str) or not re.fullmatch(
            r"arn:aws:iam::" + re.escape(account) + r":role/[A-Za-z0-9+=,.@_/-]+",
            role_arn,
        ):
            raise OperationRefused("delivered AWS role does not match approved account")
        expected = (
            rf"arn:aws:sts::{re.escape(account)}:assumed-role/"
            + re.escape(role_arn.rsplit("/", 1)[-1])
            + r"/[A-Za-z0-9+=,.@_-]+"
        )

        def matches(identity):
            return re.fullmatch(expected, identity.get("Arn", "")) is not None

        def verify(identity):
            if identity.get("Account") != account or not matches(identity):
                raise OperationRefused(
                    "AWS session identity does not match approved role"
                )

        def resolve():
            sts = self.session.client("sts", region_name=plan.cluster_region)
            identity = sts.get_caller_identity()
            if matches(identity):
                verify(identity)
                return self.session
            arguments = {
                "RoleArn": role["role_arn"],
                "RoleSessionName": "sp-"
                + hashlib.sha256(
                    operation.grant.lease.operation_id.encode()
                ).hexdigest()[:32],
                "DurationSeconds": 900,
            }
            if role.get("external_id"):
                arguments["ExternalId"] = role["external_id"]
            credentials = sts.assume_role(**arguments)["Credentials"]
            session = boto3.Session(
                aws_access_key_id=credentials["AccessKeyId"],
                aws_secret_access_key=credentials["SecretAccessKey"],
                aws_session_token=credentials["SessionToken"],
                region_name=plan.cluster_region,
            )
            # Verify the exact credential session returned to inventory/effects,
            # not the ambient caller or just the requested AssumeRole ARN.
            verify(
                session.client(
                    "sts", region_name=plan.cluster_region
                ).get_caller_identity()
            )
            return session

        return await asyncio.to_thread(resolve), role["role_arn"]

    async def cloud(self, operation, plan):
        data = plan.data
        session, role = await self.session_for(operation, plan)

        def inspect():
            # The EKS control plane is checked once, in its own fixed region.
            # Every approved regional binding is then independently verified
            # against live AWS truth before any of them may be used to launch --
            # this is the pre-create enforcement the design requires, run for
            # every eligible region SkyPilot could select, not only the first.
            cluster_region = plan.cluster_region
            sts = session.client(
                "sts", region_name=cluster_region
            ).get_caller_identity()
            eks = session.client("eks", region_name=cluster_region)
            cluster = eks.describe_cluster(name=data["cluster_arn"].split("/")[-1])[
                "cluster"
            ]
            if (
                sts["Account"] != data["provider_account_id"]
                or cluster["arn"] != data["cluster_arn"]
                or cluster["endpoint"] != data["endpoint"]
                or cluster["status"] != "ACTIVE"
                or cluster["certificateAuthority"]["data"]
                != data["certificate_authority"]
                or cluster["kubernetesNetworkConfig"].get("serviceIpv4Cidr")
                != data["service_cidr"]
            ):
                raise OperationRefused(
                    "approved AWS/EKS prerequisites do not match provider truth"
                )
            for binding in plan.region_bindings:
                region = binding["region"]
                ec2 = session.client("ec2", region_name=region)
                vpcs = ec2.describe_vpcs(
                    Filters=[{"Name": "tag:Name", "Values": [binding["vpc_name"]]}]
                )["Vpcs"]
                # A non-home region has no EKS resourcesVpcConfig to compare
                # against; the VPC's own account/tag match is the available
                # provider truth there. The home region keeps the stricter
                # exact-VPC-ID cross-check against the live cluster.
                groups = ec2.describe_security_groups(
                    Filters=[
                        {
                            "Name": "group-name",
                            "Values": [binding["security_group"]],
                        },
                        {"Name": "vpc-id", "Values": [v["VpcId"] for v in vpcs]},
                    ]
                )["SecurityGroups"]
                iam = session.client("iam", region_name=region)
                profile = iam.get_instance_profile(
                    InstanceProfileName=binding["instance_profile"]
                )["InstanceProfile"]
                if len(profile["Roles"]) != 1:
                    raise OperationRefused("node instance role ambiguous")
                if (
                    len(vpcs) != 1
                    or (
                        region == cluster_region
                        and vpcs[0]["VpcId"] != cluster["resourcesVpcConfig"]["vpcId"]
                    )
                    or len(groups) != 1
                    or profile["Arn"].split(":")[4] != data["provider_account_id"]
                ):
                    raise OperationRefused(
                        "approved AWS/EKS prerequisites do not match provider truth"
                    )
                if data["version"] == 4:
                    subnets = ec2.describe_subnets(SubnetIds=binding["subnet_ids"])[
                        "Subnets"
                    ]
                    images = ec2.describe_images(ImageIds=[binding["image_id"]])[
                        "Images"
                    ]
                    if (
                        vpcs[0]["VpcId"] != binding["vpc_id"]
                        or groups[0]["GroupId"] != binding["security_group_id"]
                        or {s["SubnetId"] for s in subnets}
                        != set(binding["subnet_ids"])
                        or any(
                            s["VpcId"] != binding["vpc_id"]
                            or s["OwnerId"] != data["provider_account_id"]
                            for s in subnets
                        )
                        or len(images) != 1
                        or images[0]["ImageId"] != binding["image_id"]
                        or images[0].get("State") != "available"
                    ):
                        raise OperationRefused(
                            "regional network/image prerequisites mismatch"
                        )
                if plan.spot_only and plan.node_bootstrap is None:
                    require_native_eks_image(images[0], cluster["version"])
                # Every regional machine joins this one fixed EKS. A remote
                # region is not an exception to its node authentication boundary.
                principal_arn = access_principal(plan, region, profile, iam)
                access = eks.describe_access_entry(
                    clusterName=cluster["name"],
                    principalArn=principal_arn,
                )["accessEntry"]
                require_node_access(plan, region, access, principal_arn)

        await asyncio.to_thread(inspect)
        sky_identity = await self.sky.identity()
        verify_sky_identity(sky_identity, plan, role)

    async def instances(self, operation, plan, *, include_terminated=False):
        """Every instance for this allocation, searched across every approved region.

        A region whose own listing fails stays unresolved rather than silently
        being treated as empty -- callers that need certainty of absence (down
        verification, ambiguous-launch recovery) must see that failure, never a
        quietly shortened result that reads as "nothing there".
        """
        session, _ = await self.session_for(operation, plan)

        def inspect(region):
            ec2 = session.client("ec2", region_name=region)
            paginator = ec2.get_paginator("describe_instances")
            result = []
            filters = [
                {
                    "Name": "tag:ray-cluster-name",
                    "Values": [plan.cloud_cluster_name],
                },
                {
                    "Name": "instance-state-name",
                    "Values": [
                        "pending",
                        "running",
                        "stopping",
                        "stopped",
                        "shutting-down",
                    ],
                },
            ]
            if include_terminated:
                filters = filters[:1]
            for page in paginator.paginate(Filters=filters):
                for reservation in page["Reservations"]:
                    for instance in reservation["Instances"]:
                        # Not an AWS field: the region a launch actually landed
                        # in must be discoverable from the instance itself, not
                        # re-derived by re-running every approved region's check.
                        result.append({**instance, "SuperplaneRegion": region})
            return result

        found = []
        for binding in plan.region_bindings:
            found.extend(await asyncio.to_thread(inspect, binding["region"]))
        return found

    async def verify_pod_allocation(self, operation, target, plan, pod, authorize):
        """Observe stable dedicated placement under current original operation authority."""
        self.workspace.require_dedicated_node_authority(target)
        await authorize()
        instances = await self.instances(operation, plan)
        await authorize()
        from .hybrid_nodes import enrich

        instances = await enrich(self, operation, target, plan, instances, authorize)
        nodes = await self.workspace.verified_nodes(operation, target, plan, instances)
        await authorize()
        try:
            node_name = pod["spec"]["nodeName"]
            pod_uid = pod["metadata"]["uid"]
            if not isinstance(pod_uid, str) or not pod_uid or not nodes:
                raise ValueError()
            node_uid, provider_id, region, zone, instance_id = nodes[node_name]
            selected = [
                instance
                for instance in instances
                if instance["InstanceId"] == instance_id
                and instance["SuperplaneRegion"] == region
                and instance["Placement"]["AvailabilityZone"] == zone
            ]
            if (
                len(selected) != 1
                or selected[0].get("State", {}).get("Name") != "running"
            ):
                raise ValueError()
            return (
                target["cluster_arn"],
                pod_uid,
                node_name,
                node_uid,
                provider_id,
                plan.data["provider_account_id"],
                region,
                zone,
                instance_id,
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            raise OperationRefused(
                "original Pod does not resolve to a running allocated AWS instance"
            ) from None

    async def remember(self, call, plan, request_id=None, region=None):
        # A separate domain journal supplements the shared, already committed
        # intent with the asynchronous handle BEFORE waiting for SkyPilot. A kill
        # during the wait must not discard the only provider request reference.
        # `region` is filled in as soon as it is known (after SkyPilot reports
        # which approved region it actually used), so a later recovery run does
        # not have to re-derive it by re-checking every approved region.
        async with self.domain_pool.acquire() as connection:
            await connection.execute(
                """
                INSERT INTO controller_provider_requests
                  (idempotency_key, operation_id, org_id, workspace_id, cluster_name, operation_kind, request_id, region)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
                ON CONFLICT (idempotency_key) DO UPDATE SET
                  request_id=COALESCE(EXCLUDED.request_id, controller_provider_requests.request_id),
                  region=COALESCE(EXCLUDED.region, controller_provider_requests.region)
                """,
                call.idempotency_key,
                call.operation_id,
                call.org_id,
                call.workspace_id,
                plan.cluster_name,
                call.operation_kind,
                request_id,
                region,
            )

    async def __call__(self, call):
        request_id = None
        try:
            operation, target, _, _ = await self.registry.verify(
                call.operation_id, require_active=True
            )
            lease = operation.grant.lease
            if (
                call.org_id,
                call.workspace_id,
                call.job_id,
                call.attempt_id,
                call.fence_token,
            ) != (
                lease.org_id,
                lease.workspace_id,
                operation.job_id,
                lease.attempt_id,
                lease.fence_token,
            ):
                raise OperationRefused("provider call binding mismatch")
            if (
                call.operation_kind
                in ("launch", "deploy", "run-node-bootstrap", "run-node-probe")
                and operation.reservation_state != "confirmed"
            ):
                raise OperationRefused("creating work requires confirmed budget")
            plan = Plan.read(operation, target)
            if call.operation_kind in {
                "launch",
                "deploy",
                "status",
                "run-node-bootstrap",
                "run-node-probe",
            }:
                plan.require_supported_join()
            async with self.execution_pool.acquire() as connection:
                record = await OperationStore().get(
                    connection, operation.grant.principal, call.operation_id
                )
            steps = admitted_steps(record)
            selected = next(
                (
                    step
                    for step in steps
                    if step_key(record, step) == call.idempotency_key
                ),
                None,
            )
            if selected is None or (
                call.provider,
                call.operation_kind,
                call.target,
            ) != (selected.provider, selected.operation_kind, selected.target):
                raise OperationRefused("provider descriptor mismatch")

            async def authorize():
                Plan.operation_deadline(operation)
                current, _, _, handoff = await self.registry.verify(
                    call.operation_id, require_active=True
                )
                if current.grant.lease != lease:
                    # Lease renewal can change expiry, but not its authority tuple.
                    a, b = current.grant.lease, lease
                    if (a.operation_id, a.holder, a.attempt_id, a.fence_token) != (
                        b.operation_id,
                        b.holder,
                        b.attempt_id,
                        b.fence_token,
                    ):
                        raise OperationRefused("provider authority changed")
                async with self.execution_pool.acquire() as connection:
                    row = await connection.fetchrow(
                        "SELECT cancel_requested_at FROM harness_operations WHERE operation_id=$1",
                        call.operation_id,
                    )
                if row is None or row["cancel_requested_at"] is not None:
                    raise OperationRefused("operation cancelled")
                # The cancellation query and pool release both await. Withdrawal
                # during either must be visible before the provider mutation.
                self.registry.check_handoff(current, handoff)

            from .network_probe_contract import for_operation, service as probe_service

            if plan.cleanup_graph is not None:
                from .staged_cleanup import execute as cleanup_stage

                return await cleanup_stage(
                    self, operation, target, plan, call, selected.step_id, authorize
                )
            probe = for_operation(operation, plan)
            if probe is not None and call.operation_kind in {"launch", "deploy"}:
                await authorize()
                await probe_service(self.workspace, operation, target, probe)
                await authorize()
            await self.cloud(operation, plan)
            if plan.node_bootstrap is not None:
                from .node_command import (
                    execute as execute_node,
                    preflight as node_preflight,
                )
                from .node_command_plan import KINDS

                if call.operation_kind == "launch":
                    await node_preflight(self, operation, plan, authorize)
                if call.operation_kind in KINDS:
                    request_id = "native-command:" + call.operation_kind
                    await self.remember(call, plan, request_id)
                    node_reference = await execute_node(
                        self, operation, target, plan, call, authorize
                    )
                    await authorize()
                    return (
                        CallOutcome.SUCCEEDED,
                        "original native node command verified",
                        node_reference,
                    )
                if call.operation_kind == "deploy":
                    from .node_command_inventory import require_completed

                    await require_completed(
                        self, operation, plan, authorize, target=target
                    )
            networking = None
            if plan.network is not None:
                from .network_runtime import Network

                session, _ = await self.session_for(operation, plan)
                networking = Network(self, operation, target, plan, session, authorize)
                if call.operation_kind == "launch":
                    # Check every candidate before SkyPilot can incur spend; compute
                    # selection remains SkyPilot's responsibility.
                    for region in plan.network["regions"]:
                        await networking.prerequisites(region)
            reference = json.dumps({"cluster_name": plan.cluster_name})
            if call.operation_kind == "launch":
                # The allocation has exactly one creating attempt for this stable
                # capacity name. A replacement requires a newly admitted allocation.
                async with self.domain_pool.acquire() as connection:
                    inserted = await connection.fetchval(
                        """
                        INSERT INTO controller_capacity (org_id,workspace_id,cluster_name,state)
                        VALUES ($1,$2,$3,'creating') ON CONFLICT DO NOTHING RETURNING cluster_name
                        """,
                        call.org_id,
                        call.workspace_id,
                        plan.cluster_name,
                    )
                if inserted is None or await self.instances(operation, plan):
                    raise OperationRefused(
                        "capacity already exists or requires recovery"
                    )
                await self.remember(call, plan)
                await authorize()
                launch_body = {
                    "task": plan.task(operation),
                    "cluster_name": plan.cluster_name,
                    "retry_until_up": False,
                    "down": True,
                    "idle_minutes_to_autostop": 0,
                    "env_vars": plan.request_environment,
                }
                overrides = launch_overrides(plan)
                if overrides is not None:
                    launch_body["override_skypilot_config"] = overrides
                request_id = await self.sky.submit("/launch", launch_body)
                await self.remember(call, plan, request_id)
                reference = json.dumps(
                    {"cluster_name": plan.cluster_name, "request_id": request_id}
                )
                if networking is not None:
                    # SkyPilot setup starts nodeadm, which needs the private API.
                    # Discover its selected instances while launch is still pending.
                    async with asyncio.timeout(800):
                        while True:
                            await authorize()
                            instances = await self.instances(operation, plan)
                            if len(instances) == plan.data["node_count"]:
                                selected_regions = {
                                    i["SuperplaneRegion"] for i in instances
                                }
                                if len(selected_regions) != 1:
                                    raise OperationRefused(
                                        "network allocation spans compute regions"
                                    )
                                await networking.establish(next(iter(selected_regions)))
                                break
                            if await self.sky.status(request_id) not in {
                                "PENDING",
                                "WAITING",
                                "RUNNING",
                            }:
                                return CallOutcome.UNKNOWN, None, reference
                            await asyncio.sleep(2)
                if not await self.sky.complete(request_id, authorize):
                    return CallOutcome.UNKNOWN, None, reference
                instances = await self.instances(operation, plan)
                if len(instances) != plan.data["node_count"]:
                    return CallOutcome.UNKNOWN, None, reference
                # The selected region is now known. Persist it beside the
                # existing request handle so a later recovery run does not have
                # to re-derive it by re-checking every approved region.
                regions_used = {i["SuperplaneRegion"] for i in instances}
                await self.remember(
                    call,
                    plan,
                    request_id,
                    region=next(iter(regions_used)) if len(regions_used) == 1 else None,
                )
                if networking is not None:
                    if len(regions_used) != 1:
                        raise OperationRefused(
                            "one allocation must resolve to one approved compute region"
                        )
                    await networking.establish(next(iter(regions_used)))
                return (
                    CallOutcome.SUCCEEDED,
                    "SkyPilot launch and approved network completed; native node bootstrap is subject to readiness verification",
                    plan.resource_reference(
                        "instance",
                        instances[0]["InstanceId"],
                        instances[0]["SuperplaneRegion"],
                    ),
                )
            if call.operation_kind == "deploy":
                from harness_jobs.inventory import (
                    AllocationResource,
                    InventoryAuthority,
                )

                async def record_created(reference):
                    authority = InventoryAuthority(
                        connect=self.execution_pool.acquire,
                        authenticate=self.registry.authenticate,
                    )
                    async with self.execution_pool.acquire() as connection:
                        await authority.enumerate_resources(
                            connection,
                            lease,
                            resources=(
                                AllocationResource(
                                    reference,
                                    "aws",
                                    reference,
                                    "workspace_object",
                                    frozenset({call.idempotency_key}),
                                ),
                            ),
                        )

                async def record_submission(obj):
                    from .workload_submissions import record

                    await record(self, operation, call, obj, authorize)

                references = await self.workspace.apply(
                    operation,
                    target,
                    plan,
                    authorize,
                    record_created=record_created
                    if "controller_deployment_id" in operation.request.parameters
                    else None,
                    record_submission=record_submission
                    if "controller_deployment_id" in operation.request.parameters
                    else None,
                )
                return (
                    CallOutcome.SUCCEEDED,
                    "workspace workload created",
                    references[0],
                )
            if call.operation_kind == "status":
                async with asyncio.timeout(800):
                    while True:
                        await authorize()
                        self.workspace.require_dedicated_node_authority(target)
                        instances = await self.instances(operation, plan)
                        readiness_step = "3" if plan.node_bootstrap is not None else "2"
                        if selected.step_id == readiness_step:
                            from .hybrid_nodes import enrich

                            instances = await enrich(
                                self, operation, target, plan, instances, authorize
                            )
                            # Native EKS provider IDs must resolve to this allocation's
                            # actual EC2 instances, not merely Ready nodes in the cluster.
                            ready = len(instances) == plan.data[
                                "node_count"
                            ] and await self.workspace.ready_nodes(
                                operation,
                                target,
                                plan,
                                instances,
                            )
                        else:
                            known_references = None
                            if (
                                "controller_deployment_id"
                                in operation.request.parameters
                            ):
                                async with self.execution_pool.acquire() as connection:
                                    rows = await connection.fetch(
                                        "SELECT provider_reference FROM harness_allocation_resource "
                                        "WHERE org_id=$1 AND workspace_id=$2 AND allocation_id=$3 "
                                        "AND provider='aws' AND kind='workspace_object' AND operation_id=$4",
                                        lease.org_id,
                                        lease.workspace_id,
                                        operation.request.parameters["allocation_id"],
                                        lease.operation_id,
                                    )
                                known_references = frozenset(
                                    row["provider_reference"] for row in rows
                                )

                            async def verify_placement(pod):
                                return await self.verify_pod_allocation(
                                    operation, target, plan, pod, authorize
                                )

                            ready = await self.workspace.workload_ready(
                                operation,
                                target,
                                plan,
                                known_references=known_references,
                                authorize=authorize,
                                verify_placement=verify_placement,
                            )
                        if ready:
                            inference_digest = None
                            if (
                                selected.step_id != readiness_step
                                and plan.data["workload"]["kind"] == "serving"
                                and is_registered_aws_request(
                                    operation.request.parameters
                                )
                            ):
                                from .serving_inference import probe

                                inference_digest = await probe(
                                    self,
                                    operation,
                                    target,
                                    plan,
                                    known_references,
                                    authorize,
                                )
                            if (
                                selected.step_id != readiness_step
                                and plan.data["workload"]["kind"] == "batch"
                                and "controller_deployment_id"
                                in operation.request.parameters
                            ):
                                from .results import capture

                                await capture(
                                    self,
                                    operation,
                                    target,
                                    plan,
                                    known_references,
                                    authorize,
                                )
                            # Readiness I/O can outlive its authority, just like writes.
                            await authorize()
                            return (
                                CallOutcome.SUCCEEDED,
                                "verified workspace observation"
                                + (
                                    "; inference sha256=" + inference_digest
                                    if inference_digest
                                    else ""
                                ),
                                None,
                            )
                        await asyncio.sleep(5)
            if call.operation_kind == "delete_cluster":
                async with self.domain_pool.acquire() as connection:
                    found = await connection.fetchval(
                        """
                        UPDATE controller_capacity SET state='retiring'
                         WHERE org_id=$1 AND workspace_id=$2 AND cluster_name=$3
                        RETURNING cluster_name
                        """,
                        call.org_id,
                        call.workspace_id,
                        plan.cluster_name,
                    )
                if found is None:
                    raise OperationRefused("capacity ownership unavailable")
                known_references = None
                if "controller_deployment_id" in operation.request.parameters:
                    async with self.execution_pool.acquire() as connection:
                        rows = await connection.fetch(
                            "SELECT provider_reference FROM harness_allocation_resource "
                            "WHERE org_id=$1 AND workspace_id=$2 AND allocation_id=$3 "
                            "AND provider='aws' AND kind='workspace_object' AND operation_id=$4",
                            call.org_id,
                            call.workspace_id,
                            operation.request.parameters["allocation_id"],
                            operation.request.parameters.get(
                                "controller_source_operation_id", lease.operation_id
                            ),
                        )
                    known_references = frozenset(
                        row["provider_reference"] for row in rows
                    )
                from . import node_cleanup, node_inventory

                cleanup_nodes = cleanup_resources = None
                if node_inventory.enabled(operation):
                    cleanup_nodes, cleanup_resources = await node_cleanup.prepare(
                        self, operation, target, plan, authorize
                    )
                    await node_cleanup.drain(
                        self,
                        operation,
                        target,
                        plan,
                        cleanup_nodes,
                        known_references or frozenset(),
                        authorize,
                    )
                else:
                    await self.workspace.delete(
                        operation,
                        target,
                        plan,
                        authorize,
                        known_references=known_references,
                    )
                await self.remember(call, plan)
                await authorize()
                request_id = await self.sky.submit(
                    "/down",
                    {
                        "cluster_name": plan.cluster_name,
                        "purge": False,
                        "env_vars": plan.request_environment,
                    },
                )
                await self.remember(call, plan, request_id)
                reference = json.dumps(
                    {"cluster_name": plan.cluster_name, "request_id": request_id}
                )
                if not await self.sky.complete(request_id, authorize):
                    return CallOutcome.UNKNOWN, None, reference
                if cleanup_nodes is not None:
                    # SkyPilot acknowledgement precedes EC2 terminal state.
                    # Observe the retained original IDs under this same authority
                    # before checking aggregate absence and removing their Nodes.
                    terminated_instances = await node_cleanup.terminated(
                        self, operation, plan, cleanup_resources, authorize
                    )
                if await self.instances(operation, plan):
                    return CallOutcome.UNKNOWN, None, reference
                if cleanup_nodes is not None:
                    await node_cleanup.remove(
                        self,
                        operation,
                        target,
                        plan,
                        cleanup_nodes,
                        cleanup_resources,
                        terminated_instances,
                        authorize,
                    )
                if networking is not None:
                    await networking.cleanup()
                if plan.node_bootstrap is not None and "hybrid" in plan.node_bootstrap:
                    from .hybrid_inventory import cleanup

                    await cleanup(self, operation, plan, authorize)
                # Success records the approved removal call, not allocation release.
                # The trusted after-step hook must independently enumerate, seal and
                # assess ALL durable handles before publishing zero exposure.
                return CallOutcome.SUCCEEDED, "SkyPilot removal completed", None
            raise OperationRefused("unsupported provider action")
        except Exception:
            reference = json.dumps(
                {"cluster_name": call.target, "request_id": request_id}
            )
            return CallOutcome.UNKNOWN, None, reference
