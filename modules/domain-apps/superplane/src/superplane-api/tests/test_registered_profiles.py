"""Offline profile and probe fixtures for registered external EKS targets."""

import copy
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from harness_jobs.identity import OperationRequest, encode_payload, payload_digest

from app.services.controller_deployments import profiles_for
from app.services.registered_profiles import (
    REGISTRATION_FIELDS,
    RUNTIME_CHECKS,
    binding_for_registered_target,
    probe_for_registered_operation,
    probe_installed_adapter,
    probe_registered_profiles,
    render_registered_profiles,
)


def binding():
    return {
        **{key: f"fixture-{key}" for key in REGISTRATION_FIELDS},
        "aws_account_id": "000000000002",
        "region": "us-west-2",
        "cluster_arn": "arn:aws:eks:us-west-2:000000000002:cluster/existing",
        "endpoint": "https://existing.example.invalid",
        "role_arn": "arn:aws:iam::000000000002:role/example",
    }


def plan():
    return {
        "provider": "aws",
        "spot": True,
        "node_count": 1,
        "physical_gpus": 1,
        "max_cost_micros": 100_000,
        "max_runtime_seconds": 900,
        "model_options": {"model_name": "fixture/model"},
        "workload": {"kind": "serving"},
        "region": "us-west-2",
    }


def selector(selected):
    return {
        field: selected[field]
        for field in (
            "aws_account_id",
            "product_id",
            "project_id",
            "credential_reference_id",
            "role_arn",
        )
    }


def test_installed_spot_probe_binds_concrete_regional_launch_resources():
    selected = binding()
    candidate = {
        "region": "us-west-2",
        "image_id": "ami-00000000000000001",
        "instance_type": "g5.xlarge",
        "subnet_id": "subnet-00000000000000001",
        "security_group_ids": ["sg-00000000000000001"],
        "instance_profile_arn": "arn:aws:iam::000000000002:instance-profile/fixture-node",
    }
    profile = {
        "selector": selector(selected),
        "plan": plan() | {"provider_probe": [candidate]},
    }
    assert render_registered_profiles("org-a", "adp-a", {"gpu": profile})
    for changed in (
        {"region": "us-east-1"},
        {"instance_profile_arn": "arn:aws:iam::000000000003:instance-profile/other"},
        {"instance_type": "invalid"},
        {"subnet_id": "subnet-other"},
        {"security_group_ids": []},
        {"security_group_ids": ["sg-00000000000000001", "sg-00000000000000001"]},
    ):
        invalid = copy.deepcopy(profile)
        invalid["plan"]["provider_probe"][0].update(changed)
        with pytest.raises(
            ValueError, match="registered profile configuration invalid"
        ):
            render_registered_profiles("org-a", "adp-a", {"gpu": invalid})
    for invalid_probe in ([], [candidate, candidate], "not-a-list"):
        invalid = copy.deepcopy(profile)
        invalid["plan"]["provider_probe"] = invalid_probe
        with pytest.raises(
            ValueError, match="registered profile configuration invalid"
        ):
            render_registered_profiles("org-a", "adp-a", {"gpu": invalid})


def test_registered_only_image_validation_executes_pinned_program(monkeypatch):
    module_root = Path(__file__).resolve().parents[3]
    monkeypatch.syspath_prepend(str(module_root))
    from installation.controller_profiles import (
        VERIFY_PROGRAM,
        projection,
        verify_result,
    )

    selected = binding()
    profile = {"selector": selector(selected), "plan": plan()}
    policy = {
        "version": 1,
        "tenants": {
            "org-a": {
                "adp_org_id": "adp-a",
                "workspaces": {},
                "registered_profiles": {"spot-model": profile},
            }
        },
    }
    environment = {
        "org_id": "org-a",
        "adp_org_id": "adp-a",
        "controller_profiles": policy,
    }

    def image_check(*, bypass_installer=False):
        content = (
            json.dumps(policy, sort_keys=True, separators=(",", ":"))
            if bypass_installer
            else projection(environment)["content"]
        )
        child_env = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                (
                    str(module_root),
                    str(module_root / "src/superplane-api"),
                    os.environ.get("PYTHONPATH", ""),
                )
            ),
            "SUPERPLANE_INSTALLATION_PROFILES": content,
        }
        child_env.pop("SUPERPLANE_CONTROLLER_PROFILES_FILE", None)
        result = subprocess.run(
            [sys.executable, "-c", VERIFY_PROGRAM],
            env=child_env,
            capture_output=True,
            text=True,
            check=False,
        )
        return result

    checked = image_check()
    assert checked.returncode == 0, checked.stderr
    assert verify_result(json.loads(checked.stdout), environment)["profiles"] == 1
    profile["plan"]["spot"] = False
    assert image_check(bypass_installer=True).returncode != 0


def registration_fixture():
    selected = {
        **binding(),
        "schema_version": 1,
        "project_id": "project-a",
        "name": "existing-workspace",
        "cluster_name": "existing",
    }
    receipt = json.dumps(selected, sort_keys=True)
    digest = hashlib.sha256(
        json.dumps(selected, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    org_id = UUID("11111111-1111-4111-8111-111111111111")
    workspace_id = UUID("22222222-2222-4222-8222-222222222222")
    cluster_id = UUID("33333333-3333-4333-8333-333333333333")
    account_id = UUID("44444444-4444-4444-8444-444444444444")
    workspace = SimpleNamespace(
        id=workspace_id,
        name=selected["name"],
        org_id=org_id,
        cluster_id=cluster_id,
        aws_account_id=account_id,
        status="registered",
        namespace_name=selected["namespace"],
        operation_request_json=receipt,
    )
    cluster = SimpleNamespace(
        id=cluster_id,
        name=selected["cluster_name"],
        org_id=org_id,
        workspace_id=workspace_id,
        status="registered",
        cloud_provider="aws",
        eks_cluster_arn=selected["cluster_arn"],
        endpoint=selected["endpoint"],
        actual_state_json={
            "external_registration": {
                "binding_digest": digest,
                "namespace_uid": selected["namespace_uid"],
                "cluster_created_at": selected["cluster_created_at"],
            }
        },
    )
    account = SimpleNamespace(
        id=account_id,
        org_id=org_id,
        status="registered",
        provider="aws",
        account_identifier="000000000002",
        adp_credential_ids_json=json.dumps([selected["credential_reference_id"]]),
        cross_account_role_arn=None,
    )
    organization = SimpleNamespace(id=org_id, adp_org_id="adp-a")
    return selected, workspace, cluster, account, organization


def test_canonical_registration_binding_and_incarnation():
    selected, workspace, cluster, account, organization = registration_fixture()
    assert (
        binding_for_registered_target(workspace, cluster, account, organization)
        == selected
    )
    cluster.actual_state_json["external_registration"]["namespace_uid"] = "recreated"
    with pytest.raises(ValueError, match="binding unavailable"):
        binding_for_registered_target(workspace, cluster, account, organization)
    selected, workspace, cluster, account, organization = registration_fixture()
    account.account_identifier = "000000000003"
    with pytest.raises(ValueError, match="binding unavailable"):
        binding_for_registered_target(workspace, cluster, account, organization)


@pytest.mark.parametrize(
    "field,value",
    [
        ("adp_credential_ids_json", "[]"),
        ("adp_credential_ids_json", "not-json"),
        ("cross_account_role_arn", "arn:aws:iam::000000000002:role/other"),
    ],
)
def test_registered_connection_revocation_and_role_change_refuse(field, value):
    _, workspace, cluster, account, organization = registration_fixture()
    setattr(account, field, value)
    with pytest.raises(ValueError, match="binding unavailable"):
        binding_for_registered_target(workspace, cluster, account, organization)


@pytest.mark.parametrize("name", ["workspace", "cluster"])
def test_registration_receipt_is_still_bound_to_target_names(name):
    _, workspace, cluster, account, organization = registration_fixture()
    setattr(workspace if name == "workspace" else cluster, "name", "renamed")
    with pytest.raises(ValueError, match="binding unavailable"):
        binding_for_registered_target(workspace, cluster, account, organization)


@pytest.mark.asyncio
async def test_operation_probe_reads_registered_target_before_worker_inspection(
    tmp_path,
):
    selected, workspace, cluster, account, organization = registration_fixture()
    policy_path = tmp_path / "profiles.json"
    policy_path.write_text(
        render_registered_profiles(
            organization.id,
            organization.adp_org_id,
            {
                "spot-model": {
                    "selector": selector(selected),
                    "plan": plan(),
                }
            },
        )
    )

    class Result:
        def one_or_none(self):
            return workspace, cluster, account, organization

    class Database:
        async def execute(self, query):
            assert {
                UUID(operation.grant.lease.org_id),
                UUID(operation.grant.lease.workspace_id),
            } <= set(query.compile().params.values())
            return Result()

    def admitted(
        *,
        credential=None,
        account_id=None,
        provider="aws",
        service="aws",
        profile_id=None,
    ):
        request = OperationRequest(
            action="provision",
            idempotency_key="registered-probe",
            parameters={
                "credential_id": credential or selected["credential_reference_id"],
                "credential_service": service,
                "credential_label": "product",
                "provider": provider,
                "provider_account_id": account_id or selected["aws_account_id"],
                **({"registered_profile_id": profile_id} if profile_id else {}),
            },
        )
        return encode_payload(request), payload_digest(request)

    payload, digest = admitted()
    operation = SimpleNamespace(
        request_payload=payload,
        plan_digest=digest,
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                org_id=str(organization.id),
                workspace_id=str(workspace.id),
                operation_id="operation-a",
            )
        ),
    )
    observed = []

    async def inspect(binding, profile_id, profile):
        observed.append((binding, profile_id))
        return {
            "version": 1,
            "operation_id": operation.grant.lease.operation_id,
            "profile_id": profile_id,
            "binding_digest": hashlib.sha256(
                json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
            "profile_digest": hashlib.sha256(
                json.dumps(profile, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
            "checked_at": datetime.now(UTC).isoformat(),
            "checks": dict.fromkeys(RUNTIME_CHECKS, True),
        }

    result = await probe_for_registered_operation(
        Database(), policy_path, operation, inspect
    )
    assert result == {"available": True, "profiles": ["spot-model"], "missing": []}
    assert observed == [(selected, "spot-model")]

    async def revoke_during_inspection(binding, profile_id, profile):
        proof = await inspect(binding, profile_id, profile)
        account.adp_credential_ids_json = "[]"
        return proof

    assert await probe_for_registered_operation(
        Database(), policy_path, operation, revoke_during_inspection
    ) == {"available": False, "profiles": [], "missing": ["registered_target"]}
    account.adp_credential_ids_json = json.dumps([selected["credential_reference_id"]])

    async def replace_namespace_during_inspection(binding, profile_id, profile):
        proof = await inspect(binding, profile_id, profile)
        cluster.actual_state_json["external_registration"]["namespace_uid"] = "replaced"
        return proof

    assert await probe_for_registered_operation(
        Database(), policy_path, operation, replace_namespace_during_inspection
    ) == {"available": False, "profiles": [], "missing": ["registered_target"]}
    cluster.actual_state_json["external_registration"]["namespace_uid"] = selected[
        "namespace_uid"
    ]
    assert observed == [(selected, "spot-model")] * 3
    observed[:] = [(selected, "spot-model")]

    for payload, digest in (
        admitted(account_id="000000000003"),
        admitted(credential="another-connection"),
        admitted(service="gcp"),
        admitted(provider="gcp"),
        admitted(profile_id="uninstalled-region-profile"),
        (operation.request_payload, "0" * 64),
    ):
        operation.request_payload, operation.plan_digest = payload, digest
        assert not (
            await probe_for_registered_operation(
                Database(), policy_path, operation, inspect
            )
        )["available"]
    assert observed == [(selected, "spot-model")]
    operation.request_payload, operation.plan_digest = admitted()
    operation.grant.lease.operation_id = "operation-b"

    async def replay(binding, profile_id, profile):
        return {
            **(await inspect(binding, profile_id, profile)),
            "operation_id": "operation-a",
        }

    assert not (
        await probe_for_registered_operation(Database(), policy_path, operation, replay)
    )["available"]
    operation.grant.lease.operation_id = "operation-a"

    operation.grant.lease.org_id = "55555555-5555-4555-8555-555555555555"
    assert not (
        await probe_for_registered_operation(
            Database(), policy_path, operation, inspect
        )
    )["available"]
    assert observed == [(selected, "spot-model")] * 2
    operation.grant.lease.org_id = str(organization.id)

    operation.grant.lease.workspace_id = "another-workspace"
    assert await probe_for_registered_operation(
        Database(), policy_path, operation, inspect
    ) == {"available": False, "profiles": [], "missing": ["registered_target"]}
    assert observed == [(selected, "spot-model")] * 2
    operation.grant.lease.workspace_id = str(workspace.id)

    account.adp_credential_ids_json = "[]"
    assert await probe_for_registered_operation(
        Database(), policy_path, operation, inspect
    ) == {"available": False, "profiles": [], "missing": ["registered_target"]}
    assert observed == [(selected, "spot-model")] * 2
    account.adp_credential_ids_json = json.dumps([selected["credential_reference_id"]])

    assert not (
        await probe_for_registered_operation(Database(), policy_path, operation, None)
    )["available"]
    assert observed == [(selected, "spot-model")] * 2

    cluster.actual_state_json["external_registration"]["namespace_uid"] = "recreated"
    assert await probe_for_registered_operation(
        Database(), policy_path, operation, inspect
    ) == {
        "available": False,
        "profiles": [],
        "missing": ["registered_target"],
    }
    assert observed == [(selected, "spot-model")] * 2


def test_repeat_render_and_exact_registered_binding(tmp_path):
    selected = binding()
    profiles = {"spot-model": {"binding": selected, "plan": plan()}}
    legacy = {"workspace-a": {"legacy-model": {"model_options": {}}}}
    rendered = render_registered_profiles("org-a", "adp-a", profiles, workspaces=legacy)
    assert rendered == render_registered_profiles(
        "org-a", "adp-a", profiles, workspaces=legacy
    )
    path = tmp_path / "profiles.json"
    path.write_text(rendered)
    assert json.loads(rendered)["tenants"]["org-a"]["workspaces"] == legacy
    assert profiles_for(path, "org-a", "workspace-a") == (
        "adp-a",
        legacy["workspace-a"],
    )
    assert profiles_for(path, "org-a", "workspace-b") == ("adp-a", {})
    checks = dict.fromkeys(RUNTIME_CHECKS, True)
    assert probe_registered_profiles(path, "org-a", "adp-a", selected, checks) == {
        "available": True,
        "profiles": ["spot-model"],
        "missing": [],
    }
    for field in REGISTRATION_FIELDS:
        changed = {**selected, field: "other"}
        assert not probe_registered_profiles(path, "org-a", "adp-a", changed, checks)[
            "available"
        ]
    assert not probe_registered_profiles(path, "org-b", "adp-a", selected, checks)[
        "available"
    ]
    assert not probe_registered_profiles(path, "org-a", "adp-b", selected, checks)[
        "available"
    ]


def test_reusable_selector_resolves_only_the_bound_product_and_connection(tmp_path):
    selected = binding()
    profiles = {"spot-model": {"selector": selector(selected), "plan": plan()}}
    path = tmp_path / "profiles.json"
    path.write_text(render_registered_profiles("org-a", "adp-a", profiles))
    checks = dict.fromkeys(RUNTIME_CHECKS, True)
    assert probe_registered_profiles(path, "org-a", "adp-a", selected, checks)[
        "available"
    ]
    recreated = {**selected, "namespace_uid": "new-incarnation"}
    assert probe_registered_profiles(path, "org-a", "adp-a", recreated, checks)[
        "available"
    ]
    for field in selector(selected):
        changed = {**selected, field: "different"}
        assert not probe_registered_profiles(path, "org-a", "adp-a", changed, checks)[
            "available"
        ]
    profiles["second-model"] = profiles["spot-model"]
    path.write_text(render_registered_profiles("org-a", "adp-a", profiles))
    assert probe_registered_profiles(path, "org-a", "adp-a", selected, checks)[
        "profiles"
    ] == ["second-model", "spot-model"]


def test_missing_runtime_or_consent_never_reports_provisioning(tmp_path):
    selected = binding()
    path = tmp_path / "profiles.json"
    path.write_text(
        render_registered_profiles(
            "org-a", "adp-a", {"spot-model": {"binding": selected, "plan": plan()}}
        )
    )
    for check in RUNTIME_CHECKS:
        checks = dict.fromkeys(RUNTIME_CHECKS, True)
        checks[check] = False
        assert probe_registered_profiles(path, "org-a", "adp-a", selected, checks) == {
            "available": False,
            "profiles": ["spot-model"],
            "missing": [check],
        }
    assert not probe_registered_profiles(None, "org-a", "adp-a", selected, {})[
        "available"
    ]


@pytest.mark.asyncio
async def test_execution_probe_requires_fresh_trusted_checks(tmp_path):
    selected = binding()
    path = tmp_path / "profiles.json"
    path.write_text(
        render_registered_profiles(
            "org-a", "adp-a", {"spot-model": {"binding": selected, "plan": plan()}}
        )
    )

    async def probe(observer, actual=selected, *, operation_id="operation-a"):
        return await probe_installed_adapter(
            path, "org-a", "adp-a", actual, observer, operation_id=operation_id
        )

    assert not (await probe(None))["available"]
    calls = []

    async def inspect(actual, profile_id, profile):
        calls.append((actual, profile_id))
        return {
            "version": 1,
            "operation_id": "operation-a",
            "profile_id": profile_id,
            "binding_digest": hashlib.sha256(
                json.dumps(actual, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
            "profile_digest": hashlib.sha256(
                json.dumps(profile, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
            "checked_at": datetime.now(UTC).isoformat(),
            "checks": dict.fromkeys(RUNTIME_CHECKS, True),
        }

    assert (await probe(inspect))["available"]
    assert calls == [(selected, "spot-model")]
    assert not (await probe(inspect, operation_id="operation-b"))["available"]
    assert not (await probe(inspect, operation_id=""))["available"]

    async def wrong_profile(actual, profile_id, profile):
        return {
            **(await inspect(actual, profile_id, profile)),
            "profile_id": "old-profile",
        }

    assert not (await probe(wrong_profile))["available"]

    async def stale(actual, profile_id, profile):
        return {
            **(await inspect(actual, profile_id, profile)),
            "checked_at": (datetime.now(UTC) - timedelta(seconds=61)).isoformat(),
        }

    assert not (await probe(stale))["available"]

    async def wrong_target(actual, profile_id, profile):
        return {
            **(await inspect(actual, profile_id, profile)),
            "binding_digest": "0" * 64,
        }

    assert not (await probe(wrong_target))["available"]
    assert not (await probe(inspect, {**selected, "namespace_uid": "recreated"}))[
        "available"
    ]
    assert calls == [(selected, "spot-model")] * 5

    async def changed_plan(actual, profile_id, profile):
        proof = await inspect(actual, profile_id, profile)
        altered = {**profile, "plan": {**profile["plan"], "max_cost_micros": 1}}
        path.write_text(
            render_registered_profiles("org-a", "adp-a", {"spot-model": altered})
        )
        return proof

    assert not (await probe(changed_plan))["available"]
    assert calls == [(selected, "spot-model")] * 6

    async def wrong_plan(actual, profile_id, profile):
        return {
            **(await inspect(actual, profile_id, profile)),
            "profile_digest": "0" * 64,
        }

    assert not (await probe(wrong_plan))["available"]

    async def unavailable(actual, profile_id, profile):
        raise TimeoutError("protected worker unavailable")

    assert not (await probe(unavailable))["available"]


def test_disabled_profiles_refuse_and_candidates_require_explicit_selection(tmp_path):
    selected = binding()
    path = tmp_path / "profiles.json"
    checks = dict.fromkeys(RUNTIME_CHECKS, True)
    path.write_text(render_registered_profiles("org-a", "adp-a", {}))
    assert (
        "registered_profile"
        in probe_registered_profiles(path, "org-a", "adp-a", selected, checks)[
            "missing"
        ]
    )
    profile = {"binding": selected, "plan": plan()}
    path.write_text(
        render_registered_profiles(
            "org-a", "adp-a", {"first": profile, "second": profile}
        )
    )
    result = probe_registered_profiles(path, "org-a", "adp-a", selected, checks)
    assert result["available"]
    assert result["profiles"] == ["first", "second"]
    assert probe_registered_profiles(
        path, "org-a", "adp-a", selected, checks, profile_id="second"
    )["profiles"] == ["second"]
    assert not probe_registered_profiles(
        path, "org-a", "adp-a", selected, checks, profile_id="uninstalled"
    )["available"]


@pytest.mark.parametrize("change", [{"spot": False}, {"max_cost_micros": 0}, {}])
def test_incomplete_profile_cannot_be_rendered(tmp_path, change):
    incomplete = {**plan(), **change}
    if not change:
        incomplete = {}
    with pytest.raises(ValueError, match="configuration invalid"):
        render_registered_profiles(
            "org-a", "adp-a", {"invalid": {"binding": binding(), "plan": incomplete}}
        )
    assert not (tmp_path / "profiles.json").exists()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("aws_account_id", "000000000003"),
        ("region", "us-east-1"),
        ("role_arn", "arn:aws:iam::000000000003:role/example"),
        ("cluster_arn", "arn:aws:eks:us-west-2:000000000003:cluster/existing"),
        ("endpoint", "http://existing.example.invalid"),
        ("endpoint", "https://existing.example.invalid:bad"),
        ("endpoint", "https://user@existing.example.invalid"),
        ("endpoint", "https://existing.example.invalid/other"),
    ],
)
def test_inconsistent_registration_identity_cannot_be_rendered(field, value):
    with pytest.raises(ValueError, match="configuration invalid"):
        render_registered_profiles(
            "org-a",
            "adp-a",
            {"invalid": {"binding": {**binding(), field: value}, "plan": plan()}},
        )
