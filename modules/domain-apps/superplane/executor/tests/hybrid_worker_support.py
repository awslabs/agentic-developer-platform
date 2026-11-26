"""External AWS/SSM and Kubernetes responses for the real protected worker."""

import ast
import base64
import ipaddress
import json
from copy import deepcopy
from functools import partial
from pathlib import Path

import httpx
from superplane_executor.node_command_plan import DOCUMENTS, canonical, digest
from superplane_executor.node_runner import (
    HYBRID_NODEADM_COMMIT,
    success_receipt,
    validate_node_config,
)
from test_node_runners import manifest

ACTIVATION = "12345678-1234-1234-1234-123456789abc"
MANAGED = "mi-0123456789abcdef0"
COMMAND = "12345678-1234-1234-1234-123456789abd"
CODE = "IsolatedFixtureActivationCode0123456789"
TRUST = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Principal": {"Service": "ssm.amazonaws.com"},
            "Action": "sts:AssumeRole",
        }
    ],
}


def descriptor(account, region):
    return {
        "version": 1,
        "runtime_manifest": manifest(),
        "bootstrap_wrapper_sha256": "b" * 64,
        "probe_wrapper_sha256": "c" * 64,
        "hybrid": {
            "role_arn": f"arn:aws:iam::{account}:role/hybrid",
            "role_id": "AROA" + "A" * 16,
            "trust_sha256": digest(TRUST),
            "wrapper_sha256": "d" * 64,
            "nodeadm_commit": HYBRID_NODEADM_COMMIT,
            "nodeadm_sha256": "e" * 64,
            "secret_key_arn": f"arn:aws:kms:{region}:{account}:key/12345678-1234-1234-1234-123456789abc",
        },
    }


def registered_binding(data):
    return {
        "aws_account_id": data["provider_account_id"],
        "region": data["cluster_arn"].split(":")[3],
        "cluster_arn": data["cluster_arn"],
        "endpoint": data["endpoint"],
        "namespace": data["namespace"],
        "namespace_uid": "original-namespace-uid",
        "cluster_created_at": "2026-01-01T00:00:00+00:00",
        "product_id": "fixture-product",
        "project_id": "fixture-project",
        "credential_reference_id": "approved",
        "role_arn": f"arn:aws:iam::{data['provider_account_id']}:role/approved",
    }


async def register_target(connection, operation, binding):
    receipt = {
        **binding,
        "schema_version": 1,
        "name": "workspace",
        "cluster_name": "workspace",
    }
    # Dedicated registrations have no membership rows, but the canonical target
    # query still joins the same tables used by namespace registrations.
    await connection.execute("""ALTER TABLE workspaces ADD COLUMN name text,
 ADD COLUMN operation_request_json text, ADD COLUMN operation_id uuid;
 CREATE TABLE cluster_memberships(workspace_id uuid,org_id uuid,cluster_id uuid,
 generation text,namespace text,state text);
 CREATE TABLE cluster_registration_requests(workspace_id uuid,org_id uuid,operation_id uuid);
 ALTER TABLE clusters ADD COLUMN name text, ADD COLUMN cloud_provider text, ADD COLUMN actual_state_json jsonb;
 ALTER TABLE cloud_accounts ADD COLUMN adp_credential_ids_json text, ADD COLUMN cross_account_role_arn text;""")
    await connection.execute(
        "UPDATE workspaces SET name='workspace',status='registered',operation_request_json=$2 WHERE id::text=$1",
        operation.grant.lease.workspace_id,
        canonical(receipt),
    )
    await connection.execute(
        "UPDATE clusters SET name='workspace',status='registered',cloud_provider='aws',actual_state_json=$2::jsonb WHERE workspace_id::text=$1",
        operation.grant.lease.workspace_id,
        canonical(
            {
                "external_registration": {
                    "namespace_uid": binding["namespace_uid"],
                    "cluster_created_at": binding["cluster_created_at"],
                    "binding_digest": digest(receipt),
                }
            }
        ),
    )
    await connection.execute(
        "UPDATE cloud_accounts SET adp_credential_ids_json=$2,cross_account_role_arn=$3 WHERE id::text=$1",
        operation.grant.lease.workspace_id,
        canonical([binding["credential_reference_id"]]),
        binding["role_arn"],
    )


async def schema(pool):
    path = (
        Path(__file__).resolve().parents[2]
        / "src/superplane-api/alembic/versions/039_controller_node_commands.py"
    )
    upgrade = next(
        node
        for node in ast.parse(path.read_text()).body
        if isinstance(node, ast.FunctionDef) and node.name == "upgrade"
    )
    async with pool.acquire() as connection:
        for statement in upgrade.body:
            await connection.execute(ast.literal_eval(statement.value.args[0]))
        submission = path.with_name("041_controller_workload_submissions.py")
        submission_upgrade = next(
            node
            for node in ast.parse(submission.read_text()).body
            if isinstance(node, ast.FunctionDef) and node.name == "upgrade"
        )
        for statement in submission_upgrade.body:
            await connection.execute(ast.literal_eval(statement.value.args[0]))
        snapshot = path.with_name("042_controller_cleanup_snapshots.py")
        snapshot_upgrade = next(
            node
            for node in ast.parse(snapshot.read_text()).body
            if isinstance(node, ast.FunctionDef) and node.name == "upgrade"
        )
        for statement in snapshot_upgrade.body:
            await connection.execute(ast.literal_eval(statement.value.args[0]))
        await connection.execute("""CREATE TABLE controller_batch_results (
 operation_id text PRIMARY KEY,org_id uuid NOT NULL,workspace_id uuid NOT NULL,
 deployment_id uuid NOT NULL,allocation_id text NOT NULL,plan_digest text NOT NULL,
 job_uid text NOT NULL,pod_uid text NOT NULL,content text NOT NULL,
 sha256 text NOT NULL,redacted boolean NOT NULL,
 captured_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
 CHECK(octet_length(content)<=16384));""")
        await connection.execute("""CREATE TABLE controller_serving_results (
 operation_id text PRIMARY KEY,org_id uuid NOT NULL,workspace_id uuid NOT NULL,
 deployment_id uuid NOT NULL,allocation_id text NOT NULL,plan_digest text NOT NULL,
 deployment_uid text NOT NULL,pod_uid text NOT NULL,model_name text NOT NULL,
 placement_json text NOT NULL,sizing_json text NOT NULL,content text NOT NULL,
 sha256 text NOT NULL,redacted boolean NOT NULL,product_run_id text,
 captured_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP);""")
        await connection.execute("""ALTER TABLE controller_node_commands
 DROP CONSTRAINT controller_node_commands_purpose_check,
 ADD CONSTRAINT controller_node_commands_purpose_check
 CHECK (purpose IN ('node-bootstrap','node-api-dns-tls','hybrid-bootstrap'));
 CREATE TABLE controller_hybrid_activations (
 reference text PRIMARY KEY,operation_id text NOT NULL,org_id text NOT NULL,
 workspace_id text NOT NULL,allocation_id text NOT NULL,plan_digest text NOT NULL,
 step_key text NOT NULL,instance_id text NOT NULL,region text NOT NULL,
 cluster_region text NOT NULL,account_id text NOT NULL,secret_ref text NOT NULL,
 activation_id text,state text NOT NULL DEFAULT 'prepared',
 UNIQUE(operation_id,instance_id),
 CHECK(state IN ('prepared','creating','created','publishing','published','uncertain','cleaning','cleaned'))
 );""")


class HybridCloud:
    def __init__(self, cloud, kube, approved):
        self.cloud, self.kube, self.approved = cloud, kube, approved
        self.original_client, self.original_request = cloud.client, kube.request
        self.activation = None
        self.parameter = None
        self.bootstrap = None
        self.probe = None
        self.sends = []
        self.inferences = []
        self.node_deleted = False
        self.node_cordoned = False
        self.deregistered = False
        cloud.client = self.client
        kube.request = self.request
        cloud.node_command_mode = True

    def client(self, service, region_name=None, **kwargs):
        delegate = self.original_client(service, region_name=region_name, **kwargs)
        fixture = self

        class Client:
            def __getattr__(self, name):
                handler = getattr(fixture, name, None)
                return (
                    partial(handler, region_name)
                    if handler
                    else getattr(delegate, name)
                )

        return Client()

    def describe_images(self, region, ImageIds):
        return {
            "Images": [
                {
                    "ImageId": image,
                    "State": "available",
                    "OwnerId": self.cloud.data["provider_account_id"],
                    "Architecture": "x86_64",
                    "Tags": [
                        {
                            "Key": "superplane-node-runtime-sha256",
                            "Value": manifest()["artifact_sha256"],
                        }
                    ],
                }
                for image in ImageIds
            ]
        }

    def get_role(self, region, RoleName):
        assert RoleName == "hybrid"
        return {
            "Role": {
                "Arn": self.approved["hybrid"]["role_arn"],
                "RoleId": self.approved["hybrid"]["role_id"],
                "AssumeRolePolicyDocument": TRUST,
            }
        }

    def describe_access_entry(self, region, **arguments):
        existing = self.original_client(
            "eks", region_name=region
        ).describe_access_entry(**arguments)
        if existing["accessEntry"]["type"] == "STANDARD":
            return existing
        principal = arguments["principalArn"]
        return {
            "accessEntry": {
                "principalArn": principal,
                "type": "HYBRID_LINUX"
                if principal.endswith("/hybrid")
                else "EC2_LINUX",
            }
        }

    def describe_document(self, region, Name, **arguments):
        name = Name.rsplit("/", 1)[1]
        document = next(value for value in DOCUMENTS.values() if value[0] == name)
        return {
            "Document": {
                "Name": name,
                "Owner": self.cloud.data["provider_account_id"],
                "DocumentVersion": "1",
                "DocumentType": "Command",
                "Status": "Active",
                "HashType": "Sha256",
                "Hash": document[1],
            }
        }

    def get_document(self, region, Name, **arguments):
        name = Name.rsplit("/", 1)[1]
        document = next(value for value in DOCUMENTS.values() if value[0] == name)
        filename = (
            "hybrid-bootstrap-document-v2.json"
            if document[0] == "SuperplaneHybridBootstrapV2"
            else document[2] + "-document.json"
        )
        content = (
            Path(__file__).resolve().parents[1] / "node-command" / filename
        ).read_text()
        return {
            "Name": name,
            "DocumentVersion": "1",
            "DocumentType": "Command",
            "Content": content,
        }

    def create_activation(self, region, **arguments):
        assert self.activation is None
        self.activation = {
            **arguments,
            "ActivationId": ACTIVATION,
            "RegistrationsCount": 0,
        }
        return {"ActivationId": ACTIVATION, "ActivationCode": CODE}

    def describe_activations(self, region, **arguments):
        return {"ActivationList": [self.activation] if self.activation else []}

    def delete_activation(self, region, ActivationId):
        assert region == self.bootstrap["cluster_region"] and ActivationId == ACTIVATION
        self.activation = None
        return {}

    def deregister_managed_instance(self, region, InstanceId):
        assert region == self.bootstrap["cluster_region"] and InstanceId == MANAGED
        self.deregistered = True
        return {}

    def delete_parameter(self, region, Name):
        assert (
            region == self.bootstrap["cluster_region"]
            and Name == self.parameter["Name"]
        )
        self.parameter = None
        return {}

    def put_parameter(self, region, **arguments):
        assert self.parameter is None and arguments["Value"] == CODE
        assert arguments["Type"] == "SecureString" and arguments["Overwrite"] is False
        self.parameter = arguments
        return {"Version": 1}

    def describe_parameters(self, region, **arguments):
        return {
            "Parameters": [
                {
                    "Name": self.parameter["Name"],
                    "Type": "SecureString",
                    "KeyId": self.parameter["KeyId"],
                    "Version": 1,
                }
            ]
            if self.parameter
            else []
        }

    def list_tags_for_resource(self, region, **arguments):
        return {"TagList": self.parameter["Tags"]}

    def describe_instance_information(self, region, Filters, **arguments):
        if Filters[0]["Key"] == "InstanceIds":
            identity = self.cloud.instance["InstanceId"]
            extra = {}
        elif self.bootstrap and not self.deregistered:
            identity = MANAGED
            extra = {"ActivationId": ACTIVATION, "ResourceType": "ManagedInstance"}
        else:
            return {"InstanceInformationList": []}
        return {
            "InstanceInformationList": [
                {
                    "InstanceId": identity,
                    "PingStatus": "Online",
                    "PlatformType": "Linux",
                    "AgentVersion": manifest()["ssm_agent_version"],
                    **extra,
                }
            ]
        }

    def send_command(self, region, **arguments):
        contract = json.loads(base64.b64decode(arguments["Parameters"]["Contract"][0]))
        assert CODE not in canonical(contract)
        self.sends.append((region, arguments))
        if contract["purpose"] in {"node-bootstrap", "hybrid-bootstrap"}:
            validate_node_config(contract["node_config"], contract)
            assert self.bootstrap is None
            assert arguments["InstanceIds"] == [self.cloud.instance["InstanceId"]]
            assert region == contract["region"]
            self.bootstrap = contract
            if contract["purpose"] == "hybrid-bootstrap":
                self.activation["RegistrationsCount"] = 1
        else:
            assert contract["purpose"] == "node-api-dns-tls" and self.bootstrap
            assert arguments["InstanceIds"] == [
                contract.get("managed_instance_id", contract["instance_id"])
            ]
            assert region == contract.get("cluster_region", contract["region"])
            self.probe = contract
        return {"Command": {"CommandId": COMMAND}}

    def get_command_invocation(self, region, **arguments):
        if (
            self.bootstrap
            and self.bootstrap["purpose"] == "node-bootstrap"
            and not self.probe
        ):
            return {
                **arguments,
                "DocumentName": DOCUMENTS["node-bootstrap"][0],
                "DocumentVersion": "1",
                "Status": "Success",
                "StatusDetails": "Success",
                "ResponseCode": 0,
                "StandardErrorContent": "",
                "StandardOutputContent": canonical(success_receipt(self.bootstrap)),
            }
        contract = self.probe
        assert contract and arguments["InstanceId"] == contract.get(
            "managed_instance_id", contract["instance_id"]
        )
        address = str(next(ipaddress.ip_network(contract["cidrs"][0]).hosts()))
        probe = {
            "version": 1,
            "nonce": contract["nonce"],
            "source": "node",
            "url": contract["endpoint"],
            "addresses": [address],
            "responses": [{"address": address, "status": 200}],
            "tls_verified": True,
        }
        return {
            **arguments,
            "DocumentName": DOCUMENTS["node-api-dns-tls"][0],
            "DocumentVersion": "1",
            "Status": "Success",
            "StatusDetails": "Success",
            "ResponseCode": 0,
            "StandardErrorContent": "",
            "StandardOutputContent": canonical(success_receipt(contract, probe)),
        }

    async def request(self, operation, target, method, path, **arguments):
        if self.bootstrap and self.bootstrap["purpose"] == "node-bootstrap":
            return await self.original_request(
                operation, target, method, path, **arguments
            )
        if path == "/api/v1/namespaces/tenant-a":
            return httpx.Response(
                200,
                json={
                    "metadata": {"name": "tenant-a", "uid": "original-namespace-uid"},
                    "status": {"phase": "Active"},
                },
            )
        if "/secrets/model-access" in path:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "token": base64.b64encode(
                            b"isolated-serving-token-" + b"a" * 32
                        ).decode()
                    }
                },
            )
        if path.endswith("/proxy/healthz"):
            return httpx.Response(200 if arguments.get("headers") else 401)
        if path.endswith("/proxy/v1/chat/completions"):
            assert method == "POST"
            assert arguments["body"]["model"] == "fixture/pinned-model"
            assert (
                arguments["headers"]["X-Superplane-Token"]
                == "isolated-serving-token-" + "a" * 32
            )
            self.inferences.append(deepcopy(arguments["body"]))
            return httpx.Response(
                200,
                json={
                    "model": "fixture/pinned-model",
                    "choices": [{"message": {"content": "isolated hybrid inference"}}],
                },
            )
        deployments = [
            obj for obj in self.kube.stored.values() if obj["kind"] == "Deployment"
        ]
        if deployments and ("/pods" in path or "/replicasets" in path):
            assert len(deployments) == 1 and method == "GET"
            deployment = deployments[0]
            metadata = deployment["metadata"]
            replica = {
                "metadata": {
                    "name": "original-replica",
                    "uid": "original-replica-uid",
                    "namespace": metadata["namespace"],
                    "ownerReferences": [
                        {
                            "apiVersion": "apps/v1",
                            "kind": "Deployment",
                            "name": metadata["name"],
                            "uid": metadata["uid"],
                            "controller": True,
                        }
                    ],
                },
                "spec": {"template": deepcopy(deployment["spec"]["template"])},
            }
            pod = deepcopy(deployment["spec"]["template"])
            pod["metadata"].update(
                name="serving-pod",
                uid="serving-pod-uid",
                namespace=metadata["namespace"],
                ownerReferences=[
                    {
                        "apiVersion": "apps/v1",
                        "kind": "ReplicaSet",
                        "name": "original-replica",
                        "uid": "original-replica-uid",
                        "controller": True,
                    }
                ],
            )
            pod["spec"]["nodeName"] = MANAGED
            pod["status"] = {
                "phase": "Running",
                "conditions": [{"type": "Ready", "status": "True"}],
            }
            if "/replicasets" in path:
                return httpx.Response(
                    200, json={"items": [replica]} if "?" in path else replica
                )
            return httpx.Response(200, json={"items": [pod]} if "?" in path else pod)
        if path.startswith("/api/v1/nodes"):
            if hasattr(self.kube, "requests"):
                self.kube.requests.append((method, path))
            node = None
            if self.bootstrap and not self.node_deleted:
                node = {
                    "metadata": {
                        "name": MANAGED,
                        "uid": "original-hybrid-node",
                        "resourceVersion": "1",
                        "labels": {
                            "eks.amazonaws.com/compute-type": "hybrid",
                            **dict(
                                label.split("=", 1)
                                for label in self.bootstrap["node_config"]["spec"][
                                    "kubelet"
                                ]["flags"][0]
                                .removeprefix("--node-labels=")
                                .split(",")
                            ),
                        },
                    },
                    "spec": {
                        "providerID": f"eks-hybrid:///{self.bootstrap['cluster_region']}/{self.bootstrap['cluster_arn'].split('/')[-1]}/{MANAGED}",
                        "unschedulable": self.node_cordoned,
                    },
                    "status": {
                        "conditions": [{"type": "Ready", "status": "True"}],
                        "allocatable": {"nvidia.com/gpu": "1"},
                        "addresses": [
                            {
                                "type": "InternalIP",
                                "address": self.cloud.instance["PrivateIpAddress"],
                            }
                        ],
                    },
                }
            if path.startswith("/api/v1/nodes?"):
                return httpx.Response(200, json={"items": [node] if node else []})
            assert path == "/api/v1/nodes/" + MANAGED
            if method == "PATCH":
                assert arguments["body"] == [
                    {
                        "op": "test",
                        "path": "/metadata/uid",
                        "value": "original-hybrid-node",
                    },
                    {"op": "test", "path": "/metadata/resourceVersion", "value": "1"},
                    {"op": "add", "path": "/spec/unschedulable", "value": True},
                ]
                self.node_cordoned = True
                node["spec"]["unschedulable"] = True
            elif method == "DELETE":
                assert (
                    arguments["body"]["preconditions"]["uid"] == "original-hybrid-node"
                )
                self.node_deleted = True
                return httpx.Response(200, json={})
            else:
                assert method == "GET"
            return httpx.Response(200, json=node) if node else httpx.Response(404)
        response = await self.original_request(
            operation, target, method, path, **arguments
        )
        if response.status_code == 200 and "/pods" in path:
            document = response.json()
            pods = document.get("items", [document])
            for pod in pods:
                pod["spec"]["nodeName"] = MANAGED
                pod["status"]["containerStatuses"][0]["state"]["terminated"][
                    "message"
                ] = canonical(
                    {
                        "superplane_result_version": 1,
                        "text": "isolated hybrid workload result",
                    }
                )
            return httpx.Response(200, json=document)
        return response
