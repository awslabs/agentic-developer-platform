"""Real original issue approval, leases, intent replay and hybrid cleanup journals."""

import asyncio
import base64
import hashlib
import json
import time
import uuid
from types import SimpleNamespace

import httpx
import pytest
from app.adapters.harness_connection import HarnessConnections
from app.config import settings
from app.services import direct_execution as direct
from app.services import nebius_execution as neo
from harness_jobs.identity import OperationRefused
from starlette.requests import Request
from superplane_executor.node_inventory import hybrid_provider_id
from superplane_executor.skypilot import SkyPilot
from superplane_executor.workspace import Workspace

from tests.controller_provider_support import Cloud, Kubernetes
from tests.test_lifecycle_api_postgres import lifecycle as lifecycle
from tests.test_nebius_deployment_plan import nebius_profile
from tests.test_operation_budget_ledger_postgres import (
    installation_postgres_url as installation_postgres_url,
)
from tests.test_operation_budget_ledger_postgres import (
    ledger as ledger,
)
from tests.test_registered_admission_postgres import registered as registered

pytest_plugins = ("tests.test_controller_deployment_postgres",)


@pytest.fixture
async def nebius_run(registered, monkeypatch, request):  # noqa: F811
    c = registered
    from app.models.capacity_request import (
        CapacityRequest,
        CapacityAllocation,
        CapacitySlot,
    )

    async with c.sessions.kw["bind"].begin() as connection:
        for model in (CapacityRequest, CapacityAllocation, CapacitySlot):
            await connection.run_sync(model.__table__.create)
    scenario = getattr(request, "param", "nebius")
    options = scenario if isinstance(scenario, dict) else {"provider": scenario}
    native_aws = options["provider"] == "aws-native"
    prejoin_recovery = options["provider"] == "aws-prejoin"
    aws_hybrid = options["provider"] in {
        "aws",
        "aws-prejoin",
        "aws-native",
    }
    count = options.get("node_count", 1 if prejoin_recovery else 2)
    c.aws_hybrid = aws_hybrid
    c.physical_gpus = options.get("physical_gpus", 1)
    c.allocatable_gpus = c.physical_gpus
    c.join_gpu_counts = []
    from app.services.provisioning import get_operation_facade

    c.composition.ledger = get_operation_facade()._service.ledger
    from app.models.operation_approval import OperationSettlementReceipt

    async with c.sessions() as db:
        await (await db.connection()).run_sync(
            lambda connection: OperationSettlementReceipt.__table__.create(
                connection, checkfirst=True
            )
        )
        await db.commit()
    policy = json.loads(c.policy_path.read_text())
    installed = policy["tenants"][str(c.org_id)]["registered_profiles"][
        "approved-model"
    ]
    previous = installed["plan"]
    plan = nebius_profile(count=count)
    if options.get("routed_pods"):
        plan["hybrid"].update(private_api_dns=True, remote_pod_cidr="10.211.0.0/22")
    for key in (
        "cluster_id",
        "cluster_arn",
        "endpoint",
        "namespace",
        "provider_account_id",
        "certificate_authority",
        "credential_reference",
    ):
        plan[key] = previous[key]
    plan.update(
        provider="nebius",
        bootstrap_mode="skypilot-hybrid",
        physical_gpus=1,
        batch_parallelism=count,
    )
    if aws_hybrid:
        from tests.test_controller_deployment_plan import regional_profile_fixture

        plan.pop("compute_connection")
        plan.pop("region")
        plan["regions"] = [regional_profile_fixture(uuid.uuid4())["regions"][1]]
        plan.update(provider="aws", spot=True, accelerators=["A10G:1"])
        if "gpu_ceiling" in options:
            plan.update(
                max_gpus_per_node=options["gpu_ceiling"],
                physical_gpus=options["gpu_ceiling"],
            )
    observed_binding = plan["regions"][0] if aws_hybrid else None
    if native_aws:
        observed_binding["region"] = "ap-south-2"
        plan.pop("regions")
        plan["aws_native_placement"] = {
            "version": 1,
            "instance_profile": observed_binding["instance_profile"],
        }
    account = plan["provider_account_id"]
    plan["hybrid"]["role_arn"] = f"arn:aws:iam::{account}:role/hybrid-node"
    trust = {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "ssm.amazonaws.com"},
                "Action": "sts:AssumeRole",
            }
        ],
    }
    plan["hybrid"]["trust_sha256"] = hashlib.sha256(
        json.dumps(trust, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    installed["plan"] = plan
    c.policy_path.write_text(json.dumps(policy))
    from app.routers.proxy import create_batch, preview_batch
    from app.schemas.proxy import BatchOptions, CreateBatchRequest
    from superplane_executor.deployment_plan import BATCH_FIELDS

    old = c.registered_body
    body = CreateBatchRequest(
        operation_id=old.operation_id,
        profile_id=old.profile_id,
        planning=old.planning,
        product_run_id=old.product_run_id,
        execution_mode="issue-agent",
        name="neo-gpu-check",
        batch_options=BatchOptions(
            **{key: plan["workload"][key] for key in BATCH_FIELDS}
        ),
    )
    body.planning["operation"].update(
        provider="nebius",
        spot=False,
        allowed_regions=["eu-north1"],
        join_path_by_region={"eu-north1": "hybrid"},
    )
    body.planning["task"].update(
        num_nodes=count,
        resources={
            "cloud": "nebius",
            "region": "eu-north1",
            "use_spot": False,
            "accelerators": {"H100": 1},
        },
        run="sleep 600",
    )
    if aws_hybrid:
        compute_region = observed_binding["region"]
        body.planning["operation"].update(
            provider="aws",
            spot=True,
            allowed_regions=[compute_region],
            join_path_by_region={compute_region: "hybrid"},
        )
        body.planning["task"]["resources"].update(
            cloud="aws",
            region=compute_region,
            use_spot=True,
            accelerators={"A10G": 1},
        )
    if native_aws:
        body.planning["operation"].update(allowed_regions=[], join_path_by_region={})
        body.planning["task"]["resources"].pop("region")
    for key, value in {
        "superplane_direct_execution_enabled": True,
        "superplane_operation_dispatch_enabled": False,
        "superplane_direct_skypilot_url": "https://sky.example.invalid",
        "superplane_management_api_server": "https://management.example.invalid",
    }.items():
        monkeypatch.setattr(settings, key, value)
    token = c.policy_path.parent / "sky-token"
    token.write_text("test-only-" + "a" * 40)
    monkeypatch.setattr(settings, "superplane_direct_skypilot_token_file", str(token))
    monkeypatch.setattr(direct, "async_session_factory", c.sessions)
    domain = HarnessConnections(c.connections._dsn, c.connections._connect_args)
    await domain.open()
    c.composition.domain_connect = domain.connect
    async with c.connections.connect() as connection:
        await connection.execute("""
          CREATE TABLE controller_provider_requests(idempotency_key text PRIMARY KEY,operation_id text,org_id text,workspace_id text,cluster_name text,operation_kind text,request_id text,region text);
          CREATE TABLE controller_capacity(org_id text,workspace_id text,cluster_name text,state text,PRIMARY KEY(org_id,workspace_id,cluster_name));
          CREATE TABLE controller_execution_accounting(operation_id text PRIMARY KEY,org_id uuid,workspace_id uuid,observation json);
        """)
    with c.actor(workspace_id=c.workload_id):
        async with c.sessions() as db:
            preview = await preview_batch(c.workload_id, body, c.org_id, db)
    body.approval_id = await c.approve(preview)
    body.plan_revision = preview["revision"]

    async def creation_admission(route, payload, **kwargs):
        assert route == "/issue-admission"
        assert payload["compute_connection"] == plan["compute_connection"]
        return {
            "version": 1,
            "subject": "requester",
            "user_id": "original-owner",
            "adp_org_id": "adp-test",
            "org_id": str(c.org_id),
            "workspace_id": str(c.workload_id),
            "product_run_id": "fixture-product-run",
            "request_sha256": payload["request_sha256"],
            "compute_connection": {
                **plan.get("compute_connection", {}),
                "owner_user_id": "original-owner",
                "org_id": "adp-test",
            },
        }

    creation = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"/workspaces/{c.workload_id}/batch-jobs",
            "query_string": b"",
            "headers": [
                (b"x-adp-run-credential", b"original-run"),
                (b"x-adp-workload-token", b"original-pod"),
            ],
            "app": SimpleNamespace(
                state=SimpleNamespace(
                    trust_composition=c.composition,
                    current_identity_reader=SimpleNamespace(
                        transport=SimpleNamespace(post=creation_admission)
                    ),
                )
            ),
        }
    )
    creation._body = body.model_dump_json().encode()
    with c.actor(workspace_id=c.workload_id):
        async with c.sessions() as db:
            created = await create_batch(c.workload_id, body, creation, c.org_id, db)
    c.deployment_id = uuid.UUID(str(created["job_id"]))
    c.operation_id = created["operation_id"]
    data = json.loads(preview["approval_request"]["parameters"]["controller_plan"])
    data["certificate_authority"] = plan["certificate_authority"]
    cloud = Cloud(data)
    if native_aws:
        cloud.launched_region = compute_region
    cloud.sky_tasks = []
    cloud.actions = []
    cloud.activations = {}
    cloud.managed = {}
    cloud.commands = {}
    cloud.lose_action = False
    cloud._superplane_role_arn = f"arn:aws:iam::{account}:role/fixture"
    original_cluster = cloud.describe_cluster
    cloud.describe_cluster = lambda **kw: {
        "cluster": {
            **original_cluster(**kw)["cluster"],
            "version": plan["hybrid"]["kubernetes_version"],
            "remoteNetworkConfig": {
                "remoteNodeNetworks": [
                    {"cidrs": plan["hybrid"]["eks_remote_node_cidrs"]}
                ],
                **(
                    {
                        "remotePodNetworks": [
                            {"cidrs": [plan["hybrid"]["remote_pod_cidr"]]}
                        ]
                    }
                    if options.get("routed_pods")
                    else {}
                ),
            },
        }
    }
    cloud.get_role = lambda **kw: {
        "Role": {
            "Arn": plan["hybrid"]["role_arn"],
            "RoleId": plan["hybrid"]["role_id"],
            "AssumeRolePolicyDocument": trust,
        }
    }
    cloud.describe_access_entry = lambda **kw: {
        "accessEntry": {
            "principalArn": plan["hybrid"]["role_arn"],
            "type": "HYBRID_LINUX",
        }
    }
    gateway = plan["hybrid"]["gateway"]
    cloud.describe_instances = lambda **kw: {
        "Reservations": [
            {
                "Instances": [
                    {
                        "InstanceId": gateway["instance_id"],
                        "State": {"Name": "running"},
                        "PublicIpAddress": gateway["endpoint"],
                        "SourceDestCheck": False,
                    }
                ]
            }
        ]
    }
    cloud.describe_network_interfaces = lambda **kw: {
        "NetworkInterfaces": [
            {
                "NetworkInterfaceId": gateway["eni_id"],
                "Attachment": {"InstanceId": gateway["instance_id"]},
                "MacAddress": gateway["eni_mac"],
                "SourceDestCheck": False,
                "PrivateIpAddresses": [
                    {"PrivateIpAddress": n["gateway_vpc_ip"]}
                    for n in plan["hybrid"]["nodes"]
                ],
            }
        ]
    }

    def create_activation(**kw):
        aid = str(uuid.uuid4())
        cloud.actions.append("create_activation")
        cloud.activations[aid] = {"ActivationId": aid, **kw}
        return {"ActivationId": aid, "ActivationCode": "private-test-only-activation"}

    cloud.create_activation = create_activation
    cloud.describe_activations = lambda Filters, **kw: {
        "ActivationList": [
            cloud.activations[a]
            for a in Filters[0]["FilterValues"]
            if a in cloud.activations
        ]
    }
    cloud.describe_instance_information = lambda Filters, **kw: {
        "InstanceInformationList": [
            r
            for r in cloud.managed.values()
            if r["ActivationId"] in Filters[0]["Values"]
        ]
    }

    def remove_activation(ActivationId):
        cloud.actions.append("delete_activation")
        cloud.activations.pop(ActivationId, None)
        return {}

    def deregister(InstanceId):
        cloud.actions.append("deregister_managed_instance")
        cloud.managed.pop(InstanceId, None)
        return {}

    cloud.delete_activation = remove_activation
    cloud.deregister_managed_instance = deregister

    def send_command(**kw):
        cloud.actions.append("send_command")
        rid = str(uuid.uuid4())
        # Decode the public stdin payload, not the installed script body.
        import shlex

        encoded = shlex.split(kw["Parameters"]["commands"][0])[2]
        payload = json.loads(base64.b64decode(encoded))
        assert "activation_code" not in payload
        cloud.commands[rid] = {
            "CommandId": rid,
            "InstanceId": gateway["instance_id"],
            "Status": "Success",
            "ResponseCode": 0,
            "StandardOutputContent": json.dumps(
                {
                    "status": "gateway-peer-removed"
                    if payload["action"] == "remove"
                    else "gateway-pod-route-configured"
                    if payload["action"] == "route"
                    else "gateway-peer-configured",
                    **(
                        {"pod_cidr": payload["pod_cidr"]}
                        if payload["action"] == "route"
                        else {}
                    ),
                    **(
                        {"shared_gateway_preserved": True}
                        if payload["action"] == "remove"
                        else {}
                    ),
                }
            ),
        }
        return {"Command": {"CommandId": rid}}

    cloud.send_command = send_command
    cloud.get_command_invocation = lambda CommandId, **kw: cloud.commands[CommandId]

    class HybridKube(Kubernetes):
        objects = direct.IssueWorkspace.objects
        approved_workload = Workspace.objects

        async def request(self, operation, target, method, path, **kwargs):
            if path.startswith("/api/v1/nodes/"):
                node = self.nodes.get(path.rsplit("/", 1)[1])
                return httpx.Response(200, json=node) if node else httpx.Response(404)
            return await super().request(operation, target, method, path, **kwargs)

    kube = HybridKube(cloud)
    kube.nodes = {}
    monkeypatch.setattr(direct, "IssueWorkspace", lambda _: kube)

    async def session(_):
        return cloud

    monkeypatch.setattr(direct.Context, "session", session)
    states = {}
    handles = {}
    c.provider_calls = []
    c.hybrid_requests = {}
    c.hybrid_status = "SUCCEEDED"
    c.protected_delay = 0
    c.timings = []
    selected = (
        {
            "provider": "aws",
            "account_id": account,
            "region": compute_region,
            "binding": observed_binding,
            **{
                key: plan[key]
                for key in (
                    "accelerators",
                    "max_gpus_per_node",
                    "node_count",
                    "disk_size",
                )
            },
        }
        if aws_hybrid
        else {**plan["compute_connection"], "region": "eu-north1"}
    )

    def make_nodes(body):
        names = body["cloud_cluster_name"]
        instances = []
        disks = []
        sgs = []
        if cloud.exists:
            sgs = [
                {
                    "id": "vpcsecuritygroup-fixture0001",
                    "name": "sky-sg-" + names,
                    "parent_id": selected["project_id"],
                    "state": "READY",
                }
            ]
            for i in range(count):
                iid = f"computeinstance-fixture000{i}"
                did = f"computedisk-fixture000{i}"
                name = names + f"-{i:04x}-" + ("head" if i == 0 else "worker")
                instances.append(
                    {
                        "id": iid,
                        "name": name,
                        "parent_id": selected["project_id"],
                        "state": "RUNNING",
                        "addresses": [f"192.168.0.{i + 2}"],
                        "disk_ids": [did],
                        "gpu_cluster_id": "",
                        "security_group_ids": [sgs[0]["id"]],
                    }
                )
                disks.append(
                    {
                        "id": did,
                        "name": "disk-" + name,
                        "parent_id": selected["project_id"],
                        "state": "READY",
                        "read_write_attachment": iid,
                        "read_only_attachments": [],
                    }
                )
        current = {
            "instances": instances,
            "disks": disks,
            "gpu_clusters": [],
            "security_groups": sgs,
        }
        absent = {
            "absent_" + ids: sorted(set(body[ids]) - {v["id"] for v in current[k]})
            for k, (ids, _) in neo.KINDS.items()
        }
        return {
            **selected,
            "operation_id": body["operation_id"],
            "cluster_name": body["cluster_name"],
            "cloud_cluster_name": names,
            "complete": True,
            "ownership_basis": "exact-allocation-cloud-name",
            **current,
            **absent,
        }

    def make_aws_nodes(body):
        from app.services.aws_hybrid_execution import IssueAWSHybridProvider

        names = body["cloud_cluster_name"]
        current = {key: [] for key in IssueAWSHybridProvider.kinds}
        if cloud.exists:
            for i in range(count):
                iid, did = f"i-{i:017x}", f"vol-{i:017x}"
                common = {"name": names, "parent_id": account, "region": compute_region}
                current["instances"].append(
                    {
                        **common,
                        "id": iid,
                        "state": "RUNNING",
                        "gpu_model": "A10G",
                        "gpu_count": c.physical_gpus,
                        "addresses": [f"192.168.0.{i + 2}"],
                        "disk_ids": [did],
                        "gpu_cluster_id": "",
                        "security_group_ids": [
                            selected["binding"]["security_group_id"]
                        ],
                    }
                )
                current["disks"].append({**common, "id": did, "state": "IN_USE"})
                if not getattr(c, "report_gpu_shape", True):
                    current["instances"][-1].pop("gpu_model")
                    current["instances"][-1].pop("gpu_count")
                if prejoin_recovery:
                    current["network_interfaces"].append(
                        {**common, "id": "eni-00000000000000003", "state": "IN_USE"}
                    )
                    current["spot_requests"].append(
                        {**common, "id": "sir-abcdefgh", "state": "ACTIVE"}
                    )
        leaked = getattr(c, "leaked_collection", None)
        if leaked:
            current[leaked] = [
                {
                    "id": "sir-abcdefgh"
                    if leaked == "spot_requests"
                    else "eni-00000000000000003",
                    "name": names,
                    "parent_id": account,
                    "region": compute_region,
                    "state": "AVAILABLE",
                }
            ]
        return {
            "provider": "aws",
            "account_id": account,
            "region": compute_region,
            "operation_id": body["operation_id"],
            "cluster_name": body["cluster_name"],
            "cloud_cluster_name": names,
            "complete": True,
            "ownership_basis": "exact-allocation-ec2-tags",
            **current,
            **{
                "absent_" + ids: sorted(set(body[ids]) - {v["id"] for v in current[k]})
                for k, (ids, _) in IssueAWSHybridProvider.kinds.items()
            },
        }

    async def transport(request):
        path = request.url.path
        c.provider_calls.append(path)
        prefix = "/internal/aws-hybrid" if aws_hybrid else "/internal/nebius"
        if path == "/internal/provider-identity":
            return httpx.Response(
                200,
                json={
                    "version": 1,
                    "provider": "aws",
                    "account_id": account,
                    "role_arn": cloud._superplane_role_arn,
                    "credential_source": "web_identity",
                    "allocation_tags": ["instance", "volume", "network-interface"],
                    "regional_binding_guard": 1,
                    "spot_guard": 1,
                    "capacity_constraints": ["physical_gpu_limit"],
                    "native_placement_guard": 1,
                },
            )
        if path == prefix + "/identity":
            return httpx.Response(200, json={**selected, "configured": True})
        if path == "/api/status":
            rid = request.url.params["request_ids"]
            return httpx.Response(
                200, json=[{"request_id": rid, "status": states[rid]}]
            )
        body = json.loads(request.content)
        if native_aws and path == prefix + "/placement":
            assert body["launch_request_id"] == handles["/launch"]
            assert (
                body["policy"]["instance_profile"]
                == observed_binding["instance_profile"]
            )
            return httpx.Response(
                200,
                json={
                    "provider": "aws",
                    "account_id": account,
                    "operation_id": body["operation_id"],
                    "cluster_name": body["cluster_name"],
                    "cloud_cluster_name": body["cluster_name"]
                    + "-"
                    + hashlib.sha256(body["cluster_name"].encode()).hexdigest()[:8],
                    "region": compute_region,
                    "binding": observed_binding,
                    "proof": None,
                    "state": "selected" if cloud.exists else "empty",
                },
            )
        if path == prefix + "/inventory":
            return httpx.Response(
                200, json=(make_aws_nodes(body) if aws_hybrid else make_nodes(body))
            )
        if path in {"/launch", "/down"}:
            rid = str(uuid.uuid4())
            handles[path] = rid
            states[rid] = (
                getattr(c, "launch_status", "SUCCEEDED")
                if path == "/launch"
                else getattr(c, "down_status", "SUCCEEDED")
            )
            cloud.exists = path == "/launch" and not getattr(c, "empty_launch", False)
            if cloud.exists:
                cloud.launches += 1
                cloud.sky_tasks.append(json.loads(body["task"]))
            return httpx.Response(
                200, json=None, headers={"X-Skypilot-Request-ID": rid}
            )
        if path == prefix + "/hybrid-action":
            if getattr(c, "reject_hybrid_submission", False):
                c.rejected_hybrid_body = body
                return httpx.Response(409, json={"detail": "script version differs"})
            handle = {k: v for k, v in body.items() if k != "input"}
            handle["action"] = body["input"]["action"]
            payload = body["input"]
            rid = body["request_id"]
            assert rid not in c.hybrid_requests
            index = int(body["instance_id"][-1])
            mid = f"mi-{index:017x}"
            if body["script"] == "hybrid_wireguard":
                result = {
                    "status": "node-configured",
                    "node_public_key": base64.b64encode(
                        bytes([index + 1]) * 32
                    ).decode(),
                    "verified": False,
                }
            else:
                result = {
                    "status": "joined"
                    if payload["action"] == "join"
                    else "kubelet-configured",
                    "managed_node_id": mid,
                    "workload_verified": False,
                }
                if payload["action"] == "join":
                    c.join_gpu_counts.append(payload["expected_gpus"])
                    cloud.managed[mid] = {
                        "InstanceId": mid,
                        "ActivationId": payload["activation_id"],
                        "ResourceType": "ManagedInstance",
                    }
                else:
                    kube.nodes[mid] = {
                        "metadata": {
                            "name": mid,
                            "uid": "uid-" + mid,
                            "labels": {"eks.amazonaws.com/compute-type": "hybrid"},
                        },
                        "spec": {
                            "providerID": hybrid_provider_id(data["cluster_arn"], mid)
                        },
                        "status": {
                            "addresses": [
                                {
                                    "type": "InternalIP",
                                    "address": plan["hybrid"]["nodes"][index][
                                        "gateway_vpc_ip"
                                    ],
                                }
                            ],
                            "conditions": [{"type": "Ready", "status": "True"}],
                            "allocatable": {"nvidia.com/gpu": str(c.allocatable_gpus)},
                        },
                    }
            envelope = {
                k: body[k]
                for k in ("operation_id", "instance_id", "script", "script_sha256")
            }
            envelope["result"] = result
            c.hybrid_requests[rid] = {
                "handle": handle,
                "status": c.hybrid_status,
                "result": envelope if c.hybrid_status == "SUCCEEDED" else None,
            }
            if cloud.lose_action:
                raise httpx.ReadError("lost response after accepted request")
            return httpx.Response(200, json=handle)
        if path == prefix + "/hybrid-action-status":
            return httpx.Response(
                200,
                json=c.hybrid_requests.get(
                    body["request_id"],
                    {"handle": body, "status": "NOT_FOUND", "result": None},
                ),
            )
        raise AssertionError(path)

    def sky(origin, token_file, client):
        return SkyPilot(
            origin,
            token_file,
            httpx.AsyncClient(transport=httpx.MockTransport(transport)),
        )

    monkeypatch.setattr(neo, "SkyPilot", sky)

    async def invoke(action=None, *, consent=True, run_id="fixture-product-run"):
        started = time.monotonic()
        raw = json.dumps({"action": action}).encode() if action else b""
        calls = 0
        proof = {
            "version": 1,
            "subject": "requester",
            "user_id": "original-owner",
            "adp_org_id": "adp-test",
            "org_id": str(c.org_id),
            "workspace_id": str(c.workload_id),
            "product_run_id": run_id,
            "compute_connection": {
                **plan.get("compute_connection", {}),
                "owner_user_id": "original-owner",
                "org_id": "adp-test",
            },
        }

        if aws_hybrid:
            proof.pop("compute_connection")

        async def protected(route, payload, **kwargs):
            nonlocal calls
            calls += 1
            await asyncio.sleep(c.protected_delay)
            assert route == "/issue-admission"
            if aws_hybrid:
                assert "compute_connection" not in payload
            else:
                assert payload["compute_connection"] == plan["compute_connection"]
            answer = {**proof, "request_sha256": payload["request_sha256"]}
            if not consent:
                answer["compute_connection"] = {
                    **proof["compute_connection"],
                    "owner_user_id": "foreign",
                }
            return answer

        scope = {
            "type": "http",
            "method": "POST" if action else "GET",
            "path": f"/workspaces/{c.workload_id}/deployments/{c.deployment_id}/execution",
            "query_string": b"",
            "headers": [
                (b"x-adp-run-credential", b"original-run"),
                (b"x-adp-workload-token", b"original-pod"),
            ],
            "app": SimpleNamespace(
                state=SimpleNamespace(
                    trust_composition=c.composition,
                    current_identity_reader=SimpleNamespace(
                        transport=SimpleNamespace(post=protected)
                    ),
                )
            ),
        }
        request = Request(scope)
        request._body = raw
        request.state.issue_admission = proof
        with c.actor(workspace_id=c.workload_id):
            async with c.sessions() as db:
                from app.routers.proxy import direct_capacity_response

                result = await direct_capacity_response(
                    request, db, c.org_id, c.workload_id, c.deployment_id, action
                )
        c.timings.append(
            {
                "action": action,
                "seconds": time.monotonic() - started,
                "protected_calls": calls,
            }
        )
        return result

    c.invoke = invoke
    c.cloud = cloud
    c.kube = kube
    try:
        yield c
    finally:
        await domain.aclose()


@pytest.mark.parametrize("nebius_run", ["nebius", "aws", "aws-native"], indirect=True)
@pytest.mark.parametrize("interrupt_listing", [False, True])
async def test_original_issue_nebius_full_lifecycle_replays_and_cleans(
    nebius_run, monkeypatch, interrupt_listing
):
    c = nebius_run
    c.protected_delay = 0.25
    launched = await c.invoke("launch")
    assert launched["requests"][0]["status"] == "SUCCEEDED"
    await c.invoke("launch")
    assert c.cloud.launches == 1
    for index in range(2):
        for prefix in (
            "wireguard-node",
            "wireguard-gateway",
            "join-node",
            "finalize-node",
        ):
            action = f"{prefix}-{index}"
            await c.invoke(action)
            await c.invoke(action)
    ready = await c.invoke()
    assert len(ready["nodes"]) == 2
    job_spec = ready["workload"][0]["spec"]
    assert job_spec["completionMode"] == "Indexed"
    assert job_spec["parallelism"] == job_spec["completions"] == 2
    pod_spec = job_spec["template"]["spec"]
    assert pod_spec["volumes"] == [
        {"name": "gpu-shm", "emptyDir": {"medium": "Memory", "sizeLimit": "16Gi"}}
    ]
    assert pod_spec["containers"][0]["volumeMounts"] == [
        {"name": "gpu-shm", "mountPath": "/dev/shm"}
    ]
    anti = job_spec["template"]["spec"]["affinity"]["podAntiAffinity"][
        "requiredDuringSchedulingIgnoredDuringExecution"
    ]
    assert anti == [
        {
            "labelSelector": {
                "matchLabels": {"superplane.ai/capacity": ready["cluster_name"]}
            },
            "topologyKey": "kubernetes.io/hostname",
        }
    ]
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT desired_replicas * gpu_per_replica FROM deployments WHERE id=$1",
                c.deployment_id,
            )
            == 2
        )
    # Original issue agent adds allocation labels using these exact observedUIDs.
    for node in ready["nodes"]:
        actual = c.kube.nodes[node["name"]]
        assert actual["metadata"]["uid"] == node["uid"]
        actual["metadata"]["labels"].update(
            ready["workload"][0]["spec"]["template"]["spec"]["nodeSelector"]
        )
    assert len(c.hybrid_requests) == 6
    await c.invoke("down")
    await c.invoke()  # Observe provider absence before the next guarded action.
    c.kube.nodes.clear()
    for index in range(2):
        await c.invoke(f"cleanup-node-{index}")
    # A cached successful cleanup flag cannot override a fresh incomplete receipt.
    removal = next(
        value
        for value in c.cloud.commands.values()
        if "shared_gateway_preserved" in value["StandardOutputContent"]
    )
    removal["Status"] = "InProgress"
    if interrupt_listing:
        original_discover = neo.NebiusFinalizer.discover
        discovers = 0

        async def interrupted_discover(self, *args):
            nonlocal discovers
            discovers += 1
            if discovers == 2:
                raise asyncio.CancelledError()
            return await original_discover(self, *args)

        monkeypatch.setattr(neo.NebiusFinalizer, "discover", interrupted_discover)
        with pytest.raises(asyncio.CancelledError):
            await c.invoke()
        async with c.connections.connect() as connection:
            interrupted = await connection.fetch(
                "SELECT query_id FROM harness_provider_listing WHERE state='in_progress'"
            )
            assert len(interrupted) == (1 if c.aws_hybrid else 2)
            assert not await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM harness_allocation_seal)"
            )
        monkeypatch.setattr(neo.NebiusFinalizer, "discover", original_discover)
    pending = await c.invoke()
    assert pending["operation_state"] == "running"
    if interrupt_listing:
        async with c.connections.connect() as connection:
            current = await connection.fetch(
                "SELECT query_id,state FROM harness_provider_listing"
            )
            assert all(row["state"] == "completed" for row in current)
            assert {row["query_id"] for row in current}.isdisjoint(
                {row["query_id"] for row in interrupted}
            )
    removal["Status"] = "Success"
    final = await c.invoke()
    assert final["operation_state"] == "succeeded"
    assert final["cleanup_confirmed"] is True
    assert final["budget_released"] is True
    await c.invoke("down")
    assert c.provider_calls.count("/launch") == c.provider_calls.count("/down") == 1
    assert c.cloud.actions.count("create_activation") == 2
    assert c.cloud.actions.count("send_command") == 4
    assert not c.cloud.activations and not c.cloud.managed
    assert all(t["seconds"] < 25 for t in c.timings)
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_provider_call_intent"
            )
            == 12
        )
        accounting = await connection.fetchval(
            "SELECT observation::text FROM controller_execution_accounting"
        )
        assert "private-test-only-activation" not in accounting
        assert (
            await connection.fetchval("SELECT state FROM controller_capacity")
            == "retired"
        )


@pytest.mark.parametrize(
    "nebius_run",
    [
        {"provider": provider, "gpu_ceiling": 8, "physical_gpus": count}
        for provider in ("aws", "aws-native")
        for count in (1, 8)
    ],
    indirect=True,
)
async def test_join_and_finalize_use_actual_physical_gpus_within_ceiling(nebius_run):
    c = nebius_run
    await c.invoke("launch")
    await c.invoke("wireguard-node-0")
    await c.invoke("wireguard-gateway-0")
    joined = await c.invoke("join-node-0")
    assert joined["requests"][-1]["observed"]
    assert c.join_gpu_counts == [c.physical_gpus]
    finalized = await c.invoke("finalize-node-0")
    assert finalized["requests"][-1]["observed"]
    assert finalized["nodes"][0]["gpus"] == c.physical_gpus


@pytest.mark.parametrize(
    "nebius_run",
    [
        {"provider": "aws-native", "gpu_ceiling": 8, "physical_gpus": 1},
        {"provider": "aws-native", "gpu_ceiling": 8, "physical_gpus": 8},
    ],
    indirect=True,
)
async def test_finalize_rejects_allocatable_count_different_from_physical_instance(
    nebius_run,
):
    c = nebius_run
    await c.invoke("launch")
    for action in ("wireguard-node-0", "wireguard-gateway-0", "join-node-0"):
        await c.invoke(action)
    c.allocatable_gpus = 8 if c.physical_gpus == 1 else 1
    result = await c.invoke("finalize-node-0")
    assert result["requests"][-1]["status"] == "SUCCEEDED"
    assert not result["requests"][-1]["observed"]


@pytest.mark.parametrize("nebius_run", ["aws-native"], indirect=True)
async def test_join_requires_observed_gpu_count_before_creating_activation(nebius_run):
    c = nebius_run
    await c.invoke("launch")
    await c.invoke("wireguard-node-0")
    await c.invoke("wireguard-gateway-0")
    c.report_gpu_shape = False
    with pytest.raises(OperationRefused, match="physical GPU count is unavailable"):
        await c.invoke("join-node-0")
    assert not c.join_gpu_counts
    assert "create_activation" not in c.cloud.actions


async def test_changed_compute_consent_cannot_create_or_observe(nebius_run):
    from fastapi import HTTPException

    c = nebius_run
    with pytest.raises(HTTPException):
        await c.invoke("launch", consent=False)
    assert not c.provider_calls


async def test_lost_hybrid_response_is_observed_not_submitted_twice(nebius_run):
    c = nebius_run
    await c.invoke("launch")
    await c.invoke()
    c.cloud.lose_action = True
    with pytest.raises(OperationRefused, match="SkyPilot"):
        await c.invoke("wireguard-node-0")
    c.cloud.lose_action = False
    repeated = await c.invoke("wireguard-node-0")
    assert repeated["requests"][-1]["status"] == "SUCCEEDED"
    assert len(c.hybrid_requests) == 1
    assert c.provider_calls.count("/internal/nebius/hybrid-action") == 1


@pytest.mark.parametrize("nebius_run", ["nebius", "aws-native"], indirect=True)
async def test_refused_wireguard_submission_resumes_same_request(nebius_run):
    c = nebius_run
    await c.invoke("launch")
    await c.invoke()
    c.reject_hybrid_submission = True
    with pytest.raises(OperationRefused, match="SkyPilot"):
        await c.invoke("wireguard-node-0")
    original = c.rejected_hybrid_body
    assert not c.hybrid_requests
    observed = await c.invoke()
    assert observed["requests"][-1]["status"] == "NOT_FOUND"
    assert not c.hybrid_requests
    c.reject_hybrid_submission = False
    resumed = await c.invoke("wireguard-node-0")
    assert resumed["requests"][-1]["status"] == "SUCCEEDED"
    assert list(c.hybrid_requests) == [original["request_id"]]
    assert c.hybrid_requests[original["request_id"]]["handle"] == {
        **{k: v for k, v in original.items() if k != "input"},
        "action": original["input"]["action"],
    }
    await c.invoke("wireguard-node-0")
    assert len(c.hybrid_requests) == 1
    assert sum(p.endswith("/hybrid-action") for p in c.provider_calls) == 2


async def test_missing_wireguard_does_not_extend_expired_deadline(monkeypatch):
    async def missing(*_):
        return "NOT_FOUND", None

    monkeypatch.setattr(neo, "status_for", missing)
    provider = SimpleNamespace(
        context=None,
        plan=None,
        meta={"steps": {"wireguard-node-0": {"handle": {"deadline": 1}}}},
    )
    with pytest.raises(
        OperationRefused, match="Original node request deadline expired"
    ):
        await neo.resume_missing_wireguard(
            provider, {"operation_kind": "wireguard-node-0"}
        )


async def test_lost_join_reply_retains_one_activation_and_native_request(nebius_run):
    c = nebius_run
    for action in ("launch", "wireguard-node-0", "wireguard-gateway-0"):
        await c.invoke(action)
        await c.invoke()
    c.cloud.lose_action = True
    with pytest.raises(OperationRefused, match="SkyPilot"):
        await c.invoke("join-node-0")
    assert c.cloud.actions.count("create_activation") == 1
    c.cloud.lose_action = False
    replay = await c.invoke("join-node-0")
    joined = next(r for r in replay["requests"] if r["action"] == "join-node-0")
    assert joined["status"] == "SUCCEEDED" and joined["observed"] is True
    assert c.cloud.actions.count("create_activation") == 1
    assert len(c.hybrid_requests) == 2  # WireGuard and the original join only.
    async with c.connections.connect() as connection:
        raw = await connection.fetchval(
            "SELECT observation::text FROM controller_execution_accounting"
        )
        assert "private-test-only-activation" not in raw


async def test_revoked_consent_and_foreign_issue_cannot_observe_allocation(nebius_run):
    from fastapi import HTTPException

    c = nebius_run
    await c.invoke("launch")
    count = len(c.provider_calls)
    for options in ({"consent": False}, {"run_id": "foreign-issue"}):
        with pytest.raises(HTTPException):
            await c.invoke(**options)
    assert len(c.provider_calls) == count
    assert c.cloud.exists


async def test_failed_gateway_action_can_remove_owned_effects(nebius_run):
    c = nebius_run
    await c.invoke("launch")
    await c.invoke("wireguard-node-0")
    original_send = c.cloud.send_command

    def failed_send(**kwargs):
        response = original_send(**kwargs)
        c.cloud.commands[response["Command"]["CommandId"]]["Status"] = "Failed"
        return response

    c.cloud.send_command = failed_send
    failed = await c.invoke("wireguard-gateway-0")
    assert failed["requests"][-1]["status"] == "FAILED"
    assert failed["requests"][-1]["observed"] is False
    c.cloud.send_command = original_send
    await c.invoke("down")
    await c.invoke()
    cleaned = await c.invoke("cleanup-node-0")
    assert cleaned["requests"][-1]["observed"] is True
    assert not c.cloud.exists and not c.cloud.activations and not c.cloud.managed
    assert c.cloud.actions.count("create_activation") == 0
    assert c.provider_calls.count("/down") == 1
    # Cleanup closes the failed test without passing omitted provisioning steps.
    final = await c.invoke()
    assert final["operation_state"] == "failed"
    assert final["cleanup_confirmed"] and final["budget_released"]
    assert final["requests"][2]["status"] == "FAILED"
    assert final["requests"][2]["observed"] is False


@pytest.mark.parametrize("nebius_run", ["nebius", "aws"], indirect=True)
@pytest.mark.parametrize("down_status", ["SUCCEEDED", "FAILED"])
async def test_failed_node_setup_settles_only_after_original_down(
    nebius_run, down_status
):
    from harness_jobs.execution_plan import PlanProgress, confirmed_plan_progress

    c = nebius_run
    await c.invoke("launch")
    c.hybrid_status = "FAILED"
    c.down_status = down_status
    failed = await c.invoke("wireguard-node-0")
    assert failed["requests"][-1]["status"] == "FAILED"
    assert not failed["requests"][-1]["observed"]
    assert not failed["cleanup_confirmed"] and not failed["budget_released"]
    await c.invoke("down")
    final = await c.invoke()
    assert final["operation_state"] == "failed"
    assert final["cleanup_confirmed"] and final["budget_released"]
    assert [r["action"] for r in final["requests"]] == [
        "launch",
        "wireguard-node-0",
        "down",
    ]
    assert final["requests"][1]["status"] == "FAILED"
    assert final["requests"][1]["observed"] is False
    assert final["requests"][2]["status"] == down_status
    assert final["requests"][2]["observed"] is (down_status == "SUCCEEDED")
    assert c.cloud.actions.count("create_activation") == 0
    assert c.provider_calls.count("/down") == 1
    async with c.connections.connect() as connection:
        assert (
            await confirmed_plan_progress(connection, c.operation_id)
            is PlanProgress.RESOLVED_FAILURE
        )
        calls = await connection.fetch(
            "SELECT operation_kind,outcome FROM harness_provider_call_intent ORDER BY created_at"
        )
        assert len(calls) == 3
        assert calls[0]["outcome"].startswith("succeeded:")
        assert calls[1]["outcome"].startswith("absent:")
        assert calls[2]["outcome"].startswith(
            "succeeded:" if down_status == "SUCCEEDED" else "absent:"
        )
        assert await connection.fetchval(
            "SELECT closed_at IS NOT NULL FROM harness_operation_leases WHERE operation_id=$1",
            c.operation_id,
        )


@pytest.mark.parametrize(
    "barrier", ["present", "unknown", "active", "request", "actor"]
)
@pytest.mark.parametrize("down_status", ["SUCCEEDED", "FAILED"])
async def test_failed_node_setup_does_not_release_uncertain_cleanup(
    nebius_run, barrier, down_status
):
    c = nebius_run
    c.down_status = down_status
    await c.invoke("launch")
    c.hybrid_status = "FAILED"
    failed = await c.invoke("wireguard-node-0")
    request_id = failed["requests"][-1]["request_id"]
    if barrier in {"unknown", "active"}:
        c.hybrid_requests[request_id]["status"] = (
            "UNKNOWN" if barrier == "unknown" else "RUNNING"
        )
        with pytest.raises(OperationRefused):
            await c.invoke("down")
    else:
        await c.invoke("down")
        if barrier == "present":
            c.cloud.exists = True
            assert (await c.invoke())["operation_state"] == "running"
        elif barrier == "request":
            c.hybrid_requests[request_id]["handle"]["operation_id"] = "foreign"
            with pytest.raises(OperationRefused):
                await c.invoke()
        else:
            from fastapi import HTTPException

            with pytest.raises(HTTPException):
                await c.invoke(run_id="foreign")
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT state FROM harness_operations WHERE operation_id=$1",
                c.operation_id,
            )
            == "running"
        )
        if barrier in {"unknown", "active"}:
            assert (
                await connection.fetchval(
                    "SELECT stage FROM harness_provider_call_intent WHERE operation_kind='wireguard-node-0'"
                )
                == "intended"
            )
        assert (
            await connection.fetchval("SELECT state FROM operation_budget_reservations")
            == "confirmed"
        )


@pytest.mark.parametrize(
    "coverage", ["empty", "partial", "duplicate", "foreign", "wrong-query"]
)
@pytest.mark.parametrize("down_status", ["SUCCEEDED", "FAILED"])
async def test_failed_step_requires_complete_original_resource_observations(
    nebius_run, monkeypatch, coverage, down_status
):
    from dataclasses import replace

    c = nebius_run
    c.down_status = down_status
    await c.invoke("launch")
    c.hybrid_status = "FAILED"
    await c.invoke("wireguard-node-0")
    original = neo.NebiusFinalizer.observe_resources

    async def incomplete(self, *args):
        observed = await original(self, *args)
        assert len(observed) > 1
        if coverage == "empty":
            return []
        if coverage == "partial":
            return observed[:-1]
        if coverage == "duplicate":
            return observed[:-1] + [observed[0]]
        resource, observation = observed[0]
        if coverage == "wrong-query":
            return [
                (resource, replace(observation, queried_by="foreign")),
                *observed[1:],
            ]
        return [(replace(resource, resource_id="foreign"), observation), *observed[1:]]

    monkeypatch.setattr(neo.NebiusFinalizer, "observe_resources", incomplete)
    await c.invoke("down")
    final = await c.invoke()
    assert final["operation_state"] == "running"
    assert not final["cleanup_confirmed"] and not final["budget_released"]
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT stage FROM harness_provider_call_intent WHERE operation_kind='wireguard-node-0'"
            )
            == "intended"
        )
        assert (
            await connection.fetchval("SELECT count(*) FROM harness_allocation_seal")
            == 0
        )


@pytest.mark.parametrize("nebius_run", ["nebius", "aws"], indirect=True)
@pytest.mark.parametrize("presence", ["absent", "present", "unknown"])
async def test_sealed_interrupted_listing_resumes_with_fresh_proof(
    nebius_run, monkeypatch, presence, caplog
):
    import asyncio
    from dataclasses import replace
    from harness_jobs.inventory import InventoryAuthority, ResourcePresence

    c = nebius_run
    await c.invoke("launch")
    c.hybrid_status = "FAILED"
    c.down_status = "FAILED"
    await c.invoke("wireguard-node-0")
    await c.invoke("down")

    # Interrupt after the real seal commits, before its report is published.
    original_report = InventoryAuthority.observe_report

    async def interrupted_report(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(InventoryAuthority, "observe_report", interrupted_report)
    with pytest.raises(asyncio.CancelledError):
        await c.invoke()
    monkeypatch.setattr(InventoryAuthority, "observe_report", original_report)
    async with c.connections.connect() as connection:
        seal = await connection.fetchval(
            "SELECT sealed_revision FROM harness_allocation_seal"
        )
        assert seal

    # Its next retry starts a fresh native listing against the existing seal.
    # Cancellation during that listing leaves the exact in-progress token.
    original_discover = neo.NebiusFinalizer.discover
    discoveries = 0

    async def interrupted_listing(self, *args):
        nonlocal discoveries
        discoveries += 1
        if discoveries == 2:
            raise asyncio.CancelledError()
        return await original_discover(self, *args)

    monkeypatch.setattr(neo.NebiusFinalizer, "discover", interrupted_listing)
    with pytest.raises(asyncio.CancelledError):
        await c.invoke()
    monkeypatch.setattr(neo.NebiusFinalizer, "discover", original_discover)
    async with c.connections.connect() as connection:
        old_query = await connection.fetchval(
            "SELECT query_id FROM harness_provider_listing WHERE state='in_progress'"
        )
        assert old_query
        assert (
            await connection.fetchval(
                "SELECT sealed_revision FROM harness_allocation_seal"
            )
            == seal
        )

    c.cloud.exists = presence == "present"
    if presence == "unknown":
        original_observe = neo.NebiusFinalizer.observe_resources

        async def unknown(self, *args):
            observed = await original_observe(self, *args)
            resource, value = observed[0]
            return [
                (
                    resource,
                    replace(
                        value,
                        presence=ResourcePresence.UNKNOWN,
                        provider_state=None,
                        detail="provider unavailable",
                    ),
                ),
                *observed[1:],
            ]

        monkeypatch.setattr(neo.NebiusFinalizer, "observe_resources", unknown)
        with pytest.raises(
            OperationRefused, match="allocation reconciliation requires recovery"
        ):
            await c.invoke()
        assert "phase=validate_listing" in caplog.text
    else:
        final = await c.invoke()
        assert final["operation_state"] == (
            "failed" if presence == "absent" else "running"
        )
        assert final["cleanup_confirmed"] is (presence == "absent")
        assert final["budget_released"] is (presence == "absent")
        assert all(item["status"] == "FAILED" for item in final["requests"][1:])
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_execution_audit WHERE operation_id=$1 "
                "AND event='inventory.listing_failed' AND detail LIKE $2",
                c.operation_id,
                "%" + old_query,
            )
            == 1
        )
        # A new query replaces the provider row. Its old failure remains audited.
        current = await connection.fetch(
            "SELECT query_id,state FROM harness_provider_listing"
        )
        assert current and all(row["query_id"] != old_query for row in current)
        assert all(
            row["state"] == ("failed" if presence == "unknown" else "completed")
            for row in current
        )
        assert (
            await connection.fetchval(
                "SELECT sealed_revision FROM harness_allocation_seal"
            )
            == seal
        )
        assert await connection.fetchval(
            "SELECT state FROM operation_budget_reservations"
        ) == ("released" if presence == "absent" else "confirmed")


@pytest.mark.parametrize("reappeared", [False, True])
async def test_settled_prejoin_effects_use_fresh_finalizer_proof(
    nebius_run, monkeypatch, reappeared
):
    c = nebius_run
    await c.invoke("launch")
    c.hybrid_status = "FAILED"
    c.down_status = "FAILED"
    await c.invoke("wireguard-node-0")
    await c.invoke("down")
    async with c.connections.connect() as connection:
        outcomes = await connection.fetch(
            "SELECT outcome FROM harness_provider_call_intent WHERE operation_kind != 'launch'"
        )
        assert len(outcomes) == 2 and all(
            row["outcome"].startswith("absent:") for row in outcomes
        )
    c.cloud.exists = reappeared
    original = neo.NebiusFinalizer.observe_resources
    reads = 0

    async def counted(self, *args):
        nonlocal reads
        reads += 1
        return await original(self, *args)

    monkeypatch.setattr(neo.NebiusFinalizer, "observe_resources", counted)
    final = await c.invoke()
    assert reads == 2  # Finalizer listing and reconciliation, no earlier effect proof.
    assert final["operation_state"] == ("running" if reappeared else "failed")
    assert final["cleanup_confirmed"] is (not reappeared)
    assert final["budget_released"] is (not reappeared)
    assert final["requests"][1]["status"] == final["requests"][2]["status"] == "FAILED"
    assert not final["requests"][1]["observed"] and not final["requests"][2]["observed"]


async def test_failed_prejoin_finalizer_rechecks_absence_before_release(
    nebius_run, monkeypatch
):
    c = nebius_run
    await c.invoke("launch")
    c.hybrid_status = "FAILED"
    c.down_status = "FAILED"
    await c.invoke("wireguard-node-0")
    original = neo.NebiusFinalizer.observe_resources
    reads = 0

    async def reappeared(self, *args):
        nonlocal reads
        reads += 1
        observed = await original(self, *args)
        if reads == 1:
            # First proof can settle effects, but final publication must query again.
            c.cloud.exists = True
        return observed

    monkeypatch.setattr(neo.NebiusFinalizer, "observe_resources", reappeared)
    await c.invoke("down")
    final = await c.invoke()
    assert reads >= 2
    assert final["operation_state"] == "running"
    assert not final["cleanup_confirmed"] and not final["budget_released"]
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval("SELECT state FROM operation_budget_reservations")
            == "confirmed"
        )
        assert not await connection.fetchval(
            "SELECT closed_at IS NOT NULL FROM harness_operation_leases WHERE operation_id=$1",
            c.operation_id,
        )


@pytest.mark.parametrize("down_status", ["RUNNING", "UNKNOWN", "CANCELLED"])
async def test_failed_prejoin_requires_terminal_original_down(nebius_run, down_status):
    c = nebius_run
    await c.invoke("launch")
    c.hybrid_status = "FAILED"
    await c.invoke("wireguard-node-0")
    c.down_status = down_status
    if down_status == "UNKNOWN":
        # The Sky adapter rejects unknown values before settlement sees them.
        with pytest.raises(
            OperationRefused, match="SkyPilot request status unavailable"
        ):
            await c.invoke("down")
        with pytest.raises(
            OperationRefused, match="SkyPilot request status unavailable"
        ):
            await c.invoke()
    else:
        await c.invoke("down")
        final = await c.invoke()
        assert final["requests"][-1]["status"] == down_status
        assert final["operation_state"] == "running"
        assert not final["cleanup_confirmed"] and not final["budget_released"]
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_provider_call_intent WHERE outcome IS NOT NULL"
            )
            == 1
        )
        assert (
            await connection.fetchval("SELECT state FROM operation_budget_reservations")
            == "confirmed"
        )


async def test_failed_join_with_unobserved_node_cannot_close_as_prejoin(nebius_run):
    c = nebius_run
    for action in ("launch", "wireguard-node-0", "wireguard-gateway-0"):
        await c.invoke(action)
    c.hybrid_status = "FAILED"
    failed = await c.invoke("join-node-0")
    assert failed["requests"][-1]["status"] == "FAILED"
    assert c.cloud.managed
    node_name = next(iter(c.cloud.managed))
    await c.invoke("down")
    await c.invoke("cleanup-node-0")
    # Registration can create a Node before finalize records its UID. Removing
    # the SSM identity alone does not prove this unobserved node was removed.
    c.kube.nodes[node_name] = {"metadata": {"name": node_name, "uid": "orphan-uid"}}
    # Cleanup observed a 404 before this orphan appeared. The retained name
    # still participates in the finalizer after SSM deregistration; a 200 with
    # no originally captured UID is UNKNOWN and must refuse settlement.
    with pytest.raises(OperationRefused, match="allocation reconciliation"):
        await c.invoke()
    assert node_name in c.kube.nodes
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT state FROM harness_operations WHERE operation_id=$1",
                c.operation_id,
            )
            == "running"
        )
        assert (
            await connection.fetchval("SELECT state FROM operation_budget_reservations")
            == "confirmed"
        )
        assert (
            await connection.fetchval(
                "SELECT outcome FROM harness_provider_call_intent WHERE operation_kind='join-node-0'"
            )
        ).startswith("absent:")
    assert c.hybrid_requests[failed["requests"][-1]["request_id"]]["status"] == "FAILED"


@pytest.mark.parametrize("metadata_key", ["activations", "nodes"])
async def test_failed_prejoin_refuses_retained_join_metadata(nebius_run, metadata_key):
    c = nebius_run
    await c.invoke("launch")
    c.hybrid_status = "FAILED"
    await c.invoke("wireguard-node-0")
    async with c.connections.connect() as connection:
        raw = json.loads(
            await connection.fetchval(
                "SELECT observation::text FROM controller_execution_accounting WHERE operation_id=$1",
                c.operation_id,
            )
        )
        raw["nebius_execution"][metadata_key] = {"0": {"state": "unresolved"}}
        await connection.execute(
            "UPDATE controller_execution_accounting SET observation=$1::json WHERE operation_id=$2",
            json.dumps(raw),
            c.operation_id,
        )
    await c.invoke("down")
    final = await c.invoke()
    assert final["operation_state"] == "running"
    assert not final["cleanup_confirmed"] and not final["budget_released"]
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT stage FROM harness_provider_call_intent WHERE operation_kind='wireguard-node-0'"
            )
            == "intended"
        )


@pytest.mark.parametrize("nebius_run", ["nebius", "aws"], indirect=True)
async def test_failed_launch_with_captured_membership_settles_failed(nebius_run):
    from harness_jobs.approval import SpendEnvelope
    from harness_jobs.execution_plan import PlanProgress, confirmed_plan_progress

    c = nebius_run
    await c.composition.ledger.reserve(
        job_id="other-job",
        attempt_id="other-attempt",
        org_id=str(c.org_id),
        workspace_id=str(c.workload_id),
        envelope=SpendEnvelope(1, 60, 100),
    )
    c.launch_status = "FAILED"
    launched = await c.invoke("launch")
    assert launched["requests"][0]["status"] == "FAILED"
    assert c.cloud.exists
    await c.invoke("down")
    assert not c.cloud.exists
    final = await c.invoke()
    assert final["operation_state"] == "failed"
    assert final["cleanup_confirmed"] is True
    assert final["budget_released"] is True
    assert [r["action"] for r in final["requests"]] == ["launch", "down"]
    assert final["requests"][0]["status"] == "FAILED"
    assert final["requests"][0]["observed"] is False
    assert c.hybrid_requests == {}
    async with c.connections.connect() as connection:
        assert (
            await confirmed_plan_progress(connection, c.operation_id)
            is PlanProgress.RESOLVED_FAILURE
        )
        assert (
            await connection.fetchval(
                "SELECT state FROM harness_operations WHERE operation_id=$1",
                c.operation_id,
            )
            == "failed"
        )
        assert await connection.fetchval(
            "SELECT closed_at IS NOT NULL FROM harness_operation_leases WHERE operation_id=$1",
            c.operation_id,
        )
        calls = await connection.fetch(
            "SELECT operation_kind,outcome FROM harness_provider_call_intent WHERE operation_id=$1 ORDER BY created_at",
            c.operation_id,
        )
        assert len(calls) == 2
        assert calls[0]["outcome"].startswith("absent:")
        assert calls[1]["outcome"].startswith("succeeded:")
        assert (
            await connection.fetchval("SELECT count(*) FROM harness_allocation_seal")
            == 1
        )
        assert (
            await connection.fetchval("SELECT state FROM controller_capacity")
            == "retired"
        )
        assert (
            await connection.fetchval(
                "SELECT b.state FROM operation_budget_reservations b JOIN harness_operations o "
                "ON o.job_id=b.job_id AND o.attempt_id=b.attempt_id WHERE o.operation_id=$1",
                c.operation_id,
            )
            == "released"
        )
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_recovery_settlements WHERE operation_id=$1 AND delivered_at IS NOT NULL",
                c.operation_id,
            )
            == 1
        )
        assert (
            await connection.fetchval(
                "SELECT state FROM operation_budget_reservations WHERE job_id='other-job'"
            )
            == "reserved"
        )


@pytest.mark.parametrize("lost_after_commit", [False, True])
async def test_original_settlement_delivery_is_retryable_without_reexecution(
    nebius_run, monkeypatch, lost_after_commit
):
    from harness_jobs.admission import BudgetUnavailable

    c = nebius_run
    c.launch_status = "FAILED"
    await c.invoke("launch")
    await c.invoke("down")
    original = c.composition.ledger.deliver_settlement

    async def unavailable(**receipt):
        if lost_after_commit:
            await original(**receipt)
        raise BudgetUnavailable("test response unavailable")

    monkeypatch.setattr(c.composition.ledger, "deliver_settlement", unavailable)
    result = await c.invoke()
    assert result["operation_state"] == "failed" and result["cleanup_confirmed"]
    assert result["budget_released"] is False
    async with c.connections.connect() as connection:
        assert await connection.fetchval(
            "SELECT state FROM operation_budget_reservations"
        ) == ("released" if lost_after_commit else "confirmed")
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_recovery_settlements WHERE delivered_at IS NULL"
            )
            == 1
        )
    monkeypatch.setattr(c.composition.ledger, "deliver_settlement", original)
    provider_calls = list(c.provider_calls)
    for _ in range(2):
        result = await c.invoke()
        assert result["operation_state"] == "failed"
        assert result["requests"][0]["status"] == "FAILED"
        assert result["cleanup_confirmed"] and result["budget_released"]
    assert c.provider_calls == provider_calls
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM operation_settlement_receipts"
            )
            == 1
        )
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM operation_budget_reservations WHERE state='released'"
            )
            == 1
        )
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_recovery_settlements WHERE delivered_at IS NOT NULL"
            )
            == 1
        )


async def test_original_close_and_receipt_roll_back_together(nebius_run, monkeypatch):
    from app.services import direct_settlement

    c = nebius_run
    c.launch_status = "FAILED"
    await c.invoke("launch")
    await c.invoke("down")
    original = direct_settlement.record_settlement

    async def interrupted(*args, **kwargs):
        await original(*args, **kwargs)
        raise RuntimeError("test receipt interruption")

    monkeypatch.setattr(direct_settlement, "record_settlement", interrupted)
    with pytest.raises(RuntimeError, match="receipt interruption"):
        await c.invoke()
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval("SELECT state FROM harness_operations")
            == "running"
        )
        assert (
            await connection.fetchval("SELECT closed_at FROM harness_operation_leases")
            is None
        )
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_recovery_settlements"
            )
            == 0
        )
        assert (
            await connection.fetchval("SELECT state FROM operation_budget_reservations")
            == "confirmed"
        )
    monkeypatch.setattr(direct_settlement, "record_settlement", original)
    result = await c.invoke()
    assert result["operation_state"] == "failed" and result["budget_released"]


async def test_failed_launch_without_predown_handles_retains_unknown_cost(nebius_run):
    from app.models.controller_workload_submission import ControllerWorkloadSubmission

    c = nebius_run
    async with c.sessions.kw["bind"].begin() as connection:
        await connection.run_sync(ControllerWorkloadSubmission.__table__.create)
    c.launch_status = "FAILED"
    await c.invoke("launch")
    # Provider already cleaned up before our first owned inventory. Fresh absence
    # may close the failed operation, but cannot establish historical zero spend.
    c.cloud.exists = False
    await c.invoke("down")
    result = await c.invoke()
    assert result["operation_state"] == "failed"
    assert result["cleanup_confirmed"] and not result["budget_released"]
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval("SELECT count(*) FROM harness_allocation_seal")
            == 1
        )
        assert (
            await connection.fetchval(
                "SELECT outcome FROM harness_provider_call_intent WHERE operation_kind='launch'"
            )
        ).startswith("absent:")
        assert (
            await connection.fetchval("SELECT state FROM operation_budget_reservations")
            == "retained"
        )


@pytest.mark.parametrize("barrier", ["present", "consent", "actor"])
async def test_failed_launch_cleanup_rechecks_absence_and_original_authority(
    nebius_run, barrier
):
    from fastapi import HTTPException

    c = nebius_run
    c.launch_status = "FAILED"
    await c.invoke("launch")
    await c.invoke("down")
    if barrier == "present":
        c.cloud.exists = True
        assert (await c.invoke())["operation_state"] == "running"
    else:
        with pytest.raises(HTTPException):
            await c.invoke(
                **(
                    {"consent": False}
                    if barrier == "consent"
                    else {"run_id": "foreign"}
                )
            )
    async with c.connections.connect() as connection:
        assert not await connection.fetchval(
            "SELECT EXISTS(SELECT 1 FROM harness_allocation_seal)"
        )
        assert (
            await connection.fetchval(
                "SELECT state FROM harness_operations WHERE operation_id=$1",
                c.operation_id,
            )
            == "running"
        )


@pytest.mark.parametrize("status", ["PENDING", "RUNNING", "UNKNOWN"])
async def test_failed_launch_closure_never_converts_unresolved_request(
    nebius_run, status
):
    c = nebius_run
    c.launch_status = status
    if status == "UNKNOWN":
        with pytest.raises(OperationRefused, match="status unavailable"):
            await c.invoke("launch")
    else:
        await c.invoke("launch")
    with pytest.raises(OperationRefused):
        await c.invoke("down")
    assert c.cloud.exists
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_provider_call_intent"
            )
            == 1
        )
        assert not await connection.fetchval(
            "SELECT EXISTS(SELECT 1 FROM harness_allocation_seal)"
        )


async def test_serving_csr_receipt_uses_original_verified_identity(nebius_run):
    c = nebius_run
    for action in (
        "launch",
        "wireguard-node-0",
        "wireguard-gateway-0",
        "join-node-0",
        "finalize-node-0",
    ):
        result = await c.invoke(action)
    assert len(result["nodes"]) == 1
    pod = result["workload"][0]["spec"]["template"]["spec"]
    assert pod["nodeSelector"] == {"superplane.ai/capacity": result["cluster_name"]}
    assert pod["tolerations"] == [
        {
            "key": "superplane.ai/capacity",
            "operator": "Equal",
            "value": result["cluster_name"],
            "effect": "NoSchedule",
        },
        {
            "key": "eks.amazonaws.com/compute-type",
            "operator": "Equal",
            "value": "hybrid",
            "effect": "NoSchedule",
        },
    ]
    receipt = result["nodes"][0]
    node = c.kube.nodes[receipt["name"]]
    assert receipt["managed_instance_id"] == node["metadata"]["name"]
    assert receipt["uid"] == node["metadata"]["uid"]
    assert receipt["provider_id"] == node["spec"]["providerID"]
    assert receipt["managed_instance_id"] in c.cloud.managed


async def test_original_node_receipt_precedes_gpu_plugin_readiness(nebius_run):
    c = nebius_run
    request = c.kube.request

    async def plugin_selection(operation, target, method, path, **kwargs):
        if path.startswith("/api/v1/nodes/"):
            node = c.kube.nodes.get(path.rsplit("/", 1)[1])
            if node:
                # The installed DaemonSet cannot publish GPUs until the original
                # issue agent has applied its allocation label to this exact node.
                selected = "superplane.ai/capacity" in node["metadata"]["labels"]
                node["status"]["allocatable"]["nvidia.com/gpu"] = (
                    "1" if selected else "0"
                )
        return await request(operation, target, method, path, **kwargs)

    c.kube.request = plugin_selection
    for action in (
        "launch",
        "wireguard-node-0",
        "wireguard-gateway-0",
        "join-node-0",
        "finalize-node-0",
    ):
        pending = await c.invoke(action)
    receipt = pending["nodes"][0]
    assert receipt["gpus"] == 0
    assert pending["requests"][-1]["status"] == "SUCCEEDED"
    assert pending["requests"][-1]["observed"] is False
    node = c.kube.nodes[receipt["name"]]
    assert node["metadata"]["uid"] == receipt["uid"]
    node["metadata"]["labels"]["superplane.ai/capacity"] = pending["cluster_name"]
    ready = await c.invoke()
    assert ready["nodes"][0]["uid"] == receipt["uid"]
    assert ready["nodes"][0]["gpus"] == 1
    assert ready["requests"][-1]["observed"] is True
    assert len(c.hybrid_requests) == 3


@pytest.mark.parametrize("nebius_run", ["aws"], indirect=True)
@pytest.mark.parametrize("leaked", [None, "spot_requests", "network_interfaces"])
async def test_aws_empty_failure_requires_complete_inventory_before_settlement(
    nebius_run, leaked
):
    c = nebius_run
    c.launch_status = "FAILED"
    c.empty_launch = True
    failed = await c.invoke("launch")
    assert failed["requests"][0]["status"] == "FAILED"
    c.leaked_collection = leaked
    await c.invoke("down")
    if leaked:
        pending = await c.invoke()
        assert pending["operation_state"] == "running"
        assert not pending["budget_released"]
        async with c.connections.connect() as connection:
            assert not await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM harness_allocation_seal)"
            )
        c.leaked_collection = None
        await c.invoke()  # Observe the original down request after the leak disappears.
    final = await c.invoke()
    assert final["operation_state"] == "failed"
    assert final["cleanup_confirmed"] and final["budget_released"]
    assert c.provider_calls.count("/launch") == c.provider_calls.count("/down") == 1
    assert final["requests"][0]["status"] == "FAILED"
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval("SELECT state FROM operation_budget_reservations")
            == "released"
        )
        assert (
            await connection.fetchval("SELECT count(*) FROM harness_allocation_seal")
            == 1
        )
