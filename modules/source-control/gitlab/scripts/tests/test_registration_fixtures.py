import asyncio
from copy import deepcopy
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
import registration_fixtures as workflow


def sample():
    account, region = "123456789012", "us-west-2"
    run = "00000000-0000-4000-8000-000000000001"
    prefix = f"arn:aws:secretsmanager:{region}:{account}:secret:adp/dev"
    config = {
        "schema_version": 1, "account_id": account, "region": region, "environment": "dev",
        "role_arn": f"arn:aws:iam::{account}:role/adp-dev-gitlab-trusted-deployment",
        "exporter_role_arn": f"arn:aws:iam::{account}:role/adp-dev-gitlab-runner-ca-exporter",
        "run_id": run, "cluster": "adp-dev-eks-cluster", "product_group_ids": [12],
        "parent": {"group_id": 60, "tenant_id": "gitlab-runner-qualification/00000000-0000-4000-8000-000000000002/a", "run_id": run},
        "groups": {label: {"tenant_id": f"gitlab-runner-qualification/{run}/{label}", "group_id": group,
            "operation_id": f"00000000-0000-4000-8000-{group:012}", "token_secret_arn": f"{prefix}/gitlab-runner/{group}-abcdef"}
            for label, group in (("a", 61), ("b", 62))},
        "instance_url": "https://portal.example.invalid/gitlab", "runner_url": "https://gitlab.internal.example.invalid/gitlab",
        "admin_secret_arn": f"{prefix}/gitlab-admin-token-abcdef", "admin_user_id": 4,
        "ca_secret_arn": f"{prefix}/gitlab/ca-chain-abcdef", "ca_version": "00000000-0000-4000-8000-000000000099",
        "ca_sha256": "a" * 64,
    }
    config["secret_policy_sha256"] = {arn: "b" * 64 for arn in [config["admin_secret_arn"], *(g["token_secret_arn"] for g in config["groups"].values())]}
    env = {"ACCOUNT_ID": account, "AWS_REGION": region, "EXPECTED_ROLE": config["role_arn"], "QUALIFICATION_RUN_ID": run,
           "SOURCE_REVISION": "c" * 40, "FIXTURE_CONFIG_SHA256": workflow.digest(config)}
    return config, env


def test_valid_configuration_binds_two_new_children():
    config, env = sample()
    assert workflow.validate(config, env) == config


@pytest.mark.parametrize("change", [
    lambda c: c["groups"]["a"].update(group_id=12),
    lambda c: c["groups"]["a"].update(group_id=60),
    lambda c: c["groups"]["b"].update(group_id=61),
    lambda c: c["groups"]["b"].update(operation_id=c["groups"]["a"]["operation_id"]),
    lambda c: c["groups"]["b"].update(tenant_id=c["groups"]["a"]["tenant_id"]),
    lambda c: c["groups"]["b"].update(token_secret_arn=c["groups"]["a"]["token_secret_arn"]),
    lambda c: c["parent"].update(group_id=12),
    lambda c: c.update(role_arn=c["exporter_role_arn"]),
    lambda c: c.update(runner_url="http://untrusted.example.invalid"),
    lambda c: c.update(ca_version="AWSCURRENT"),
    lambda c: c["secret_policy_sha256"].clear(),
])
def test_changed_scope_is_rejected_even_with_matching_config_digest(change):
    config, env = sample()
    change(config)
    env["FIXTURE_CONFIG_SHA256"] = workflow.digest(config)
    with pytest.raises(Exception):
        workflow.validate(config, env)


def pair():
    config, _ = sample()
    admin = SimpleNamespace(owner_id=4, pages=AsyncMock(return_value=[]))
    stores, lifecycles = {}, {}
    for label, item in config["groups"].items():
        runner = item["group_id"] + 100
        stores[label] = SimpleNamespace(read_record=Mock(return_value=None), current=Mock(return_value=None),
            pending=Mock(return_value={"runner_id": runner, "group_id": item["group_id"], "tenant_id": item["tenant_id"],
                                       "version_id": item["operation_id"]}))
        lifecycles[item["group_id"]] = SimpleNamespace(begin=AsyncMock(return_value={"phase": "staged", "runner_id": runner}),
            reconcile=AsyncMock(return_value={"phase": "staged", "runner_id": runner}), _candidates=AsyncMock(return_value=[runner]))
    registrar = SimpleNamespace(verify_tenant_group=AsyncMock(),
        RunnerLifecycle=Mock(side_effect=lambda admin, store, tenant, group, *args, **kwargs: lifecycles[group]))
    return config, admin, stores, lifecycles, registrar


def test_second_group_failure_prevents_first_registration():
    config, admin, stores, lifecycles, registrar = pair()
    registrar.verify_tenant_group.side_effect = [None, None, ValueError("synthetic invalid group")]
    with pytest.raises(ValueError):
        asyncio.run(workflow.stage_pair(config, admin, stores, registrar=registrar))
    registrar.RunnerLifecycle.assert_not_called()


@pytest.mark.parametrize("conflict", ["operation", "current", "unowned"])
def test_existing_runtime_is_rejected_before_any_write(conflict):
    config, admin, stores, lifecycles, registrar = pair()
    if conflict == "operation":
        stores["b"].read_record.return_value = {"operation_id": "other"}
    if conflict == "current":
        stores["b"].current.return_value = {"runner_id": 50}
    if conflict == "unowned":
        admin.pages.side_effect = [[], [{"description": "unowned runner"}]]
    with pytest.raises(ValueError):
        asyncio.run(workflow.stage_pair(config, admin, stores, registrar=registrar))
    registrar.RunnerLifecycle.assert_not_called()


def test_partial_registration_resumes_only_retained_operation_and_never_activates():
    config, admin, stores, lifecycles, registrar = pair()
    item = config["groups"]["a"]
    stores["a"].read_record.return_value = {"operation_id": item["operation_id"], "group_id": item["group_id"],
        "qualification_parent": deepcopy(config["parent"]), "phase": "staged", "old_runner_id": None}
    result = asyncio.run(workflow.stage_pair(config, admin, stores, registrar=registrar))
    lifecycles[61].begin.assert_not_called()
    lifecycles[61].reconcile.assert_awaited_once_with(item["operation_id"])
    lifecycles[62].begin.assert_awaited_once()
    assert all(row["phase"] == "staged" and row["paused"] for row in result.values())
    for call in registrar.RunnerLifecycle.call_args_list:
        assert call.kwargs == {"qualification_parent": config["parent"]}
    assert "token" not in json.dumps(result)


def test_first_pending_version_can_also_be_current_and_resume_without_duplicate_create():
    config, admin, stores, lifecycles, registrar = pair()
    for label, item in config["groups"].items():
        store = stores[label]
        record = {"operation_id": item["operation_id"], "group_id": item["group_id"], "generation": 1,
            "qualification_parent": deepcopy(config["parent"]), "phase": "staged", "old_runner_id": None,
            "new_runner_id": item["group_id"] + 100}
        current = {**store.pending.return_value, "operation_id": item["operation_id"], "generation": 1}
        def write_first_version(operation, *, store=store, record=record, current=current):
            # Model AWS's actual first-version labels, including after a lost
            # client response. No UpdateSecretVersionStage call is required.
            store.read_record.return_value = record
            store.current.return_value = current
            return {"phase": "staged", "runner_id": record["new_runner_id"]}
        lifecycles[item["group_id"]].begin.side_effect = write_first_version
    result = asyncio.run(workflow.stage_pair(config, admin, stores, registrar=registrar))
    assert all(row["paused"] and row["phase"] == "staged" for row in result.values())
    assert asyncio.run(workflow.stage_pair(config, admin, stores, registrar=registrar)) == result
    for lifecycle in lifecycles.values():
        lifecycle.begin.assert_awaited_once()
        lifecycle.reconcile.assert_awaited_once()


@pytest.mark.parametrize("changed", [
    {"version_id": "other"}, {"operation_id": "other"}, {"runner_id": 999},
    {"group_id": 999}, {"tenant_id": "other"}, {"generation": 2},
])
def test_initial_current_version_must_match_every_retained_identity(changed):
    config, admin, stores, lifecycles, registrar = pair()
    item = config["groups"]["a"]
    store = stores["a"]
    store.read_record.return_value = {"operation_id": item["operation_id"], "group_id": item["group_id"], "generation": 1,
        "qualification_parent": deepcopy(config["parent"]), "phase": "staged", "old_runner_id": None, "new_runner_id": 161}
    store.current.return_value = {**store.pending.return_value, "operation_id": item["operation_id"], "generation": 1, **changed}
    with pytest.raises(ValueError, match="current_token_already_present"):
        asyncio.run(workflow.stage_pair(config, admin, stores, registrar=registrar))
    registrar.RunnerLifecycle.assert_not_called()


@pytest.mark.parametrize("paused", [True, False])
def test_inherited_parent_runner_is_preserved_only_when_isolated(paused):
    config, admin, stores, lifecycles, registrar = pair()
    admin.pages.return_value = [{"id": 80, "description": "retained parent runner"}]
    admin.request = AsyncMock(return_value={"id": 80, "runner_type": "group_type", "paused": paused,
        "locked": True, "run_untagged": False, "tag_list": ["adp-group-60"]})
    if not paused:
        with pytest.raises(ValueError, match="parent_runner_not_isolated"):
            asyncio.run(workflow.stage_pair(config, admin, stores, registrar=registrar))
        registrar.RunnerLifecycle.assert_not_called()
    else:
        assert len(asyncio.run(workflow.stage_pair(config, admin, stores, registrar=registrar))) == 2
        admin.request.assert_awaited_once_with("GET", "runners/80")


def test_workflow_binds_source_and_inputs_before_oidc_and_cannot_apply():
    import yaml
    path = Path(__file__).resolve().parents[5] / ".github/workflows/gitlab-runners-fixture-register.yml"
    text = path.read_text()
    document = yaml.load(text, Loader=yaml.BaseLoader)
    job = document["jobs"]["stage"]
    assert job["if"] == "github.ref == 'refs/heads/main'" and job["environment"] == "${{ needs.target.outputs.environment }}" and job["needs"] == "target"
    steps = job["steps"]
    auth = next(i for i, step in enumerate(steps) if step.get("uses") == "./.github/actions/trusted-deployment")
    assert all(i < auth for i, step in enumerate(steps) if step.get("name") in {
        "Bind reviewed main source before authentication", "Validate exact protected fixture inputs"})
    for forbidden in ("terraform", "kubectl apply", "upload-artifact", "secrets."):
        assert forbidden not in text
