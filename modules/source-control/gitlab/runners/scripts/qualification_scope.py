"""Bind optional scheduled fixture cleanup to its protected run and live ASGs."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess

from deployment_guard import check_identity
from reconcile_scope import group_ids


def require(condition):
    if not condition:
        raise ValueError("qualification_reconciliation_scope_invalid")


def validate(config, account, region, product_groups):
    require(isinstance(config, dict) and set(config) == {
        "run_id", "account_id", "region", "role_arn", "parent_group_id", "group_ids", "asg_arns"})
    run_id = config["run_id"]
    require(isinstance(run_id, str) and re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", run_id))
    require(re.fullmatch(r"[0-9]{12}", account) and re.fullmatch(r"[a-z]{2}(-[a-z]+)+-[0-9]+", region)
            and config["account_id"] == account and config["region"] == region)
    require(config["role_arn"] == f"arn:aws:iam::{account}:role/adp-dev-gitlab-runners-reconciler-q-{run_id.replace('-', '')[:16]}")
    parent = config["parent_group_id"]
    require(isinstance(parent, str) and re.fullmatch(r"[1-9][0-9]*", parent))
    groups = config["group_ids"]
    require(isinstance(groups, list) and len(groups) == 2 and all(isinstance(g, str) for g in groups))
    group_ids(",".join(groups))
    protected = set(group_ids(product_groups).split(",")) | {parent}
    require(not set(groups) & protected)
    require(isinstance(config["asg_arns"], dict) and set(config["asg_arns"]) == set(groups))
    for id, arn in config["asg_arns"].items():
        require(isinstance(arn, str) and re.fullmatch(
            rf"arn:aws:autoscaling:{re.escape(region)}:{account}:autoScalingGroup:[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}:autoScalingGroupName/adp-dev-gitlab-job-{id}", arn))
    return config


def verify_live(config, identity, groups):
    check_identity(identity, config["role_arn"])
    require(isinstance(groups, list) and len(groups) == 2)
    expected = {f"adp-dev-gitlab-job-{id}": id for id in config["group_ids"]}
    require({row["AutoScalingGroupName"] for row in groups} == set(expected))
    for row in groups:
        group_id = expected[row["AutoScalingGroupName"]]
        tags = {tag["Key"]: tag["Value"] for tag in row["Tags"]}
        require(len(tags) == len(row["Tags"]) and all(tags.get(k) == v for k, v in {
            "GroupId": group_id,
            "Component": "gitlab-job", "Environment": "dev"}.items()))
        require(row["AutoScalingGroupARN"] == config["asg_arns"][group_id])


def aws(service, operation, region, **kwargs):
    result = subprocess.run(["aws", service, operation, "--region", region,
                             "--cli-input-json", json.dumps(kwargs), "--output", "json"],
                            capture_output=True, timeout=60, check=True)
    return json.loads(result.stdout)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("bind", "verify"))
    args = parser.parse_args()
    try:
        raw = os.environ.get("QUALIFICATION_CONFIG", "")
        if not raw:
            require(args.phase == "bind")
            with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
                output.write("enabled=false\n")
            return 0
        config = validate(json.loads(raw), os.environ["EXPECTED_ACCOUNT"], os.environ["AWS_REGION"], os.environ["PRODUCT_GROUP_IDS"])
        confirm = os.environ.get("CONFIRM_ACCOUNT", "")
        require(not confirm or confirm == config["account_id"])
        if args.phase == "bind":
            with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
                output.write(f"enabled=true\nrole_arn={config['role_arn']}\ngroup_ids={','.join(config['group_ids'])}\n")
        else:
            identity = aws("sts", "get-caller-identity", config["region"])
            groups = aws("autoscaling", "describe-auto-scaling-groups", config["region"],
                         AutoScalingGroupNames=[f"adp-dev-gitlab-job-{id}" for id in config["group_ids"]])["AutoScalingGroups"]
            verify_live(config, identity, groups)
    except Exception:
        # Configurations and provider errors remain private.
        print("qualification_reconciliation_scope_invalid")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
