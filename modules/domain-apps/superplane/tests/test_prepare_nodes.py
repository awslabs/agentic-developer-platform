"""Original hybrid identity, label scheduling and serving certificates work together."""

import base64
import copy
import importlib.util
import ipaddress
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

MODULE = Path(__file__).resolve().parents[1]
path = MODULE / "agent/skills/skypilot/scripts/prepare_nodes.py"
spec = importlib.util.spec_from_file_location("prepare_nodes", path)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


def fixture(count=1, model="example/model-a"):
    target = {
        "cluster_arn": "arn:aws:eks:eu-west-1:123456789012:cluster/example",
        "region": "eu-west-1",
        "role_arn": "arn:aws:iam::123456789012:role/registered",
        "endpoint": "https://cluster.example.test",
        "namespace": "workspace",
    }
    values, nodes = [], {}
    for index in range(count):
        name = f"mi-{index:017x}"
        value = {
            "deployment_id": f"deployment-{index}",
            "operation_id": f"operation-{index}",
            "cluster_name": f"sp-capacity-{index}",
            "target": target,
            "workload_kind": "serving" if index % 2 else "batch",
            "model": model,
            "compute": {"provider": "aws" if index % 2 else "nebius"},
            "nodes": [
                {
                    "name": name,
                    "managed_instance_id": name,
                    "uid": f"uid-{index}",
                    "provider_id": f"eks-hybrid:///eu-west-1/example/{name}",
                    "gateway_vpc_ip": f"192.0.2.{index + 1}",
                    "gpus": 0,
                    "ready": False,
                }
            ],
        }
        values.append(value)
        receipt = value["nodes"][0]
        nodes[name] = {
            "kind": "Node",
            "metadata": {
                "name": name,
                "uid": receipt["uid"],
                "resourceVersion": "5",
                "labels": {"existing": "keep"},
            },
            "spec": {
                "providerID": receipt["provider_id"],
                "taints": [{"key": "existing", "effect": "NoSchedule"}],
            },
            "status": {
                "addresses": [
                    {"type": "InternalIP", "address": receipt["gateway_vpc_ip"]}
                ]
            },
        }
    return values, nodes


class Kube:
    def __init__(self, nodes, csrs=()):
        self.nodes, self.csrs, self.writes = copy.deepcopy(nodes), list(csrs), []

    def __call__(self, *args, data=None):
        if args[:2] == ("get", "node"):
            return copy.deepcopy(self.nodes[args[2]])
        if args[:2] == ("get", "csr"):
            return (
                {"items": copy.deepcopy(self.csrs)}
                if args[2] == "-o"
                else copy.deepcopy(
                    next(c for c in self.csrs if c["metadata"]["name"] == args[2])
                )
            )
        self.writes.append((args, data))
        if args[:2] == ("patch", "node"):
            node = self.nodes[args[2]]
            patch = json.loads(args[args.index("-p") + 1])
            assert patch[:3] == [
                {
                    "op": "test",
                    "path": "/metadata/uid",
                    "value": node["metadata"]["uid"],
                },
                {
                    "op": "test",
                    "path": "/spec/providerID",
                    "value": node["spec"]["providerID"],
                },
                {
                    "op": "test",
                    "path": "/metadata/resourceVersion",
                    "value": node["metadata"]["resourceVersion"],
                },
            ]
            for step in patch[3:]:
                if step["path"] == "/metadata/labels":
                    node["metadata"]["labels"] = step["value"]
                else:
                    node["metadata"]["labels"][helper.CAPACITY] = step["value"]
            return copy.deepcopy(node)
        assert args[:2] == ("replace", "--raw") and args[2].endswith("/approval")
        for index, csr in enumerate(self.csrs):
            if csr["metadata"]["uid"] == data["metadata"]["uid"]:
                self.csrs[index] = data
        return data


@pytest.mark.parametrize(
    "count,model", [(1, "example/model-a"), (3, "another/model-b")]
)
def test_labels_before_gpu_ready_across_independent_children(count, model):
    values, nodes = fixture(count, model)
    kube = Kube(nodes)
    helper.executions([{"detail": v} for v in values])
    helper.prepare(values, kube)
    assert kube.writes == []
    result = helper.prepare(values, kube, apply=True)
    assert len(result["nodes"]) == count and result["execution_observation_required"]
    for value in values:
        node = kube.nodes[value["nodes"][0]["name"]]
        assert node["metadata"]["labels"] == {
            "existing": "keep",
            helper.CAPACITY: value["cluster_name"],
        }
        assert node["metadata"]["labels"][helper.CAPACITY] != value["operation_id"]
        assert node["spec"]["taints"] == [{"key": "existing", "effect": "NoSchedule"}]
    writes = len(kube.writes)
    helper.prepare(values, kube, apply=True)
    assert len(kube.writes) == writes


@pytest.mark.parametrize(
    "change", ["uid", "provider", "label", "address", "terminating"]
)
def test_foreign_or_replaced_nodes_never_receive_mutations(change):
    values, nodes = fixture()
    node = next(iter(nodes.values()))
    if change == "uid":
        node["metadata"]["uid"] = "replacement"
    elif change == "provider":
        node["spec"]["providerID"] = "foreign"
    elif change == "label":
        node["metadata"]["labels"][helper.CAPACITY] = "other-capacity"
    elif change == "address":
        node["status"]["addresses"][0]["address"] = "192.0.2.254"
    else:
        node["metadata"]["deletionTimestamp"] = "2030-01-01T00:00:00Z"
    kube = Kube(nodes)
    with pytest.raises(ValueError):
        helper.prepare(values, kube, apply=True)
    assert kube.writes == []


def test_original_serving_csr_is_validated_and_approved_idempotently():
    values, nodes = fixture()
    receipt = values[0]["nodes"][0]
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    csr = x509.CertificateSigningRequestBuilder().subject_name(
        x509.Name(
            [
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "system:nodes"),
                x509.NameAttribute(
                    NameOID.COMMON_NAME, "system:node:" + receipt["name"]
                ),
            ]
        )
    )
    csr = csr.add_extension(
        x509.SubjectAlternativeName(
            [
                x509.IPAddress(ipaddress.ip_address(receipt["gateway_vpc_ip"])),
                x509.DNSName(receipt["name"]),
            ]
        ),
        critical=False,
    ).sign(key, hashes.SHA256())
    original = {
        "apiVersion": "certificates.k8s.io/v1",
        "kind": "CertificateSigningRequest",
        "metadata": {"name": "original-csr", "uid": "csr-uid", "resourceVersion": "6"},
        "spec": {
            "signerName": "kubernetes.io/kubelet-serving",
            "username": "system:node:" + receipt["name"],
            "groups": ["system:nodes", "system:authenticated"],
            "usages": ["digital signature", "key encipherment", "server auth"],
            "request": base64.b64encode(
                csr.public_bytes(serialization.Encoding.PEM)
            ).decode(),
        },
        "status": {},
    }
    unrelated = copy.deepcopy(original)
    unrelated["metadata"]["name"] = "foreign-csr"
    unrelated["metadata"]["uid"] = "foreign-csr-uid"
    unrelated["spec"]["username"] = "system:node:other-node"
    kube = Kube(nodes, [unrelated, original])
    result = helper.prepare(values, kube, apply=True)
    assert result["nodes"][0]["serving_csrs"][0]["approved"]
    assert kube.csrs[0]["status"] == {}
    assert kube.csrs[1]["metadata"] == original["metadata"]
    writes = len(kube.writes)
    helper.prepare(values, kube, apply=True)
    assert len(kube.writes) == writes


def test_pending_receipts_do_not_guess_nodes():
    values, nodes = fixture()
    values[0]["nodes"] = []
    kube = Kube(nodes)
    result = helper.prepare(values, kube, apply=True)
    assert result["awaiting_node_receipts"] == [values[0]["operation_id"]]
    assert kube.writes == []


@pytest.mark.parametrize(
    "change",
    [
        None,
        "management-role",
        "account",
        "endpoint",
        "profile",
        "static-token",
        "region",
    ],
)
def test_preflight_verifies_actual_broker_role_and_kubeconfig_target(change):
    values, _ = fixture()
    caller = {
        "Account": "123456789012",
        "Arn": "arn:aws:sts::123456789012:assumed-role/registered/session",
    }
    config = {
        "clusters": [{"cluster": {"server": values[0]["target"]["endpoint"]}}],
        "users": [
            {
                "user": {
                    "exec": {
                        "command": "aws",
                        "args": [
                            "--region",
                            "eu-west-1",
                            "eks",
                            "get-token",
                            "--cluster-name",
                            "example",
                            "--output",
                            "json",
                        ],
                    }
                }
            }
        ],
    }
    if change == "management-role":
        caller["Arn"] = "arn:aws:sts::123456789012:assumed-role/management/session"
    elif change == "account":
        caller["Account"] = "000000000000"
    elif change == "endpoint":
        config["clusters"][0]["cluster"]["server"] = "https://other.example.test"
    elif change == "profile":
        config["users"][0]["user"]["exec"]["args"] += ["--profile", "management"]
    elif change == "static-token":
        config["users"][0]["user"] = {"token": "PRIVATE_TOKEN_SENTINEL"}
    elif change == "region":
        config["users"][0]["user"]["exec"]["args"][1] = "us-east-2"
    if change:
        with pytest.raises(ValueError):
            helper.identity(values[0]["target"], caller, config)
    else:
        helper.identity(values[0]["target"], caller, config)


def test_command_failures_preserve_denial_category_without_credential_output(
    monkeypatch,
):
    monkeypatch.setattr(
        helper.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(
            returncode=1,
            stderr="AccessDenied secret=PRIVATE_SENTINEL",
            stdout="TOKEN_SENTINEL",
        ),
    )
    with pytest.raises(ValueError) as error:
        helper.command(["aws", "sts", "get-caller-identity"])
    assert "AccessDenied" in str(error.value)
    assert "SENTINEL" not in str(error.value)
