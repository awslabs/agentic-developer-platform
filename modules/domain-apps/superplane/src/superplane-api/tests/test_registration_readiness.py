"""Pre-write registration observations use Product sessions, not paid operations."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError
from superplane_executor import registered_readiness

from app.services.registered_profiles import render_registered_profiles
from app.services.registration_readiness import probe_registration_readiness

ACCOUNT = "000000000002"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/example"
ORG = "00000000-0000-0000-0000-000000000001"
OPERATION = "00000000-0000-0000-0000-000000000002"


@pytest.fixture(autouse=True)
def installed_runtime(monkeypatch):
    async def check(_composition, _org_id):
        return dict.fromkeys(
            ("operation_runtime", "producer", "installed_worker"), True
        )

    monkeypatch.setattr(
        "app.services.registration_readiness.registration_runtime_checks", check
    )


def target():
    return {
        "schema_version": 1,
        "name": "existing",
        "cluster_name": "existing",
        "aws_account_id": ACCOUNT,
        "region": "us-west-2",
        "cluster_arn": f"arn:aws:eks:us-west-2:{ACCOUNT}:cluster/existing",
        "endpoint": "https://existing.example.invalid",
        "namespace": "models",
        "namespace_uid": "namespace-uid",
        "cluster_created_at": datetime.now(UTC).isoformat(),
        "product_id": "product-a",
        "project_id": "project-a",
        "credential_reference_id": "connection-a",
        "role_arn": ROLE,
    }


def connection():
    return {
        "id": "connection-a",
        "product_id": "product-a",
        "agent_consent": True,
        "scopes": {"account_id": ACCOUNT, "role_arn": ROLE},
    }


def incomplete_profile():
    return {
        "selector": {
            key: target()[key]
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
            "regions": ["us-west-2"],
            "provider_probe": [
                {
                    "region": "us-west-2",
                    "image_id": "ami-00000000000000001",
                    "instance_type": "g5.xlarge",
                    "subnet_id": "subnet-00000000000000001",
                    "security_group_ids": ["sg-00000000000000001"],
                    "instance_profile_arn": f"arn:aws:iam::{ACCOUNT}:instance-profile/node",
                }
            ],
        },
    }


def profile():
    from tests.test_controller_deployment_plan import native_profile_fixture

    selected = incomplete_profile()
    plan = native_profile_fixture()
    binding = target()
    plan.update(
        cluster_arn=binding["cluster_arn"],
        endpoint=binding["endpoint"],
        namespace=binding["namespace"],
        physical_gpus=1,
        max_gpus_per_node=1,
        accelerators=["A10G:1"],
        credential_reference={
            "credential_id": binding["credential_reference_id"],
            "credential_service": "aws",
            "credential_label": "fixture",
        },
    )
    probes = [
        {**selected["plan"]["provider_probe"][0], "region": region["region"]}
        for region in plan["regions"]
    ]
    selected["plan"] = {
        **plan,
        "provider": "aws",
        "spot": True,
        "provider_probe": probes,
    }
    return selected


@pytest.mark.asyncio
async def test_registration_prewrite_observation_and_refusals(tmp_path, monkeypatch):
    binding = target()
    selected_connection = connection()
    caller = SimpleNamespace(
        source_org_id="adp-a",
        principal=SimpleNamespace(org_id=ORG, subject="human-a", account_type="human"),
    )
    path = tmp_path / "profiles.json"
    path.write_text(render_registered_profiles(ORG, "adp-a", {"gpu": profile()}))
    session = {
        "access_key_id": "fixture-access",
        "secret_access_key": "fixture-secret",
        "session_token": "fixture-token",
        "expiration": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    }
    identity = {
        "Account": ACCOUNT,
        "Arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/example/session-a",
        "UserId": "AROA12345678901234567:session-a",
    }
    events = []
    rotate_role = False
    failure = None

    class Session:
        _session = SimpleNamespace(set_default_client_config=lambda _config: None)

        def client(self, service, *, region_name):
            events.append((service, region_name))
            if service == "sts":

                def read_identity():
                    if failure is not None:
                        raise failure
                    if rotate_role and events.count(("sts", region_name)) > 1:
                        return {**identity, "UserId": "AROA12345678901234568:session-a"}
                    return identity

                return SimpleNamespace(get_caller_identity=read_identity)
            if service == "eks":
                return SimpleNamespace(
                    describe_cluster=lambda **_kwargs: {
                        "cluster": {
                            "arn": binding["cluster_arn"],
                            "endpoint": binding["endpoint"],
                            "status": "ACTIVE",
                            "createdAt": datetime.fromisoformat(
                                binding["cluster_created_at"]
                            ),
                        }
                    }
                )
            raise AssertionError("only STS and EKS clients are expected")

    def issued_session(**credentials):
        assert credentials == {
            "aws_access_key_id": "fixture-access",
            "aws_secret_access_key": "fixture-secret",
            "aws_session_token": "fixture-token",
            "region_name": binding["region"],
        }
        return Session()

    monkeypatch.setattr(
        "app.services.registration_readiness.boto3.Session", issued_session
    )
    monkeypatch.setattr(registered_readiness, "namespace_exists", lambda *_: True)
    monkeypatch.setattr(registered_readiness, "spot_launch_permission", lambda *_: True)
    calls = []

    async def revalidate():
        calls.append("current")
        return caller, binding.copy(), selected_connection.copy()

    async def probe(**changes):
        params = {
            "org_id": ORG,
            "caller": caller,
            "operation_id": OPERATION,
            "binding": binding,
            "deadline": datetime.now(UTC) + timedelta(seconds=90),
            "connection": selected_connection,
            "session": session,
            "revalidate": revalidate,
            "path": path,
        }
        params.update(changes)
        return await probe_registration_readiness(**params)

    answer = await probe()
    assert answer["available"] is True, (answer, events, calls)
    assert answer["profiles"] == ["gpu"]
    assert answer["checks"]["provider_actions"] is True
    assert answer["checks"]["installed_worker"] is True
    assert answer["checks"]["credential_route"] is True
    assert "product_worker_delivery" not in answer["checks"]
    assert "executor" not in answer["checks"]
    assert answer["operation_id"] == OPERATION
    assert len(answer["binding_digest"]) == len(answer["profile_digest"]) == 64
    assert calls == ["current", "current"]
    assert events == [
        ("sts", "us-west-2"),
        ("sts", "us-west-2"),
        ("eks", "us-west-2"),
        ("sts", "us-east-1"),
    ]
    assert "fixture-secret" not in json.dumps(answer)

    async def used_connection():
        return (
            caller,
            binding.copy(),
            {**selected_connection, "last_used_at": datetime.now(UTC).isoformat()},
        )

    assert (await probe(revalidate=used_connection))["available"] is True
    events.clear()
    rotate_role = True
    assert not (await probe())["available"]
    rotate_role = False
    failure = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "private-provider-detail"}},
        "GetCallerIdentity",
    )
    refused = await probe()
    assert refused["available"] is False
    assert "private-provider-detail" not in json.dumps(refused)
    failure = None
    monkeypatch.setattr(
        registered_readiness, "spot_launch_permission", lambda *_: False
    )
    unsupported = await probe()
    assert unsupported["available"] is False
    assert "provider_actions" in unsupported["missing"]
    monkeypatch.setattr(registered_readiness, "spot_launch_permission", lambda *_: True)

    for changes in (
        {
            "caller": SimpleNamespace(
                source_org_id="adp-a",
                principal=SimpleNamespace(
                    org_id=ORG, subject="agent-a", account_type="machine"
                ),
            )
        },
        {"connection": {**selected_connection, "agent_consent": False}},
        {
            "session": {
                **session,
                "expiration": (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
            }
        },
        {"revalidate": None},
    ):
        events.clear()
        assert not (await probe(**changes))["available"]
        assert events == []

    async def revoked():
        return caller, {**binding, "namespace_uid": "replaced"}, selected_connection

    events.clear()
    assert not (await probe(revalidate=revoked))["available"]
    assert events == []
    path.write_text(render_registered_profiles(ORG, "adp-a", {}))
    events.clear()
    assert not (await probe())["available"]
    assert events == []
    path.write_text(render_registered_profiles(ORG, "adp-a", {"gpu": profile()}))

    def expired_client(*_args, **_kwargs):
        raise ClientError(
            {"Error": {"Code": "ExpiredToken", "Message": "fixture-secret"}},
            "GetCallerIdentity",
        )

    monkeypatch.setattr(Session, "client", expired_client)
    expired = await probe()
    assert expired["available"] is False
    assert "fixture-secret" not in json.dumps(expired)


@pytest.mark.asyncio
async def test_registration_refuses_changed_authority_after_observation(
    tmp_path, monkeypatch
):
    binding = target()
    path = tmp_path / "profiles.json"
    path.write_text(render_registered_profiles(ORG, "adp-a", {"gpu": profile()}))
    caller = SimpleNamespace(
        source_org_id="adp-a",
        principal=SimpleNamespace(org_id=ORG, subject="human-a", account_type="human"),
    )
    selected_connection = connection()
    calls = []

    async def revalidate():
        calls.append("read")
        return (
            caller,
            binding if len(calls) == 1 else {**binding, "namespace_uid": "new"},
            selected_connection,
        )

    async def observed(*_args):
        return dict.fromkeys(registered_readiness.CHECKS, True)

    monkeypatch.setattr(
        "app.services.registration_readiness.observe_bound_target", observed
    )
    monkeypatch.setattr(
        "app.services.registration_readiness.boto3.Session",
        lambda **_kwargs: SimpleNamespace(
            _session=SimpleNamespace(set_default_client_config=lambda _config: None)
        ),
    )
    result = await probe_registration_readiness(
        ORG,
        caller,
        OPERATION,
        binding,
        datetime.now(UTC) + timedelta(seconds=90),
        connection=selected_connection,
        session={
            "access_key_id": "fixture-access",
            "secret_access_key": "fixture-secret",
            "session_token": "fixture-token",
            "expiration": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        },
        revalidate=revalidate,
        path=path,
    )
    assert result["available"] is False
    assert calls == ["read", "read"]


@pytest.mark.asyncio
async def test_registration_keeps_distinct_concurrent_candidate_proofs(
    tmp_path, monkeypatch
):
    import asyncio
    from copy import deepcopy
    from app.services.registration_readiness import _digest

    binding = target()
    first, second = profile(), profile()
    second["plan"]["max_cost_micros"] += 1
    path = tmp_path / "profiles.json"
    path.write_text(
        render_registered_profiles(ORG, "adp-a", {"first": first, "second": second})
    )
    caller = SimpleNamespace(
        source_org_id="adp-a",
        principal=SimpleNamespace(org_id=ORG, subject="human-a", account_type="human"),
    )

    async def current():
        return caller, deepcopy(binding), connection()

    async def observed(actual, profile, select):
        # Complete the second profile before the first to detect shared proof mutation.
        await asyncio.sleep(0.01 if profile == first else 0)
        return dict.fromkeys(registered_readiness.CHECKS, True)

    monkeypatch.setattr(
        "app.services.registration_readiness.observe_bound_target", observed
    )
    monkeypatch.setattr(
        "app.services.registration_readiness.boto3.Session",
        lambda **kw: SimpleNamespace(
            _session=SimpleNamespace(set_default_client_config=lambda config: None)
        ),
    )
    result = await probe_registration_readiness(
        ORG,
        caller,
        OPERATION,
        binding,
        datetime.now(UTC) + timedelta(seconds=90),
        connection=connection(),
        revalidate=current,
        path=path,
        session={
            "access_key_id": "test",
            "secret_access_key": "test",
            "session_token": "test",
            "expiration": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        },
    )
    assert result["available"]
    assert result["profiles"] == ["first", "second"]
    assert result["profile_digest"] == _digest(first)
