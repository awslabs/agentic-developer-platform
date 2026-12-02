"""Registered readiness only accepts operation-bound Product proof from Gateway."""

import base64
import json
import re
import ssl
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import certifi
import httpx
import pytest
from superplane_contracts.registered_profiles import (
    RUNTIME_CHECKS,
    render_registered_profiles,
)
from botocore.exceptions import ClientError
from botocore.credentials import Credentials
from harness_jobs.identity import (
    OperationRefused,
    OperationRequest,
    encode_payload,
    payload_digest,
)
from superplane_executor.authority import GatewayAuthority
from superplane_executor.registered_profile_probe import probe_installed_adapter
from superplane_executor.registered_readiness import (
    CHECKS,
    PREFLIGHT,
    digest,
    inspector,
    namespace_exists,
    observe_target,
    pinned_context,
    spot_launch_permission,
)
from superplane_executor.task_worker import registered_probe

ACCOUNT = "000000000002"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/fixture-provider"


def test_worker_image_includes_the_single_maintained_read_only_selector(tmp_path):
    module = Path(__file__).resolve().parents[2]
    dockerfile = (module / "executor/Dockerfile").read_text()
    assert "site-packages/app/services/registered_profiles.py" not in dockerfile
    assert (
        "from superplane_executor.registered_profile_probe import probe_installed_adapter"
        in dockerfile
    )

    code = (
        "from superplane_executor.registered_profile_probe import probe_installed_adapter; "
        "assert callable(probe_installed_adapter)"
    )
    subprocess.run(
        [sys.executable, "-I", "-c", code],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )


def target():
    return {
        "aws_account_id": ACCOUNT,
        "region": "us-west-2",
        "cluster_arn": f"arn:aws:eks:us-west-2:{ACCOUNT}:cluster/fixture",
        "endpoint": "https://fixture.example.invalid",
        "namespace": "models",
        "namespace_uid": "namespace-uid",
        "cluster_created_at": "creation-time",
        "product_id": "product-a",
        "project_id": "project-a",
        "credential_reference_id": "connection-a",
        "role_arn": ROLE,
    }


def launch_probe():
    return {
        "region": "us-west-2",
        "image_id": "ami-00000000000000001",
        "instance_type": "g5.xlarge",
        "subnet_id": "subnet-00000000000000001",
        "security_group_ids": ["sg-00000000000000001"],
        "instance_profile_arn": f"arn:aws:iam::{ACCOUNT}:instance-profile/fixture-node",
    }


def test_spot_permission_requires_exact_dry_run_response():
    proof = launch_probe()
    state = {"code": "DryRunOperation"}

    def run_instances(**kwargs):
        assert kwargs == {
            "ImageId": proof["image_id"],
            "InstanceType": proof["instance_type"],
            "SubnetId": proof["subnet_id"],
            "SecurityGroupIds": proof["security_group_ids"],
            "IamInstanceProfile": {"Arn": proof["instance_profile_arn"]},
            "InstanceMarketOptions": {
                "MarketType": "spot",
                "SpotOptions": {"SpotInstanceType": "one-time"},
            },
            "MinCount": 1,
            "MaxCount": 1,
            "TagSpecifications": [
                {
                    "ResourceType": kind,
                    "Tags": [
                        {"Key": "superplane-capacity", "Value": "sp-registration-probe"}
                    ],
                }
                for kind in ("instance", "volume", "network-interface")
            ],
            "DryRun": True,
        }
        if state["code"]:
            raise ClientError({"Error": {"Code": state["code"]}}, "RunInstances")
        return {"Instances": []}

    session = SimpleNamespace(
        client=lambda service, *, region_name: (
            SimpleNamespace(
                run_instances=run_instances,
                describe_instance_types=lambda **kwargs: {
                    "InstanceTypes": [
                        {
                            "InstanceType": proof["instance_type"],
                            "GpuInfo": {"Gpus": [{"Count": 1}]},
                        }
                    ]
                },
            )
            if (service, region_name) == ("ec2", proof["region"])
            else None
        )
    )
    assert spot_launch_permission(session, proof) is True
    state["code"] = "UnauthorizedOperation"
    assert spot_launch_permission(session, proof) is False
    state["code"] = "InvalidAMIID.NotFound"
    assert spot_launch_permission(session, proof) is False
    state["code"] = None
    with pytest.raises(OperationRefused, match="Spot dry-run proof unavailable"):
        spot_launch_permission(session, proof)
    session.client = lambda *_args, **_kwargs: SimpleNamespace(
        describe_instance_types=lambda **_kwargs: {
            "InstanceTypes": [{"InstanceType": proof["instance_type"]}]
        }
    )
    assert spot_launch_permission(session, proof) is False


def approved_operation(*, run_id="run-a"):
    parameters = {
        "credential_id": "connection-a",
        "credential_service": "aws",
        "credential_label": "product",
        "provider": "aws",
        "provider_account_id": ACCOUNT,
    }
    if run_id is not None:
        parameters["product_run_id"] = run_id
    request = OperationRequest("provision", "fixture", parameters)
    return SimpleNamespace(
        request=request,
        request_payload=encode_payload(request),
        plan_digest=payload_digest(request),
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                operation_id="operation-a", org_id="org-a", workspace_id="workspace-a"
            )
        ),
    )


@pytest.mark.asyncio
async def test_protected_worker_probe_requires_product_and_exact_profile(
    tmp_path, monkeypatch
):
    assert set(RUNTIME_CHECKS) == CHECKS
    binding = target()
    profile = {
        "selector": {
            key: binding[key]
            for key in (
                "aws_account_id",
                "product_id",
                "project_id",
                "credential_reference_id",
                "role_arn",
            )
        },
        "plan": {
            "provider": "aws",
            "spot": True,
            "node_count": 1,
            "physical_gpus": 1,
            "max_cost_micros": 100_000,
            "max_runtime_seconds": 900,
            "model_options": {"model_name": "fixture/model"},
            "workload": {"kind": "serving"},
            "region": "us-west-2",
        },
    }
    path = tmp_path / "profiles.json"
    path.write_text(render_registered_profiles("org-a", "adp-a", {"model": profile}))
    run, workload = tmp_path / "run", tmp_path / "workload"
    run.write_text("bound-run-credential")
    workload.write_text("bound-pod-token")
    session = Mock()
    session.get_credentials.return_value = Credentials("test-access", "test-secret")
    observed = []
    state = {"changes": {}, "status": 200, "revoke_after_observation": False}

    def gateway(request):
        observed.append(request)
        assert request.headers["X-Adp-Run-Credential"] == "bound-run-credential"
        assert request.headers["X-Adp-Workload-Token"] == "bound-pod-token"
        assert "Authorization" in request.headers
        if request.url.path != PREFLIGHT:
            assert request.url.path.endswith("/provider-session")
            return httpx.Response(403)
        initial = request.content == b'{"operation_id":"operation-a"}'
        assert (
            initial
            or request.content == b'{"operation_id":"operation-a","region":"us-west-2"}'
        )
        proof = {
            "version": 2,
            "admits_work": False,
            "operation_id": "operation-a",
            "org_id": "org-a",
            "workspace_id": "workspace-a",
            "credential_id": "connection-a",
            "account_id": ACCOUNT,
            "role_arn": ROLE,
            "product_id": "product-a",
            "project_id": "project-a",
            "product_run_id": "run-a",
            "binding_digest": digest(binding),
            "authority_expires_at": (
                datetime.now(UTC) + timedelta(minutes=2)
            ).isoformat(),
            "checks": {"product_worker_delivery": False, "consent": True},
        }
        proof.update(state["changes"])
        if initial:
            proof.update(
                registered_target={
                    "schema_version": 1,
                    "name": "fixture",
                    "cluster_name": "fixture",
                    **binding,
                },
                adp_org_id="adp-a",
                admits_work=False,
            )
        return httpx.Response(state["status"], json=proof)

    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as client:
        authority = GatewayAuthority(
            endpoint="https://gateway.example.invalid",
            region="us-east-1",
            run_credential_file=run,
            workload_token_file=workload,
            session=session,
            client=client,
        )

        async def inspect_target(*_):
            if state["revoke_after_observation"]:
                state["changes"] = {
                    "checks": {"product_worker_delivery": False, "consent": False}
                }
            return await observed_checks()

        async def probe(operation):
            return await probe_installed_adapter(
                path,
                "org-a",
                "adp-a",
                binding,
                inspector(
                    authority,
                    operation,
                    observe=inspect_target,
                ),
                operation_id=operation.grant.lease.operation_id,
            )

        assert await probe(approved_operation()) == {
            "available": True,
            "profiles": ["model"],
            "missing": [],
        }
        partial = await probe_installed_adapter(
            path,
            "org-a",
            "adp-a",
            binding,
            inspector(
                authority,
                approved_operation(),
                observe=lambda *_: partial_checks(),
            ),
            operation_id="operation-a",
        )
        assert partial == {
            "available": False,
            "profiles": ["model"],
            "missing": ["provider_actions", "network"],
        }
        state["revoke_after_observation"] = True
        assert not (await probe(approved_operation()))["available"]
        state["revoke_after_observation"] = False
        state["changes"] = {}
        for changes in (
            {"version": 1},
            {"role_arn": "arn:aws:iam::000000000003:role/other"},
            {"product_id": "product-b"},
            {"product_run_id": "other-run"},
            {"binding_digest": "0" * 64},
            {"checks": {"product_worker_delivery": False}},
            {
                "authority_expires_at": (
                    datetime.now(UTC) - timedelta(seconds=1)
                ).isoformat()
            },
        ):
            state["changes"] = changes
            assert not (await probe(approved_operation()))["available"]
        state["changes"] = {}
        assert not (await probe(approved_operation(run_id=None)))["available"]
        state["status"] = 403
        assert not (await probe(approved_operation()))["available"]
        state["status"] = 200
        monkeypatch.setenv("SUPERPLANE_CONTROLLER_PROFILES_FILE", str(path))
        assert not (
            await registered_probe(authority, approved_operation(), adp_org_id="adp-a")
        )["available"]
        state["changes"] = {
            "checks": {"product_worker_delivery": False, "consent": False}
        }
        assert not (
            await registered_probe(authority, approved_operation(), adp_org_id="adp-a")
        )["available"]
        state["changes"] = {"workspace_id": "other"}
        with pytest.raises(
            OperationRefused, match="registered target authority unavailable"
        ):
            await registered_probe(authority, approved_operation(), adp_org_id="adp-a")
    assert len(observed) >= 15
    assert any(request.url.path.endswith("/provider-session") for request in observed)


async def observed_checks():
    return dict.fromkeys(CHECKS - {"executor", "consent"}, True)


async def partial_checks():
    return {
        "provider_identity": True,
        "provider_trust": True,
        "product_worker_delivery": True,
    }


@pytest.mark.asyncio
async def test_product_session_observation_reads_only_exact_eks_target(monkeypatch):
    from superplane_executor import provider_session, registered_readiness

    binding = target() | {"cluster_created_at": "2026-01-01T00:00:00+00:00"}
    state = {
        "identity": {
            "Account": ACCOUNT,
            "Arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/fixture-provider/probe",
            "UserId": "AROA" + "A" * 17 + ":probe",
        },
        "cluster": {
            "arn": binding["cluster_arn"],
            "endpoint": binding["endpoint"],
            "status": "ACTIVE",
            "createdAt": datetime(2026, 1, 1, tzinfo=UTC),
        },
    }
    calls = []

    def namespace(session, selected, cluster):
        assert session is provider_session_instance
        assert selected == binding
        assert cluster == state["cluster"]
        calls.append("get_namespace")
        return True

    monkeypatch.setattr(registered_readiness, "namespace_exists", namespace)

    class Client:
        def __init__(self, service):
            self.service = service

        def get_caller_identity(self):
            calls.append("get_caller_identity")
            return state["identity"]

        def describe_cluster(self, *, name):
            calls.append(("describe_cluster", name))
            return state

    session = SimpleNamespace(
        _superplane_role_arn=ROLE,
        _superplane_role_id="AROA" + "A" * 17,
        client=lambda service, *, region_name: (
            Client(service) if region_name == binding["region"] else None
        ),
    )
    provider_session_instance = session

    async def session_for(authority, operation, region):
        assert (authority, operation, region) == (
            "signed-gateway",
            "paid-operation",
            binding["region"],
        )
        return session

    monkeypatch.setattr(provider_session, "session_for", session_for)
    assert await observe_target("signed-gateway", "paid-operation", binding) == {
        "provider_identity": True,
        "provider_trust": True,
        "product_worker_delivery": True,
        "network": True,
        "provider_actions": False,
    }
    assert calls == [
        "get_caller_identity",
        ("describe_cluster", "fixture"),
        "get_namespace",
    ]
    for key, changed in (
        ("Account", "000000000003"),
        ("Arn", f"arn:aws:sts::{ACCOUNT}:assumed-role/other/probe"),
        ("UserId", "AROA" + "B" * 17 + ":probe"),
        ("UserId", "AROA" + "A" * 17 + ":other"),
    ):
        original = state["identity"][key]
        state["identity"][key] = changed
        with pytest.raises(
            OperationRefused, match="registered provider identity changed"
        ):
            await observe_target("signed-gateway", "paid-operation", binding)
        assert calls[-1] == "get_caller_identity"
        state["identity"][key] = original
    for field, changed in (
        ("arn", "arn:aws:eks:us-west-2:000000000002:cluster/recreated"),
        ("endpoint", "https://other.example.invalid"),
        ("status", "DELETING"),
        ("createdAt", datetime(2026, 2, 1, tzinfo=UTC)),
    ):
        original = state["cluster"][field]
        state["cluster"][field] = changed
        with pytest.raises(
            OperationRefused, match="registered provider target changed"
        ):
            await observe_target("signed-gateway", "paid-operation", binding)
        state["cluster"][field] = original
    session._superplane_role_arn = f"arn:aws:iam::{ACCOUNT}:role/other"
    with pytest.raises(OperationRefused, match="registered provider role unavailable"):
        await observe_target("signed-gateway", "paid-operation", binding)


@pytest.mark.parametrize("host", ["fixture.example.invalid", "FIXTURE.example.invalid"])
def test_namespace_probe_reads_only_bound_uid_with_cluster_ca(monkeypatch, host):
    from superplane_bootstrap import closed_cleanup_kube
    from superplane_executor import registered_readiness

    binding = target()
    binding["endpoint"] = "https://" + host
    cluster = {"certificateAuthority": {"data": "pinned-ca"}}
    session = object()
    calls = []
    observed = {
        "metadata": {"name": "models", "uid": binding["namespace_uid"]},
        "status": {"phase": "Active"},
    }
    status = [200]

    def cluster_token(selected, target):
        assert selected is session
        assert (target.region, target.cluster_name) == ("us-west-2", "fixture")
        return "signed-token"

    monkeypatch.setattr(closed_cleanup_kube, "token", cluster_token)
    monkeypatch.setattr(
        registered_readiness,
        "pinned_context",
        lambda data: "pinned-context" if data == "pinned-ca" else None,
    )

    class Connection:
        def __init__(self, host, port, **kwargs):
            assert (host, port, kwargs) == (
                "fixture.example.invalid",
                443,
                {"context": "pinned-context", "timeout": 15},
            )

        def request(self, method, path, *, headers):
            calls.append((method, path, headers))

        def getresponse(self):
            return SimpleNamespace(
                status=status[0],
                read=lambda limit: json.dumps(observed).encode(),
            )

        def close(self):
            calls.append("closed")

    def probe():
        return namespace_exists(
            session, binding, cluster, connection_factory=Connection
        )

    assert probe() is True
    assert calls[:2] == [
        (
            "GET",
            "/api/v1/namespaces/models",
            {"Authorization": "Bearer signed-token", "Accept": "application/json"},
        ),
        "closed",
    ]
    status[0] = 403
    assert probe() is False
    status[0] = 200
    observed["metadata"]["uid"] = "recreated-uid"
    with pytest.raises(OperationRefused, match="registered namespace changed"):
        probe()
    assert calls[-1] == "closed"
    binding["endpoint"] = "https://other.example.invalid/redirect"
    with pytest.raises(OperationRefused, match="registered namespace endpoint invalid"):
        probe()


def test_namespace_context_trusts_only_the_pinned_ca():
    certificate = re.search(
        r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
        Path(certifi.where()).read_text(),
        re.DOTALL,
    ).group()
    context = pinned_context(base64.b64encode(certificate.encode()).decode())
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert len(context.get_ca_certs()) == 1
    with pytest.raises(ValueError):
        pinned_context("invalid-ca")


@pytest.mark.asyncio
async def test_signed_worker_observes_product_session_and_bound_namespace(
    tmp_path, monkeypatch
):
    import boto3
    from superplane_executor import provider_session, registered_readiness

    binding = target() | {"cluster_created_at": "2026-01-01T00:00:00+00:00"}
    profile = {
        "selector": {
            key: binding[key]
            for key in (
                "aws_account_id",
                "product_id",
                "project_id",
                "credential_reference_id",
                "role_arn",
            )
        },
        "plan": {
            "provider": "aws",
            "spot": True,
            "node_count": 1,
            "physical_gpus": 1,
            "max_cost_micros": 100_000,
            "max_runtime_seconds": 3600,
            "model_options": {"model_name": "fixture/model"},
            "workload": {"kind": "serving"},
            "region": "us-west-2",
            "provider_probe": [launch_probe()],
        },
    }
    path = tmp_path / "profiles.json"
    path.write_text(render_registered_profiles("org-a", "adp-a", {"model": profile}))
    monkeypatch.setenv("SUPERPLANE_CONTROLLER_PROFILES_FILE", str(path))
    run_file, workload_file = tmp_path / "run", tmp_path / "workload"
    run_file.write_text("bound-run-credential")
    workload_file.write_text("bound-pod-token")
    signing = Mock()
    signing.get_credentials.return_value = Credentials("signer-access", "signer-secret")

    role_id = "AROA" + "A" * 17 + ":fixture"
    assumed = f"arn:aws:sts::{ACCOUNT}:assumed-role/fixture-provider/fixture"
    calls = []
    state = {"permission": "DryRunOperation"}
    original_session = boto3.Session

    def aws_session(**kwargs):
        chosen = original_session(**kwargs)
        if "botocore_session" not in kwargs:
            sts = chosen.client("sts", region_name="us-west-2")
            sts.get_caller_identity = lambda: {
                "Account": ACCOUNT,
                "Arn": assumed,
                "UserId": role_id,
            }
            chosen.client = lambda service, **opts: sts if service == "sts" else None
            return chosen
        sts = chosen.client("sts", region_name="us-west-2")
        sts.get_caller_identity = lambda: {
            "Account": ACCOUNT,
            "Arn": assumed,
            "UserId": role_id,
        }

        def selected_client(service, *, region_name):
            assert region_name == "us-west-2" and service in {"sts", "eks", "ec2"}
            calls.append(service)
            if service == "sts":
                return sts
            if service == "ec2":

                def dry_run(**params):
                    assert params["DryRun"] is True
                    assert params["InstanceMarketOptions"]["MarketType"] == "spot"
                    assert params["IamInstanceProfile"] == {
                        "Arn": launch_probe()["instance_profile_arn"]
                    }
                    calls.append("dry-run")
                    raise ClientError(
                        {"Error": {"Code": state["permission"]}}, "RunInstances"
                    )

                return SimpleNamespace(
                    run_instances=dry_run,
                    describe_instance_types=lambda **params: {
                        "InstanceTypes": [
                            {
                                "InstanceType": launch_probe()["instance_type"],
                                "GpuInfo": {"Gpus": [{"Count": 1}]},
                            }
                        ]
                    },
                )
            return SimpleNamespace(describe_cluster=lambda **params: cluster(params))

        chosen.client = selected_client
        return chosen

    monkeypatch.setattr(provider_session.boto3, "Session", aws_session)
    certificate = re.search(
        r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
        Path(certifi.where()).read_text(),
        re.DOTALL,
    ).group()
    ca_data = base64.b64encode(certificate.encode()).decode()

    def cluster(params):
        assert params == {"name": "fixture"}
        return {
            "cluster": {
                "arn": binding["cluster_arn"],
                "endpoint": binding["endpoint"],
                "status": "ACTIVE",
                "createdAt": datetime(2026, 1, 1, tzinfo=UTC),
                "certificateAuthority": {"data": ca_data},
            }
        }

    class NamespaceConnection:
        def __init__(self, host, port, *, context, timeout):
            assert (host, port, timeout) == ("fixture.example.invalid", 443, 15)
            assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname

        def request(self, method, path, *, headers):
            assert (method, path) == ("GET", "/api/v1/namespaces/models")
            token = headers["Authorization"].removeprefix("Bearer k8s-aws-v1.")
            url = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
            assert (
                "x-k8s-aws-id"
                in parse_qs(urlsplit(url).query)["X-Amz-SignedHeaders"][0]
            )
            calls.append("namespace")

        def getresponse(self):
            return SimpleNamespace(
                status=200,
                read=lambda limit: json.dumps(
                    {
                        "metadata": {"name": "models", "uid": binding["namespace_uid"]},
                        "status": {"phase": "Active"},
                    }
                ).encode(),
            )

        def close(self):
            pass

    actual_namespace = namespace_exists
    monkeypatch.setattr(
        registered_readiness,
        "namespace_exists",
        lambda session, target_binding, found_cluster: actual_namespace(
            session,
            target_binding,
            found_cluster,
            connection_factory=NamespaceConnection,
        ),
    )

    def gateway(request):
        assert request.headers["X-Adp-Run-Credential"] == "bound-run-credential"
        assert request.headers["X-Adp-Workload-Token"] == "bound-pod-token"
        assert request.headers["Authorization"].startswith("AWS4-HMAC-SHA256 ")
        body = json.loads(request.content)
        assert body["operation_id"] == "operation-a"
        if request.url.path.endswith("/provider-session"):
            assert body == {
                "operation_id": "operation-a",
                "region": "us-west-2",
                "access_entry_arn": None,
            }
            calls.append("provider-session")
            return httpx.Response(
                200,
                json={
                    "version": 1,
                    "operation_id": "operation-a",
                    "credential_id": "connection-a",
                    "role_arn": ROLE,
                    "account_id": ACCOUNT,
                    "region": "us-west-2",
                    "assumed_role_arn": assumed,
                    "assumed_role_id": role_id,
                    "access_key_id": "ASIA" + "A" * 16,
                    "secret_access_key": "s" * 40,
                    "session_token": "fixture-token",
                    "expiration": (
                        datetime.now(UTC) + timedelta(seconds=840)
                    ).isoformat(),
                    "authority_expires_at": (
                        datetime.now(UTC) + timedelta(minutes=20)
                    ).isoformat(),
                    "access_entry_arn": None,
                },
            )
        assert request.url.path == PREFLIGHT
        preflight = {
            "version": 2,
            "admits_work": False,
            "operation_id": "operation-a",
            "org_id": "org-a",
            "workspace_id": "workspace-a",
            "credential_id": "connection-a",
            "account_id": ACCOUNT,
            "role_arn": ROLE,
            "product_id": "product-a",
            "project_id": "project-a",
            "product_run_id": "run-a",
            "binding_digest": digest(binding),
            "authority_expires_at": (
                datetime.now(UTC) + timedelta(minutes=20)
            ).isoformat(),
            "checks": {"product_worker_delivery": False, "consent": True},
        }
        if "region" not in body:
            preflight.update(
                registered_target={
                    "schema_version": 1,
                    "name": "fixture",
                    "cluster_name": "fixture",
                    **binding,
                },
                adp_org_id="adp-a",
            )
        calls.append("preflight")
        return httpx.Response(200, json=preflight)

    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as client:
        authority = GatewayAuthority(
            endpoint="https://gateway.example.invalid",
            region="us-east-1",
            run_credential_file=run_file,
            workload_token_file=workload_file,
            session=signing,
            client=client,
        )
        result = await registered_probe(
            authority, approved_operation(), adp_org_id="adp-a"
        )
    assert result == {
        "available": True,
        "profiles": ["model"],
        "missing": [],
    }
    assert calls == [
        "preflight",
        "preflight",
        "provider-session",
        "sts",
        "eks",
        "sts",
        "namespace",
        "ec2",
        "dry-run",
        "preflight",
    ]
    state["permission"] = "UnauthorizedOperation"
    calls.clear()
    async with httpx.AsyncClient(transport=httpx.MockTransport(gateway)) as client:
        authority.client = client
        denied = await registered_probe(
            authority, approved_operation(), adp_org_id="adp-a"
        )
    assert denied == {
        "available": False,
        "profiles": ["model"],
        "missing": ["provider_actions"],
    }
