import copy
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import qualification_scope as scope


def config():
    return {
        "run_id": "4ed14edc-f4c3-4e42-b0e7-bc61466ab27f", "account_id": "123456789012",
        "region": "us-east-1", "parent_group_id": "41", "group_ids": ["42", "43"],
        "role_arn": "arn:aws:iam::123456789012:role/adp-dev-gitlab-runners-reconciler-q-4ed14edcf4c34e42",
        "asg_arns": {id: f"arn:aws:autoscaling:us-east-1:123456789012:autoScalingGroup:00000000-0000-4000-8000-000000000000:autoScalingGroupName/adp-dev-gitlab-job-{id}" for id in ("42", "43")},
    }


def validate(value):
    return scope.validate(value, "123456789012", "us-east-1", "40")


@pytest.mark.parametrize("field,value", [
    ("run_id", "main"),
    ("account_id", "987654321098"), ("region", "us-west-2"),
    ("role_arn", "arn:aws:iam::123456789012:role/adp-dev-gitlab-runners-reconciler"),
    ("role_arn", "arn:aws:iam::123456789012:role/admin"),
    ("group_ids", ["40", "42"]), ("group_ids", ["41", "42"]),
    ("group_ids", ["42", "42"]), ("group_ids", ["042", "43"]),
    ("group_ids", ["42\ngroup_ids=40", "43"]), ("group_ids", ["42", "43", "44"]),
    ("parent_group_id", "0"),
])
def test_configuration_cannot_select_product_parent_other_role_or_output_injection(field, value):
    candidate = config()
    candidate[field] = value
    with pytest.raises(ValueError):
        validate(candidate)


def live():
    c = validate(config())
    identity = {"Account": c["account_id"], "Arn": f"arn:aws:sts::{c['account_id']}:assumed-role/{c['role_arn'].split('/')[-1]}/test"}
    groups = [{
        "AutoScalingGroupName": f"adp-dev-gitlab-job-{id}",
        "AutoScalingGroupARN": c["asg_arns"][id],
        "Tags": [{"Key": k, "Value": v} for k, v in {
            "GroupId": id, "Component": "gitlab-job", "Environment": "dev"}.items()],
    } for id in c["group_ids"]]
    return c, identity, groups


def test_live_identity_and_exact_bindings_must_match_both_asgs():
    c, identity, groups = live()
    scope.verify_live(c, identity, groups)
    mutations = []
    wrong = copy.deepcopy(groups)
    wrong[1]["AutoScalingGroupARN"] = wrong[1]["AutoScalingGroupARN"].replace("000000000000", "000000000001")
    mutations.append((identity, wrong))
    wrong = copy.deepcopy(groups)
    wrong[1]["AutoScalingGroupARN"] = wrong[1]["AutoScalingGroupARN"].replace("123456789012", "987654321098")
    mutations.append((identity, wrong))
    mutations.extend([(identity, groups[:1]), (identity, [groups[0], groups[0]]),
                      ({**identity, "Arn": identity["Arn"].replace("-q-4ed14edcf4c34e42", "")}, groups)])
    for who, rows in mutations:
        with pytest.raises(ValueError):
            scope.verify_live(c, who, rows)


def test_absent_optional_config_skips_auth_and_invalid_input_prints_no_payload(tmp_path):
    output = tmp_path / "outputs"
    env = {**os.environ, "QUALIFICATION_CONFIG": "", "GITHUB_OUTPUT": str(output)}
    command = [sys.executable, str(SCRIPTS / "qualification_scope.py"), "bind"]
    result = subprocess.run(command, env=env, capture_output=True, text=True)
    assert result.returncode == 0 and output.read_text() == "enabled=false\n"
    env.update(QUALIFICATION_CONFIG='{"secret":"never-print-this-value"}')
    result = subprocess.run(command, env=env, capture_output=True, text=True)
    assert result.returncode == 1 and result.stdout.strip() == "qualification_reconciliation_scope_invalid"
    assert "never-print-this-value" not in result.stdout + result.stderr


def test_protected_scope_then_real_provider_read_precede_cleanup():
    repo = Path(__file__).resolve().parents[5]
    doc = yaml.load((repo / ".github/workflows/gitlab-runners-reconcile.yml").read_text(), Loader=yaml.BaseLoader)
    job = doc["jobs"]["qualification-orphan-cleanup"]
    assert job["environment"] == "adp-deploy-dev"
    assert job["env"]["QUALIFICATION_CONFIG"] == "${{ vars.GITLAB_RUNNERS_QUALIFICATION_RECONCILE_JSON }}"
    steps = job["steps"]
    auth = next(i for i, s in enumerate(steps) if s.get("uses", "").startswith("aws-actions/"))
    assert "qualification_scope.py bind" in steps[auth - 1]["run"]
    assert "qualification_scope.py verify" in steps[auth + 1]["run"]
    assert "reconcile_instances.py" in steps[auth + 2]["run"]
    assert all(step["if"] == "steps.scope.outputs.enabled == 'true'" for step in steps[auth:])
    assert steps[auth]["with"]["role-to-assume"] == "${{ steps.scope.outputs.role_arn }}"
