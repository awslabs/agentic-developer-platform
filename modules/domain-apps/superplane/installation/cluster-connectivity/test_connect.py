import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location("cluster_connect", HERE / "connect.py")
connect = importlib.util.module_from_spec(spec)
spec.loader.exec_module(connect)
probe_spec = importlib.util.spec_from_file_location("cluster_probe", HERE / "probe.py")
probe = importlib.util.module_from_spec(probe_spec)
probe_spec.loader.exec_module(probe)


@pytest.fixture
def config():
    value = json.loads((HERE / "config.example.json").read_text())
    value["target"] = {
        "account_id": "444455556666",
        "cluster": "target",
        "profile": "target",
    }
    return value


def test_config_rejects_embedded_credentials(tmp_path, config):
    config["target"]["aws_secret_access_key"] = "sensitive"
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    with pytest.raises(connect.Refused, match="credentials"):
        connect.load_config(path)


def subnet(name, az="use1-az1", public=False, count=32):
    return {
        "SubnetId": name,
        "AvailabilityZoneId": az,
        "State": "available",
        "MapPublicIpOnLaunch": public,
        "AvailableIpAddressCount": count,
    }


def test_discovery_selection_is_stable_and_avoids_public_or_full_subnets():
    values = [
        subnet("subnet-b"),
        subnet("subnet-a"),
        subnet("subnet-c", "use1-az2"),
        subnet("subnet-d", "use1-az3", True),
        subnet("subnet-e", "use1-az4", count=2),
    ]
    assert connect.select_subnets(values) == ["subnet-a", "subnet-c"]
    assert connect.select_subnets(list(reversed(values))) == ["subnet-a", "subnet-c"]


@pytest.mark.parametrize(
    "selected", [["missing"], ["subnet-a", "subnet-a"], ["subnet-a", "subnet-b"]]
)
def test_explicit_invalid_subnets_refused(selected):
    with pytest.raises(connect.Refused):
        connect.select_subnets([subnet("subnet-a"), subnet("subnet-b")], selected)


def test_sts_wrong_account_prevents_cluster_or_network_access(
    tmp_path, config, monkeypatch
):
    connection = connect.Connection(config, tmp_path)
    calls = []

    def aws(side, *args):
        calls.append(args)
        return {"Account": "999900001111"}

    monkeypatch.setattr(connection, "aws", aws)
    with pytest.raises(connect.Refused, match="wrong account"):
        connection.discover()
    assert calls == [("sts", "get-caller-identity")]


def test_product_connection_uses_existing_credential_process(
    tmp_path, config, monkeypatch
):
    config["target"] = {
        "account_id": "444455556666",
        "cluster": "target",
        "connection_id": "conn",
        "product_id": "product",
        "project_id": "project",
    }
    monkeypatch.setattr(connect.shutil, "which", lambda _: "/opt/adp/bin/adp")
    connection = connect.Connection(config, tmp_path)
    content = connection.target_config.read_text()
    assert (
        "credential_process = /opt/adp/bin/adp aws session conn --product product --credential-process --project project"
        in content
    )
    assert "aws_secret_access_key" not in content
    assert connection.target_config.stat().st_mode & 0o077 == 0


def test_state_owner_is_checked_by_s3_with_selected_profile(
    tmp_path, config, monkeypatch
):
    connection = connect.Connection(config, tmp_path)
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        raise connect.Refused("S3 refused bucket owner")

    monkeypatch.setattr(connect, "run", run)
    with pytest.raises(connect.Refused, match="bucket owner"):
        connection.verify_state_bucket()
    assert calls == [
        [
            "aws",
            "--profile",
            config["state"]["profile"],
            "--region",
            config["state"]["region"],
            "s3api",
            "head-bucket",
            "--bucket",
            config["state"]["bucket"],
            "--expected-bucket-owner",
            config["state"]["account_id"],
        ]
    ]


def test_stage_uses_supported_backend_account_guard(tmp_path, config, monkeypatch):
    connection = connect.Connection(config, tmp_path)
    found = {
        side: {
            "arn": f"arn:aws:eks:us-east-1:{config[side]['account_id']}:cluster/{side}",
            "vpc_id": "vpc-example",
            "subnet_ids": ["subnet-example"],
        }
        for side in ("adp", "target")
    }
    monkeypatch.setattr(connection, "discover", lambda: found)
    monkeypatch.setattr(connection, "tf", lambda *args, **kwargs: "")
    directory = connection.stage()
    backend = json.loads((directory / "backend.json").read_text())
    assert backend["allowed_account_ids"] == [config["state"]["account_id"]]
    assert "expected_bucket_owner" not in backend
    assert backend["encrypt"] and backend["use_lockfile"]


@pytest.mark.parametrize(
    "actions", [["delete"], ["create", "delete"], ["delete", "create"]]
)
def test_saved_plan_rejects_deletion_or_replacement(actions):
    with pytest.raises(connect.Refused):
        connect.assert_plan(
            {
                "resource_changes": [
                    {"type": "aws_vpc_endpoint", "change": {"actions": actions}}
                ]
            }
        )


def test_saved_plan_rejects_cluster_lifecycle():
    with pytest.raises(connect.Refused):
        connect.assert_plan(
            {
                "resource_changes": [
                    {"type": "aws_eks_cluster", "change": {"actions": ["create"]}}
                ]
            }
        )


def test_saved_plan_allows_read_and_noop():
    connect.assert_plan(
        {
            "resource_changes": [
                {
                    "mode": "data",
                    "type": "aws_eks_cluster",
                    "change": {"actions": ["read"]},
                },
                {"type": "aws_vpc_endpoint", "change": {"actions": ["no-op"]}},
            ]
        }
    )


def test_apply_refuses_changed_config_before_any_aws_call(
    tmp_path, config, monkeypatch
):
    connection = connect.Connection(config, tmp_path)
    d = tmp_path / "connection"
    d.mkdir()
    for name in (
        "inputs.tfvars.json",
        "backend.json",
        ".terraform.lock.hcl",
        "reviewed.tfplan",
    ):
        (d / name).write_text("original")
    connect.write_json(
        d / "plan-receipt.json",
        {"config": "wrong", "files": connect.source_digest(d), "plan": "wrong"},
    )
    monkeypatch.setattr(
        connection,
        "discover",
        lambda: pytest.fail("AWS access before receipt validation"),
    )
    with pytest.raises(connect.Refused, match="changed"):
        connection.apply()


def test_apply_requires_explicit_action_before_reading_config(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "connect.py",
            "apply",
            "--config",
            str(tmp_path / "missing"),
            "--work-dir",
            str(tmp_path),
        ],
    )
    assert connect.main() == 1
    assert "--yes" in capsys.readouterr().err


def test_inpod_probe_refuses_public_dns_before_authentication(monkeypatch):
    # No AWS calls or TLS handshake may happen if DNS bypasses the endpoint.
    monkeypatch.setitem(
        sys.modules,
        "boto3",
        SimpleNamespace(Session=lambda **kw: pytest.fail("AWS was contacted")),
    )
    monkeypatch.setitem(sys.modules, "botocore.config", SimpleNamespace(Config=object))
    monkeypatch.setitem(
        sys.modules, "botocore.signers", SimpleNamespace(RequestSigner=object)
    )
    monkeypatch.setattr(
        probe.socket,
        "getaddrinfo",
        lambda *a, **kw: [(None, None, None, None, ("203.0.113.5", 443))],
    )
    report = probe.probe(
        {"target_endpoint": "https://cluster.example.com", "expected_ips": ["10.0.0.5"]}
    )
    assert report == {
        "status": "failed",
        "stage": "dns",
        "error_type": "ProbeFailure",
        "reason": "DNS does not resolve exclusively to this connection's endpoint",
        "completed_stages": [],
    }


def test_symlink_output_is_refused(tmp_path):
    target = tmp_path / "target"
    target.write_text("keep")
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(connect.Refused):
        connect.private_write(link, "replace")
    assert target.read_text() == "keep"


def test_probe_full_existing_gpu_path_keeps_credentials_and_logs_private(monkeypatch):
    calls = []
    sts = SimpleNamespace(
        get_caller_identity=lambda: {"Account": "444455556666"},
        meta=SimpleNamespace(service_model=SimpleNamespace(service_id="STS")),
    )
    session = SimpleNamespace(
        client=lambda *a, **kw: sts, get_credentials=lambda: object(), events=object()
    )
    signer = SimpleNamespace(
        generate_presigned_url=lambda *a,
        **kw: "https://sts.example.com/signed-private-token"
    )
    monkeypatch.setitem(
        sys.modules, "boto3", SimpleNamespace(Session=lambda **kw: session)
    )
    monkeypatch.setitem(
        sys.modules, "botocore.config", SimpleNamespace(Config=lambda **kw: None)
    )
    monkeypatch.setitem(
        sys.modules,
        "botocore.signers",
        SimpleNamespace(RequestSigner=lambda *a: signer),
    )
    monkeypatch.setattr(
        probe.socket,
        "getaddrinfo",
        lambda *a, **kw: [(None, None, None, None, ("10.0.0.5", 443))],
    )
    monkeypatch.setattr(
        probe.socket,
        "create_connection",
        lambda target, **kw: SimpleNamespace(close=lambda: None),
    )

    def wrap(sock, server_hostname):
        assert server_hostname == "cluster.example.com"
        return sock

    monkeypatch.setattr(
        probe.ssl,
        "create_default_context",
        lambda **kw: SimpleNamespace(wrap_socket=wrap),
    )

    class HTTP:
        def __init__(self, hostname, **kw):
            assert hostname == "cluster.example.com"

        def request(self, method, path, headers):
            assert headers["Authorization"].startswith("Bearer k8s-aws-v1.")
            calls.append(path)
            self.path = path

        def getresponse(self):
            if self.path.startswith("/api/v1/nodes/"):
                data = {
                    "status": {
                        "conditions": [{"type": "Ready", "status": "True"}],
                        "allocatable": {"nvidia.com/gpu": "1"},
                    }
                }
            elif self.path.endswith("/pods/probe"):
                data = {"spec": {"nodeName": "gpu-node"}}
            else:
                data = {"private-workload-output": "never print me"}
            return SimpleNamespace(
                status=200, read=lambda limit: json.dumps(data).encode()
            )

        def close(self):
            pass

    monkeypatch.setattr(probe.http.client, "HTTPSConnection", HTTP)
    monkeypatch.setattr(probe.shutil, "which", lambda _: "/usr/bin/kubectl")

    def execute(command, **kwargs):
        assert command[-2:] == ["--", "true"]
        path = Path(command[command.index("--kubeconfig") + 1])
        assert path.stat().st_mode & 0o077 == 0
        kube = json.loads(path.read_text())
        assert kube["users"][0]["user"]["token"].startswith("k8s-aws-v1.")
        assert not any("k8s-aws-v1" in arg for arg in command)
        assert kwargs["stdout"] == probe.subprocess.DEVNULL
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(probe.subprocess, "run", execute)
    result = probe.probe(
        {
            "target_endpoint": "https://cluster.example.com",
            "target_ca": "ZXhhbXBsZQ==",
            "expected_ips": ["10.0.0.5"],
            "region": "us-east-1",
            "target_cluster_arn": "arn:aws:eks:us-east-1:444455556666:cluster/example-target",
            "target_namespace": "test",
            "node": "gpu-node",
            "target_pod": "probe",
            "target_container": "probe",
        }
    )
    assert result["status"] == "passed"
    assert result["stages"] == [
        "dns",
        "tls",
        "runtime_identity",
        "kubernetes_authorized_read",
        "gpu_node_ready",
        "target_pod_placement",
        "gpu_node_logs",
        "gpu_node_exec",
    ]
    assert "never print me" not in json.dumps(result)
    assert any("/log?" in path for path in calls)
