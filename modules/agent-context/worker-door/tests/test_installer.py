"""Exercise the real selected Terraform plan and installer containment gates."""
import copy
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[4]
SPEC = importlib.util.spec_from_file_location("worker_door_installer", ROOT / "modules/agent-context/scripts/deploy-worker-door.py")
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)
VARIABLES = {"account_id": "123456789012", "environment": "test",
             "image": "123456789012.dkr.ecr.us-east-1.amazonaws.com/adp-test-agent-context-context-mcp@sha256:" + "a" * 64}


@pytest.fixture
def eks_binding():
    issuer = "oidc.eks.us-east-1.amazonaws.com/id/" + "A" * 32
    outputs = {"eks_cluster_name": "adp-test-eks-cluster", "eks_cluster_endpoint": "https://cluster.example.test",
               "eks_oidc_issuer": issuer, "eks_oidc_provider_arn": "arn:aws:iam::123456789012:oidc-provider/" + issuer,
               "vpc_id": "vpc-12345678"}
    platform = {"outputs": {key: {"value": value} for key, value in outputs.items()}}
    live = {"arn": "arn:aws:eks:us-east-1:123456789012:cluster/adp-test-eks-cluster",
            "endpoint": outputs["eks_cluster_endpoint"], "identity": {"oidc": {"issuer": "https://" + issuer}},
            "resourcesVpcConfig": {"vpcId": outputs["vpc_id"]}}
    return platform, live, issuer


@pytest.mark.parametrize("prefix", ["", "https://"])
def test_eks_binding_accepts_canonical_schemeless_output_and_https_url(eks_binding, prefix):
    platform, live, issuer = eks_binding
    platform["outputs"]["eks_oidc_issuer"]["value"] = prefix + issuer
    assert module.verify_eks_binding(platform, live, account="123456789012", region="us-east-1") == issuer


@pytest.mark.parametrize("defect", ["cluster", "endpoint", "issuer", "vpc", "provider", "provider_account", "http"])
def test_eks_binding_normalization_never_accepts_another_identity(eks_binding, defect):
    platform, live, issuer = eks_binding
    if defect == "cluster":
        live["arn"] += "-other"
    elif defect == "endpoint":
        live["endpoint"] = "https://other.example.test"
    elif defect == "issuer":
        live["identity"]["oidc"]["issuer"] = "https://" + issuer[:-1] + "B"
    elif defect == "vpc":
        live["resourcesVpcConfig"]["vpcId"] = "vpc-ffffffff"
    elif defect == "provider":
        platform["outputs"]["eks_oidc_provider_arn"]["value"] += "other"
    elif defect == "provider_account":
        platform["outputs"]["eks_oidc_provider_arn"]["value"] = "arn:aws:iam::999999999999:oidc-provider/" + issuer
    else:
        platform["outputs"]["eks_oidc_issuer"]["value"] = "http://" + issuer
    with pytest.raises(module.common.InstallError, match="EKS target"):
        module.verify_eks_binding(platform, live, account="123456789012", region="us-east-1")


@pytest.fixture(scope="module")
def rendered(tmp_path_factory):
    root = tmp_path_factory.mktemp("worker-door-plan") / "infra"
    shutil.copytree(module.INFRA, root, ignore=shutil.ignore_patterns(".terraform"))
    subprocess.run(["terraform", "init", "-backend=false", "-input=false", "-no-color"], cwd=root,
                   check=True, capture_output=True, timeout=120)
    result = subprocess.run(["terraform", "test", "-filter=tests/selected.tftest.hcl", "-json", "-verbose", "-no-color"],
                            cwd=root, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    plan = next(event["test_plan"] for line in result.stdout.splitlines()
                if (event := json.loads(line)).get("type") == "test_plan")
    # Terraform test emits the actual resource changes but omits saved-plan
    # completion metadata. Those flags have separate refusal cases below.
    return {**plan, "complete": True, "errored": False}


def test_actual_plan_has_only_selected_resources_and_exact_access(rendered):
    result = module.plan_contract(rendered, VARIABLES)
    assert len(result["resources"]) == 4
    assert len(result["checks"]) == 6
    assert result["pass_role"] == []
    assert len({row["address"] for row in rendered["resource_changes"]}) == 18
    policies = {row["address"]: row["policy"] for row in result["resources"]}
    runtime = policies["aws_iam_role_policy.runtime"]["Statement"]
    assert runtime[0]["Resource"].endswith("dbuser:db-FIXTURE/agent_context_door")
    assert {action for row in runtime for action in ([row["Action"]] if isinstance(row["Action"], str) else row["Action"])} == {
        "rds-db:connect", "s3:ListBucket", "s3:GetObject", "s3:PutObject"}
    assert all(row["Resource"] != "*" for row in runtime)
    assert policies["aws_iam_role_policy.bootstrap"]["Statement"] == [{
        "Effect": "Allow", "Action": "rds-db:connect",
        "Resource": "arn:aws:rds-db:us-east-1:123456789012:dbuser:db-FIXTURE/fixture_master",
    }]
    for row in result["resources"]:
        if row["address"] in module.ROLES:
            statement = row["policy"]["Statement"][0]
            assert statement["Action"] == "sts:AssumeRoleWithWebIdentity"
            assert len(statement["Condition"]["StringEquals"]) == 2


@pytest.mark.parametrize("defect", ["incomplete", "deferred", "errored", "missing", "duplicate", "foreign",
                                   "delete", "replace", "role", "unknown_policy", "image", "force_destroy"])
def test_actual_plan_rejects_unsafe_changes(rendered, defect):
    plan = copy.deepcopy(rendered)
    rows = {row["address"]: row for row in plan["resource_changes"]}
    role = rows['aws_iam_role.door["runtime"]']["change"]
    if defect == "incomplete":
        plan["complete"] = False
    elif defect == "deferred":
        plan["deferred_changes"] = [{}]
    elif defect == "errored":
        plan["errored"] = True
    elif defect == "missing":
        plan["resource_changes"].pop()
    elif defect == "duplicate":
        plan["resource_changes"].append(copy.deepcopy(plan["resource_changes"][0]))
    elif defect == "foreign":
        plan["resource_changes"][0]["address"] = "aws_iam_role.operator"
    elif defect == "delete":
        role["actions"] = ["delete"]
    elif defect == "replace":
        role["actions"] = ["delete", "create"]
    elif defect == "role":
        role["after"]["name"] = "foreign-role"
    elif defect == "unknown_policy":
        role["after_unknown"]["assume_role_policy"] = True
    elif defect == "image":
        rows["kubernetes_deployment_v1.door"]["change"]["after"]["spec"][0]["template"][0]["spec"][0]["container"][0]["image"] = "unreviewed:latest"
    else:
        rows["aws_s3_bucket.content"]["change"]["after"]["force_destroy"] = True
    with pytest.raises(module.common.InstallError):
        module.plan_contract(plan, VARIABLES)


def test_imported_roles_allow_only_verified_tags_representation_delta():
    after = {"name": "fixture", "tags": {}, "tags_all": {"Module": "worker-door"}, "assume_role_policy": "exact"}
    change = {"before": {**after, "tags": {"Module": "worker-door"}}, "after": after, "after_unknown": {}}
    assert module.provider_only_role_change(change)
    change["after"]["assume_role_policy"] = "different"
    assert not module.provider_only_role_change(change)


@pytest.mark.parametrize("address", ["aws_iam_role_policy.bootstrap", "aws_iam_role_policy.runtime"])
def test_only_bootstrap_policy_update_is_materialized_for_coordinator(rendered, address):
    plan = copy.deepcopy(rendered)
    row = next(row for row in plan["resource_changes"] if row["address"] == address)
    row["change"]["actions"] = ["update"]
    row["change"]["before"] = {**row["change"]["after"], "policy": json.dumps({
        "Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "secretsmanager:GetSecretValue", "Resource": "old-master-secret"}],
    })}
    if address != "aws_iam_role_policy.bootstrap":
        with pytest.raises(module.common.InstallError, match="Existing Door IAM changed"):
            module.plan_contract(plan, VARIABLES)
        return
    contract = module.plan_contract(plan, VARIABLES)
    policy = next(row for row in contract["resources"] if row["address"] == "aws_iam_role_policy.bootstrap")
    assert policy["actions"] == ["update"] and policy["api_mutation"] is True
    assert {"action": "iam:PutRolePolicy", "resource": policy["role_arn"]} in contract["checks"]


def test_no_iam_changes_apply_gate_refuses_materialized_policy_update(tmp_path):
    runtime = object.__new__(module.Installer)
    runtime.args = SimpleNamespace(require_no_iam_changes=True)
    runtime.contract = {"checks": [{"action": "iam:PutRolePolicy", "resource": "exact-bootstrap-role"}]}
    for method in ("verify_dependencies", "verify_namespace", "verify_storage", "verify_image"):
        setattr(runtime, method, lambda: None)
    runtime.kubectl = lambda *a, **kw: json.dumps({"data": {"enable-network-policy-controller": "true"}})
    runtime.terraform = lambda *a, **kw: pytest.fail("Unprovisioned IAM must not reach Terraform apply")
    saved = tmp_path / "reviewed-plan"
    saved.write_bytes(b"fixture-plan")
    runtime.plan_sha = module.digest(saved)
    with pytest.raises(module.common.InstallError, match="Door plan still mutates IAM"):
        runtime.apply(saved)


@pytest.mark.parametrize("before,live", [(None, {"metadata": {"uid": "foreign"}}),
    ({"metadata": [{"uid": "owned"}]}, None),
    ({"metadata": [{"uid": "owned"}]}, {"metadata": {"uid": "replaced", "labels": {"adp.dev/owner": "adp-test-worker-door"}}})])
def test_namespace_collision_or_replacement_refused(before, live):
    runtime = object.__new__(module.Installer)
    runtime.owned = {"kubernetes_namespace_v1.door": before} if before else {}
    runtime.args = SimpleNamespace(env="test")
    runtime.kubectl = lambda *a, **kw: json.dumps(live) if live else ""
    with pytest.raises(module.common.InstallError):
        runtime.verify_namespace()


def test_import_only_never_applies_and_requires_fresh_imported_iam_plan(tmp_path, rendered):
    runtime = object.__new__(module.Installer)
    runtime.work = tmp_path
    runtime.args = SimpleNamespace(iam_import_manifest="selected", import_only=True, plan_only=False)
    runtime.receipt = {}
    runtime.discover = lambda: None
    selected = 'aws_iam_role.door["runtime"]'
    calls = []
    def plan():
        calls.append("plan")
        runtime.contract = module.plan_contract(rendered, VARIABLES)
        if len(calls) > 1:
            for row in runtime.contract["resources"]:
                if row["address"] == selected:
                    row["api_mutation"] = False
        return tmp_path / "plan"
    runtime.plan = plan
    runtime.import_selected = lambda: [selected]
    runtime.verify_dependencies = lambda: calls.append("verify")
    runtime.apply = lambda _: pytest.fail("Import-only may not apply")
    runtime.run()
    assert calls == ["plan", "plan", "verify"]
    assert runtime.receipt["status"] == "imported"


def test_existing_evidence_directory_is_refused_before_installer_construction(tmp_path, monkeypatch):
    evidence = tmp_path / "operation.log"
    evidence.write_text("must retain")
    monkeypatch.setattr(module, "Installer", lambda *a: pytest.fail("Do not reset an existing receipt"))
    assert module.main(["--account", VARIABLES["account_id"], "--work-dir", str(tmp_path), "--image", VARIABLES["image"], "--plan-only"]) == 1
    assert evidence.read_text() == "must retain"


def test_sdk_and_terraform_use_same_profile_without_inherited_credential_or_variable_overrides(tmp_path, monkeypatch):
    import boto3
    sessions = []
    monkeypatch.setattr(boto3, "Session", lambda **kwargs: sessions.append(kwargs))
    monkeypatch.setenv("AWS_PROFILE", "confirmed-fixture")
    injected = {"AWS_ACCESS_KEY_ID": "fixture", "AWS_SESSION_TOKEN": "fixture", "AWS_ROLE_ARN": "fixture",
                "AWS_WEB_IDENTITY_TOKEN_FILE": "/fixture", "AWS_ENDPOINT_URL_STS": "https://other.example.test",
                "TF_CLI_ARGS_plan": "-var-file=other", "TF_VAR_account_id": "000000000999", "TF_WORKSPACE": "foreign"}
    for key, value in injected.items():
        monkeypatch.setenv(key, value)
    runtime = module.Installer(SimpleNamespace(region="us-east-1", work_dir=str(tmp_path), env="test"), {})
    assert sessions[-1] == {"profile_name": "confirmed-fixture", "region_name": "us-east-1"}
    assert runtime.process_env["AWS_PROFILE"] == runtime.process_env["AWS_DEFAULT_PROFILE"] == "confirmed-fixture"
    assert runtime.process_env["TF_WORKSPACE"] == "default"
    assert all(key not in runtime.process_env for key in injected if key != "TF_WORKSPACE")


@pytest.mark.parametrize("defect", ["foreign_bucket", "missing_bucket", "tags", "foreign_policy", "changed_policy"])
def test_storage_collision_and_retained_ownership_drift_are_refused(defect):
    from botocore.exceptions import ClientError
    runtime = object.__new__(module.Installer)
    runtime.account = VARIABLES["account_id"]
    runtime.args = SimpleNamespace(env="test")
    bucket = "adp-test-worker-door-" + runtime.account
    policy = {"Version": "2012-10-17", "Statement": [{"Effect": "Deny", "Action": "s3:*", "Resource": "exact"}]}
    runtime.owned = {"aws_s3_bucket.content": {"bucket": bucket, "tags_all": {"Module": "worker-door"}},
                     "aws_s3_bucket_policy.content": {"policy": json.dumps(policy)}}
    def head(**kwargs):
        assert kwargs["ExpectedBucketOwner"] == runtime.account
        if defect == "missing_bucket":
            raise ClientError({"Error": {"Code": "404"}}, "HeadBucket")
    if defect == "foreign_bucket":
        runtime.owned.pop("aws_s3_bucket.content")
    if defect == "foreign_policy":
        runtime.owned.pop("aws_s3_bucket_policy.content")
    live_policy = {"Version": "2012-10-17", "Statement": []} if defect == "changed_policy" else policy
    client = SimpleNamespace(head_bucket=head,
        get_bucket_tagging=lambda **kwargs: {"TagSet": [{"Key": "Module", "Value": "foreign" if defect == "tags" else "worker-door"}]},
        get_bucket_policy=lambda **kwargs: {"Policy": json.dumps(live_policy)})
    runtime.client = lambda _: client
    with pytest.raises(module.common.InstallError):
        runtime.verify_storage()


@pytest.mark.parametrize("defect", [None, "secret", "username", "resource_id", "iam_disabled"])
def test_database_bootstrap_identity_is_bound_to_live_original_instance(defect):
    runtime = object.__new__(module.Installer)
    runtime.principal = "fixture-operator"
    runtime.identity = lambda: runtime.principal
    runtime.database_binding = {"identifier": "owned-db", "arn": "owned-db-arn", "resource_id": "db-OWNED",
                                "address": "owned-db.example.test", "master_secret_arn": "owned-secret-arn", "username": "owned_master"}
    live = {"DBInstanceArn": "owned-db-arn", "DbiResourceId": "db-OWNED", "Endpoint": {"Address": "owned-db.example.test"},
            "IAMDatabaseAuthenticationEnabled": True, "MasterUsername": "owned_master",
            "MasterUserSecret": {"SecretArn": "owned-secret-arn"}}
    if defect == "secret":
        live["MasterUserSecret"]["SecretArn"] = "foreign-secret-arn"
    elif defect == "username":
        live["MasterUsername"] = "other_master"
    elif defect == "resource_id":
        live["DbiResourceId"] = "db-OTHER"
    elif defect == "iam_disabled":
        live["IAMDatabaseAuthenticationEnabled"] = False
    runtime.client = lambda _: SimpleNamespace(describe_db_instances=lambda **kw: {"DBInstances": [live]})
    runtime.states = {}
    runtime.key_uid = "fixture-key-uid"
    runtime.variables = {"verification_keys": "fixture-public-key"}
    runtime.kubectl = lambda *a, **kw: json.dumps({"metadata": {"uid": "fixture-key-uid"}, "data": {"keys.json": "fixture-public-key"}})
    if defect:
        with pytest.raises(module.common.InstallError, match="RDS instance changed"):
            runtime.verify_dependencies()
    else:
        runtime.verify_dependencies()
