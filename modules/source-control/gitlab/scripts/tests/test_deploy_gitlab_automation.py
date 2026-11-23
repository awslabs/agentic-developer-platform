"""Exercise automation ownership, access handoff and non-activation boundaries."""
import copy
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

SPEC = importlib.util.spec_from_file_location("automation_installer", Path(__file__).parents[1] / "deploy-gitlab-automation.py")
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)
ACCOUNT = "123456789012"


def variables():
    roles = {key: "fixture-" + key.removesuffix("_role_name") for key in module.POLICIES.values()}
    return {"account_id": ACCOUNT, "environment": "test", "aws_region": "us-east-1",
            "gitlab_instance": "https://gitlab.example.test/gitlab", "webhook_url": "https://hooks.example.test/test/gitlab",
            **roles, "role_arns": {k: f"arn:aws:iam::{ACCOUNT}:role/{v}" for k, v in roles.items()}}


def plan(actions=None):
    value = variables()
    rows = [{"address": address, "type": "aws_iam_role_policy", "mode": "managed", "change": {
        "actions": actions or ["create"], "after": {"role": value[key], "name": "adp-test-gitlab-automation",
        "policy": json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "dynamodb:GetItem",
        "Resource": f"arn:aws:dynamodb:us-east-1:{ACCOUNT}:table/adp-test-gitlab-automation"}]})}, "after_unknown": {}}}
        for address, key in module.POLICIES.items()]
    rows.extend([
        {"address": "aws_dynamodb_table.repositories", "type": "aws_dynamodb_table", "change": {
            "actions": actions or ["create"], "after": {"name": "adp-test-gitlab-automation", "hash_key": "id",
            "deletion_protection_enabled": True}}},
        {"address": "aws_dynamodb_resource_policy.repositories", "type": "aws_dynamodb_resource_policy", "change": {
            "actions": actions or ["create"], "after": {"resource_arn": f"arn:aws:dynamodb:us-east-1:{ACCOUNT}:table/adp-test-gitlab-automation"}}},
    ])
    return {"resource_changes": rows, "complete": True, "errored": False}


def test_exact_existing_role_access_and_import_handoff():
    result = module.plan_contract(plan(), variables())
    assert len(result["checks"]) == len(result["policies"]) == len(result["imports"]) == 4
    assert {check["action"] for check in result["checks"]} == {"iam:PutRolePolicy"}
    assert result["pass_role"] == []
    for row in result["policies"]:
        assert isinstance(row["policy"], dict)
        assert row["policy_name"] == "adp-test-gitlab-automation"
        assert row["role_arn"] in variables()["role_arns"].values()


@pytest.mark.parametrize("actions", [["delete"], ["create", "delete"], ["delete", "create"]])
def test_delete_and_replacement_refused(actions):
    with pytest.raises(module.gitlab.InstallError, match="deletion/replacement"):
        module.plan_contract(plan(actions), variables())


@pytest.mark.parametrize("change", ["foreign_role", "unknown_policy", "malformed_policy", "unrelated", "missing", "unprotected_registry"])
def test_unsafe_or_incomplete_plan_refused(change):
    document = plan()
    row = document["resource_changes"][0]
    if change == "foreign_role":
        row["change"]["after"]["role"] = "operator-admin"
    elif change == "unknown_policy":
        row["change"]["after_unknown"]["policy"] = True
    elif change == "malformed_policy":
        row["change"]["after"]["policy"] = "null"
    elif change == "unrelated":
        document["resource_changes"].append({**row, "address": "aws_iam_role.operator"})
    elif change == "missing":
        document["resource_changes"].pop(0)
    else:
        document["resource_changes"][-2]["change"]["after"]["deletion_protection_enabled"] = False
    with pytest.raises(module.gitlab.InstallError):
        module.plan_contract(document, variables())


def test_noop_plan_needs_no_iam_grant_or_import():
    result = module.plan_contract(plan(["no-op"]), variables())
    assert result["checks"] == result["imports"] == []
    assert len(result["policies"]) == 4


@pytest.mark.parametrize("field,value", [("complete", False), ("complete", None), ("errored", True),
                                         ("errored", None), ("deferred_changes", [{}]),
                                         ("checks", [{"status": "unknown"}]), ("checks", [{"status": "fail"}])])
def test_incomplete_or_errored_plan_refused(field, value):
    document = plan()
    document[field] = value
    with pytest.raises(module.gitlab.InstallError):
        module.plan_contract(document, variables())


@pytest.mark.parametrize("address", sorted(module.ADDRESSES))
def test_every_owned_resource_is_required_exactly_once(address):
    document = plan()
    document["resource_changes"] = [row for row in document["resource_changes"] if row["address"] != address]
    with pytest.raises(module.gitlab.InstallError, match="exactly six"):
        module.plan_contract(document, variables())
    document = plan()
    document["resource_changes"].append(copy.deepcopy(next(row for row in document["resource_changes"] if row["address"] == address)))
    with pytest.raises(module.gitlab.InstallError, match="exactly six"):
        module.plan_contract(document, variables())


def test_configuration_selects_ingress_without_opening_worker_or_flow_admission():
    result = module.configuration(variables())
    assert result["webhook_configuration"] == {"gitlab_webhook_enabled": True,
        "gitlab_automation_instance": "https://gitlab.example.test/gitlab", "gitlab_automation_table": "adp-test-gitlab-automation"}
    assert result["gateway_configuration"] == {"gitlab_automation_table": "adp-test-gitlab-automation"}
    encoded = json.dumps(result).lower()
    for forbidden in ("authority", "admission", "dispatch_enabled", "flow_enabled", "runtime_ready", "secret", "token"):
        assert forbidden not in encoded
    assert len(json.loads(result["runtime_config_map"]["ADP_GITLAB_AUTOMATION_CREDENTIAL_READERS"])) == 3


def test_owned_resource_resolution_rejects_ambiguous_and_untracked_roles():
    item = {"type": "aws_iam_role", "name": "gateway_service_irsa", "module": "module.eks",
            "instances": [{"attributes": {"arn": f"arn:aws:iam::{ACCOUNT}:role/fixture"}}]}
    state = {"resources": [item]}
    assert module.owned(state, "aws_iam_role", "gateway_service_irsa", "module.eks")["arn"].endswith("/fixture")
    with pytest.raises(module.gitlab.InstallError):
        module.owned(state, "aws_iam_role", "gateway_service_irsa")
    state["resources"].append(copy.deepcopy(item))
    with pytest.raises(module.gitlab.InstallError):
        module.owned(state, "aws_iam_role", "gateway_service_irsa", "module.eks")


def test_role_paths_retained_and_foreign_account_refused():
    assert module.role_name(f"arn:aws:iam::{ACCOUNT}:role/service-role/fixture", ACCOUNT) == "fixture"
    with pytest.raises(module.gitlab.InstallError):
        module.role_name("arn:aws:iam::000000000999:role/fixture", ACCOUNT)


class Runtime(module.AutomationInstaller):
    def __init__(self, tmp_path, *, actions=None):
        self.work = tmp_path
        self.account = ACCOUNT
        self.principal = f"arn:aws:iam::{ACCOUNT}:role/operator"
        self.variables = variables()
        self.contract = module.plan_contract(plan(actions), self.variables)
        self.args = SimpleNamespace(require_no_iam_changes=True, env="test", region="us-east-1")
        self.backend = {"bucket": "fixture-state", "key": "test/modules/gitlab-automation/terraform.tfstate"}
        self.role_ids = {name: "id-" + name for key, name in self.variables.items() if key in module.POLICIES.values()}
        self.receipt = {"stages": {"infrastructure-plan": {"plan_sha256": ""}}}
        self.calls = []
        self.policies = {row["role_name"]: row["policy"] for row in self.contract["policies"]}

    def identity(self):
        return self.principal

    def client(self, name):
        assert name == "iam"
        return self

    def get_role_policy(self, *, RoleName, PolicyName):
        assert PolicyName == "adp-test-gitlab-automation"
        return {"PolicyDocument": self.policies[RoleName]}

    def get_role(self, *, RoleName):
        return {"Role": {"RoleId": "id-" + RoleName}}

    def terraform(self, root, argv, label):
        self.calls.append((argv, label))
        return "{}"

    def record(self, stage, result):
        self.receipt["stages"][stage] = result


def test_import_checks_every_policy_before_first_state_mutation(tmp_path):
    runtime = Runtime(tmp_path)
    runtime.policies[list(runtime.policies)[-1]] = {"Version": "2012-10-17", "Statement": []}
    with pytest.raises(module.gitlab.InstallError, match="differs"):
        runtime.import_prerequisites()
    assert runtime.calls == []


def test_exact_imports_preserve_create_plan_evidence(tmp_path):
    runtime = Runtime(tmp_path)
    for name in ("gitlab-automation.tfplan", "gitlab-automation.plan.json", "iam-prerequisites.json"):
        (tmp_path / name).write_text("original-evidence")
    runtime.import_prerequisites()
    assert len(runtime.calls) == 4
    for (argv, _), item in zip(runtime.calls, runtime.contract["imports"]):
        assert argv[0] == "import" and argv[-2:] == [item["address"], item["id"]]
    assert (tmp_path / "before-import-gitlab-automation.tfplan").read_text() == "original-evidence"


def import_manifest(runtime):
    row = runtime.contract["policies"][0]
    identifier = next(item["id"] for item in runtime.contract["imports"] if item["address"] == row["address"])
    return {"schema_version": 1, "account_id": runtime.account, "region": runtime.args.region,
            "environment": runtime.args.env, "backend": runtime.backend, "principal_arn": runtime.principal,
            "imports": [{"address": row["address"], "id": identifier, "role_arn": row["role_arn"], "policy": row["policy"]}]}


def test_selected_import_does_not_require_unprovisioned_policies(tmp_path):
    runtime = Runtime(tmp_path)
    manifest = import_manifest(runtime)
    selected = runtime.contract["policies"][0]
    runtime.policies = {selected["role_name"]: selected["policy"]}
    for name in ("gitlab-automation.tfplan", "gitlab-automation.plan.json", "iam-prerequisites.json"):
        (tmp_path / name).write_text("original-evidence")
    result = runtime.import_prerequisites(manifest)
    assert result == {selected["address"]}
    assert len(runtime.calls) == 1
    assert runtime.calls[0][0][-2:] == [selected["address"], manifest["imports"][0]["id"]]


@pytest.mark.parametrize("defect", ["account", "region", "environment", "backend", "principal", "duplicate",
                                   "unknown", "empty", "id", "role", "policy", "noop"])
def test_selected_import_rejects_unbound_or_unplanned_resources(tmp_path, defect):
    runtime = Runtime(tmp_path)
    manifest = copy.deepcopy(import_manifest(runtime))
    entry = manifest["imports"][0]
    if defect == "account":
        manifest["account_id"] = "000000000999"
    elif defect == "region":
        manifest["region"] = "eu-west-1"
    elif defect == "environment":
        manifest["environment"] = "production"
    elif defect == "backend":
        manifest["backend"]["key"] = "other-state"
    elif defect == "principal":
        manifest["principal_arn"] += "-other"
    elif defect == "duplicate":
        manifest["imports"].append(copy.deepcopy(entry))
    elif defect == "unknown":
        entry["address"] = "aws_iam_role.operator"
    elif defect == "empty":
        manifest["imports"] = []
    elif defect == "id":
        entry["id"] += "-other"
    elif defect == "role":
        entry["role_arn"] += "-other"
    elif defect == "policy":
        entry["policy"]["Statement"][0]["Action"] = "*"
    else:
        runtime.contract["policies"][0]["actions"] = ["no-op"]
    with pytest.raises(module.gitlab.InstallError):
        runtime.import_prerequisites(manifest)
    assert runtime.calls == []


def test_import_rejects_replaced_service_role(tmp_path):
    runtime = Runtime(tmp_path)
    runtime.role_ids[next(iter(runtime.role_ids))] = "other-role-id"
    with pytest.raises(module.gitlab.InstallError, match="replaced"):
        runtime.import_prerequisites(import_manifest(runtime))
    assert runtime.calls == []


def test_import_only_stops_after_fresh_plan_and_retained_state_verification(tmp_path):
    runtime = Runtime(tmp_path)
    path = tmp_path / "selection.json"
    path.write_text(json.dumps(import_manifest(runtime)))
    runtime.args = SimpleNamespace(**vars(runtime.args), dry_run=False, plan_only=False,
        import_existing_iam=False, iam_import_manifest=str(path), import_only=True)
    stages = []
    def fresh_plan():
        stages.append("plan")
        for name in ("gitlab-automation.tfplan", "gitlab-automation.plan.json", "iam-prerequisites.json"):
            (tmp_path / name).write_text("plan-" + str(len(stages)))
        if any(argv[0] == "import" for argv, _ in runtime.calls):
            runtime.contract["policies"][0]["actions"] = ["no-op"]
        return tmp_path / "gitlab-automation.tfplan"
    runtime.discover = lambda: None
    runtime.plan_module = fresh_plan
    runtime.verify_retained_states = lambda: stages.append("retained")
    runtime.apply_module = lambda _: pytest.fail("Import-only must never apply infrastructure")
    runtime.run()
    assert stages == ["plan", "plan", "retained"]
    assert runtime.receipt["status"] == "imported"
    assert len(runtime.calls) == 1
    assert (tmp_path / "before-import-gitlab-automation.tfplan").read_text() == "plan-1"
    assert (tmp_path / "gitlab-automation.tfplan").read_text() == "plan-2"


def test_no_iam_gate_blocks_before_any_apply(tmp_path):
    runtime = Runtime(tmp_path)
    saved = tmp_path / "saved.tfplan"
    saved.write_bytes(b"reviewed-plan")
    runtime.receipt["stages"]["infrastructure-plan"]["plan_sha256"] = module.digest(saved)
    with pytest.raises(module.gitlab.InstallError, match="still changes IAM"):
        runtime.apply_module(saved)
    assert runtime.calls == []


def test_altered_saved_plan_cannot_apply(tmp_path):
    runtime = Runtime(tmp_path, actions=["no-op"])
    saved = tmp_path / "saved.tfplan"
    saved.write_bytes(b"altered-plan")
    runtime.receipt["stages"]["infrastructure-plan"]["plan_sha256"] = "0" * 64
    with pytest.raises(module.gitlab.InstallError, match="plan changed"):
        runtime.apply_module(saved)
    assert runtime.calls == []


class RegistryRuntime(module.AutomationInstaller):
    def __init__(self):
        self.account = ACCOUNT
        self.args = SimpleNamespace(env="test", region="us-east-1")
        self.existing = {"resources": []}
        self.table = None
        self.policy = None
        self.pitr = "ENABLED"

    def client(self, name):
        assert name == "dynamodb"
        return self

    def describe_table(self, **kwargs):
        if self.table is None:
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "DescribeTable")
        return {"Table": self.table}

    def get_resource_policy(self, **kwargs):
        if self.policy is None:
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "PolicyNotFoundException"}}, "GetResourcePolicy")
        return {"Policy": json.dumps(self.policy)}

    def describe_continuous_backups(self, **kwargs):
        return {"ContinuousBackupsDescription": {"PointInTimeRecoveryDescription": {"PointInTimeRecoveryStatus": self.pitr}}}

    def install_fixture(self):
        arn = f"arn:aws:dynamodb:us-east-1:{ACCOUNT}:table/adp-test-gitlab-automation"
        self.table = {"TableArn": arn, "TableStatus": "ACTIVE", "DeletionProtectionEnabled": True}
        self.policy = {"Version": "2012-10-17", "Statement": [{"Effect": "Deny", "Action": "dynamodb:GetItem", "Resource": arn}]}
        self.existing["resources"] = [
            {"type": "aws_dynamodb_table", "name": "repositories", "instances": [{"attributes": {"arn": arn}}]},
            {"type": "aws_dynamodb_resource_policy", "name": "repositories", "instances": [{"attributes": {
                "resource_arn": arn, "policy": json.dumps(self.policy)}}]},
        ]


def test_fresh_registry_proves_absence_and_installed_registry_proves_exact_ownership():
    runtime = RegistryRuntime()
    runtime.verify_registry_ownership()
    runtime.install_fixture()
    runtime.verify_registry_ownership(ready=True)


@pytest.mark.parametrize("defect", ["untracked_table", "untracked_policy", "missing_table", "missing_policy",
                                   "policy_drift", "inactive", "unprotected", "no_recovery"])
def test_registry_collision_or_failed_readback_refused(defect):
    runtime = RegistryRuntime()
    runtime.install_fixture()
    if defect == "untracked_table":
        runtime.existing["resources"] = []
    elif defect == "untracked_policy":
        runtime.existing["resources"].pop()
    elif defect == "missing_table":
        runtime.table = None
    elif defect == "missing_policy":
        runtime.policy = None
    elif defect == "policy_drift":
        runtime.policy = {"Version": "2012-10-17", "Statement": []}
    elif defect == "inactive":
        runtime.table["TableStatus"] = "UPDATING"
    elif defect == "unprotected":
        runtime.table["DeletionProtectionEnabled"] = False
    else:
        runtime.pitr = "DISABLED"
    with pytest.raises(module.gitlab.InstallError):
        runtime.verify_registry_ownership(ready=True)
