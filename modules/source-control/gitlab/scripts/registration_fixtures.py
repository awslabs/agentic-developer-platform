"""Stage two run-owned fixture runners without activating jobs or managers."""
import argparse
import asyncio
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from deployment_scope import FIELDS as DEPLOYMENT_FIELDS, validate as validate_deployment_scope
from registration_workflow import digest, identity, registrar_module, verify_secret_policies, write_private

UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"


def require(condition, code):
    if not condition:
        raise ValueError("fixture_registration_" + code)


def validate(config, env):
    require(isinstance(config, dict) and set(config) - DEPLOYMENT_FIELDS == {
        "schema_version", "account_id", "region", "environment", "role_arn", "exporter_role_arn",
        "run_id", "parent", "product_group_ids", "groups", "instance_url", "runner_url", "cluster",
        "admin_secret_arn", "admin_user_id", "ca_secret_arn", "ca_version", "ca_sha256", "secret_policy_sha256"}
        and type(config["schema_version"]) is int and config["schema_version"] == 1, "config_invalid")
    account, region = config["account_id"], config["region"]
    validate_deployment_scope(config, env, account, config["environment"], region, config["role_arn"])
    require(account == env["ACCOUNT_ID"] and re.fullmatch(r"[0-9]{12}", account)
            and region == env["AWS_REGION"] and re.fullmatch(r"[a-z]{2}(?:-[a-z]+)+-[0-9]+", region)
            and config["environment"] == "dev" and config["cluster"] == "adp-dev-eks-cluster"
            and config["role_arn"] == env["EXPECTED_ROLE"]
            and config["role_arn"] == f"arn:aws:iam::{account}:role/adp-dev-gitlab-trusted-deployment"
            and config["exporter_role_arn"] == f"arn:aws:iam::{account}:role/adp-dev-gitlab-runner-ca-exporter",
            "target_mismatch")
    require(config["run_id"] == env["QUALIFICATION_RUN_ID"] and re.fullmatch(UUID, config["run_id"])
            and re.fullmatch(r"[0-9a-f]{40}", env["SOURCE_REVISION"])
            and digest(config) == env["FIXTURE_CONFIG_SHA256"], "source_or_config_mismatch")
    parent, products, groups = config["parent"], config["product_group_ids"], config["groups"]
    require(isinstance(products, list) and 1 <= len(products) <= 4
            and all(type(g) is int and g > 0 for g in products) and len(set(products)) == len(products)
            and isinstance(groups, dict) and set(groups) == {"a", "b"}, "groups_invalid")
    registrar = registrar_module()
    seen, operations = set(products), set()
    secrets = set()
    for label, group in groups.items():
        require(isinstance(group, dict) and set(group) == {"tenant_id", "group_id", "operation_id", "token_secret_arn"}
                and type(group["group_id"]) is int and group["group_id"] > 0
                and group["tenant_id"] == f"gitlab-runner-qualification/{config['run_id']}/{label}", "group_invalid")
        registrar.verify_qualification_parent(group["tenant_id"], group["group_id"], parent)
        require(parent["run_id"] == config["run_id"] and parent["group_id"] not in products
                and group["group_id"] not in seen and group["group_id"] != parent["group_id"]
                and re.fullmatch(UUID, group["operation_id"]) and group["operation_id"] not in operations,
                "owned_scope_required")
        seen.add(group["group_id"])
        operations.add(group["operation_id"])
        require(re.fullmatch(fr"arn:aws:secretsmanager:{region}:{account}:secret:adp/dev/gitlab-runner/{group['group_id']}-[A-Za-z0-9]{{6}}",
                             group["token_secret_arn"]), "secret_scope_invalid")
        secrets.add(group["token_secret_arn"])
    for key in ("instance_url", "runner_url"):
        require(re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[1-9][0-9]{0,4})?(?:/[A-Za-z0-9_-]+)*/?", config[key]), "url_invalid")
    require(type(config["admin_user_id"]) is int and config["admin_user_id"] > 0
            and re.fullmatch(fr"arn:aws:secretsmanager:{region}:{account}:secret:adp/dev/gitlab-admin-token-[A-Za-z0-9]{{6}}", config["admin_secret_arn"])
            and re.fullmatch(fr"arn:aws:secretsmanager:{region}:{account}:secret:adp/dev/gitlab/ca-chain-[A-Za-z0-9]{{6}}", config["ca_secret_arn"])
            and re.fullmatch(UUID, config["ca_version"]) and re.fullmatch(r"[0-9a-f]{64}", config["ca_sha256"]), "credential_binding_invalid")
    require(isinstance(config["secret_policy_sha256"], dict)
            and set(config["secret_policy_sha256"]) == secrets | {config["admin_secret_arn"]}
            and all(re.fullmatch(r"[0-9a-f]{64}", value) for value in config["secret_policy_sha256"].values()), "policy_binding_invalid")
    return config


def initial_current_matches(store, item, record):
    """AWS also labels the first AWSPENDING version AWSCURRENT automatically."""
    current = store.current()
    if current is None:
        return True
    return bool(record and record.get("old_runner_id") is None and record.get("generation") == 1
                and record.get("operation_id") == item["operation_id"]
                and current.get("operation_id") == current.get("version_id") == item["operation_id"]
                and current.get("runner_id") == record.get("new_runner_id")
                and current.get("group_id") == item["group_id"] and current.get("tenant_id") == item["tenant_id"]
                and current.get("generation") == 1)


async def stage_pair(config, admin, stores, *, registrar=None):
    registrar = registrar or registrar_module()
    require(admin.owner_id == config["admin_user_id"], "admin_identity_mismatch")
    await registrar.verify_tenant_group(admin, config["parent"]["tenant_id"], config["parent"]["group_id"])
    # GitLab includes inherited parent runners in each child's list. Preserve
    # them, but require they are paused and cannot select fixture tags.
    inherited = set()
    for row in await admin.pages(f"groups/{config['parent']['group_id']}/runners"):
        details = await admin.request("GET", f"runners/{row['id']}")
        require(details.get("id") == row["id"] and details.get("runner_type") == "group_type"
                and details.get("paused") is True and details.get("locked") is True
                and details.get("run_untagged") is False
                and details.get("tag_list") == [f"adp-group-{config['parent']['group_id']}"], "parent_runner_not_isolated")
        inherited.add(row["id"])
    # Verify both groups and records before the first GitLab or secret write.
    # A partial earlier operation may resume only with the same retained IDs.
    for label, item in config["groups"].items():
        await registrar.verify_tenant_group(admin, item["tenant_id"], item["group_id"], qualification_parent=config["parent"])
        record = stores[label].read_record()
        require(record is None or (record.get("operation_id") == item["operation_id"]
                and record.get("group_id") == item["group_id"] and record.get("qualification_parent") == config["parent"]
                and record.get("phase") in {"intent", "candidate", "staged"} and record.get("old_runner_id") is None),
                "operation_conflict")
        require(initial_current_matches(stores[label], item, record), "current_token_already_present")
        existing = await admin.pages(f"groups/{item['group_id']}/runners")
        require(isinstance(existing, list) and all(row.get("id") in inherited or row.get("description") == f"ADP runner {item['operation_id']}"
                for row in existing), "unowned_runner_present")
    result = {}
    for label, item in config["groups"].items():
        lifecycle = registrar.RunnerLifecycle(admin, stores[label], item["tenant_id"], item["group_id"],
                [f"adp-group-{item['group_id']}"], "not_protected", qualification_parent=config["parent"])
        record = stores[label].read_record()
        staged = await lifecycle.reconcile(item["operation_id"]) if record else await lifecycle.begin(item["operation_id"])
        require(staged["phase"] == "staged" and await lifecycle._candidates(item["operation_id"]) == [staged["runner_id"]],
                "paused_runner_unverified")
        pending = stores[label].pending(item["operation_id"])
        require(pending and pending["runner_id"] == staged["runner_id"] and pending["group_id"] == item["group_id"]
                and pending["tenant_id"] == item["tenant_id"] and pending["version_id"] == item["operation_id"]
                and initial_current_matches(stores[label], item, stores[label].read_record()), "pending_token_unverified")
        result[label] = {"group_id": item["group_id"], "runner_id": staged["runner_id"],
                         "operation_id": item["operation_id"], "phase": "staged", "paused": True}
    return result


def idle_namespaces(config, directory):
    kubeconfig = str(directory / "kubeconfig")
    def command(args):
        result = subprocess.run(args, capture_output=True, timeout=60)
        require(result.returncode == 0, "namespace_read_failed")
        return result.stdout
    command(["aws", "eks", "update-kubeconfig", "--name", config["cluster"], "--region", config["region"], "--kubeconfig", kubeconfig])
    for item in config["groups"].values():
        result = json.loads(command(["kubectl", "--kubeconfig", kubeconfig, "--request-timeout=20s", "get", "pods",
                                    "-n", f"gitlab-runner-{item['group_id']}", "-o", "json"]))
        require(result.get("items") == [], "fixture_manager_already_present")


async def execute(config, directory, session):
    import boto3
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "gateway"))
    from src.gitlab.admin_client import GitlabAdmin

    who = identity(session, config["role_arn"])
    idle_namespaces(config, directory)
    secrets, ssm = session.client("secretsmanager"), session.client("ssm")
    verify_secret_policies(secrets, config)
    for name, expected in (("url", config["instance_url"]), ("runner-url", config["runner_url"]), ("ca-chain-secret-arn", config["ca_secret_arn"])):
        require(ssm.get_parameter(Name=f"/adp/dev/gitlab/{name}")["Parameter"]["Value"] == expected, "discovery_mismatch")
    credentials = session.client("sts").assume_role(RoleArn=config["exporter_role_arn"],
                    RoleSessionName=f"gitlab-fixture-ca-{int(os.environ['GITHUB_RUN_ID'])}", DurationSeconds=900)["Credentials"]
    exporter = boto3.Session(aws_access_key_id=credentials["AccessKeyId"], aws_secret_access_key=credentials["SecretAccessKey"],
                            aws_session_token=credentials["SessionToken"], region_name=config["region"])
    identity(exporter, config["exporter_role_arn"])
    ca = exporter.client("secretsmanager").get_secret_value(SecretId=config["ca_secret_arn"], VersionId=config["ca_version"])
    require(ca["ARN"] == config["ca_secret_arn"] and ca["VersionId"] == config["ca_version"]
            and hashlib.sha256(ca["SecretString"].encode()).hexdigest() == config["ca_sha256"], "ca_mismatch")
    ca_file = directory / "ca.pem"
    write_private(ca_file, ca["SecretString"].encode())
    token = secrets.get_secret_value(SecretId=config["admin_secret_arn"])["SecretString"]
    registrar = registrar_module()
    stores = {label: registrar.AwsRunnerStore(secrets, ssm, "dev", item["tenant_id"], item["group_id"], config["instance_url"],
                config["runner_url"], [f"adp-group-{item['group_id']}"], "not_protected") for label, item in config["groups"].items()}
    async with GitlabAdmin(config["runner_url"], token, ca_file=ca_file) as admin:
        result = await stage_pair(config, admin, stores, registrar=registrar)
    return {"groups": result, "principal_sha256": digest(who["Arn"]), "configuration_sha256": digest(config),
            "manager_activation": False, "job_admission": False, "token_promotion": False}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("validate", "stage"))
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    try:
        config = validate(json.loads(os.environ["FIXTURE_REGISTRATION_CONFIG"]), os.environ)
        if args.phase == "validate":
            return 0
        import boto3
        with tempfile.TemporaryDirectory(prefix="gitlab-fixture-registration-", dir=os.environ["RUNNER_TEMP"]) as path:
            receipt = asyncio.run(execute(config, Path(path), boto3.Session(region_name=config["region"])))
        receipt.update(source_revision=os.environ["SOURCE_REVISION"], run_id=int(os.environ["GITHUB_RUN_ID"]),
                       run_attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]))
        print("fixture_registration_verified " + json.dumps(receipt, sort_keys=True))
    except Exception as error:
        code = str(error) if type(error) is ValueError and re.fullmatch(r"fixture_registration_[a-z_]+", str(error)) else "fixture_registration_failed"
        print(code)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
