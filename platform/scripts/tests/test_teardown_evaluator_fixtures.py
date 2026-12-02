"""An imported evaluator fixture remains bound to its original state owner."""
import copy
import importlib.util
from pathlib import Path
import sys
from unittest.mock import patch

import pytest


def load(name):
    path = Path(__file__).resolve().parents[1] / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


with patch.dict(sys.modules, {"teardown": load("teardown")}):
    fixtures = load("teardown_evaluator_fixtures")

ACCOUNT = "123456789012"
TARGET = "example"


def installation(imported=True):
    setup_tags = {"ManagedBy": "evaluator-setup", "Purpose": "e2e-testing"}
    imported_tags = {"Owner": "reviewed-installation", "Environment": TARGET, "Purpose": "e2e-testing"}
    browser = "adp-example-browser-trusted-checks"
    api = "eval-regression-example-iam"
    group = "adp-example-regression-evaluator" if imported else "adp-example-evaluator"
    rows = {
        "aws_security_group.evaluator": {
            "id": "sg-00000000000000001", "arn": f"arn:aws:ec2:us-east-1:{ACCOUNT}:security-group/sg-00000000000000001",
            "name": group, "vpc_id": "vpc-00000000000000001", "tags_all": imported_tags if imported else setup_tags},
        "aws_iam_role.browser": {
            "id": browser, "name": browser, "arn": f"arn:aws:iam::{ACCOUNT}:role/{browser}",
            "unique_id": "AROAEXAMPLEBROWSER", "tags_all": setup_tags},
        "aws_iam_role_policy.browser": {
            "id": browser + ":browser-acceptance-fixtures", "role": browser, "name": "browser-acceptance-fixtures"},
    }
    if imported:
        rows.update({
            "aws_iam_role.api_fixture": {
                "id": api, "name": api, "arn": f"arn:aws:iam::{ACCOUNT}:role/{api}",
                "unique_id": "AROAEXAMPLEAPI", "tags_all": imported_tags},
            "aws_iam_role_policy.api_fixture": {
                "id": api + ":invoke-reviewed-gateway", "role": api, "name": "invoke-reviewed-gateway"},
        })
    state = {"resources": [
        {"mode": "managed", "type": address.split(".")[0], "name": address.split(".")[1],
         "instances": [{"attributes": copy.deepcopy(attrs)}]}
        for address, attrs in rows.items()
    ], "outputs": {
        "evaluator_security_group": {"value": rows["aws_security_group.evaluator"]["id"]},
        "browser_role": {"value": rows["aws_iam_role.browser"]["arn"]},
    }}
    if imported:
        state["outputs"]["api_fixture_role"] = {"value": rows["aws_iam_role.api_fixture"]["arn"]}
    plan = {"resource_changes": [
        {"address": address, "type": address.split(".")[0],
         "change": {"actions": ["delete"], "before": copy.deepcopy(attrs)}}
        for address, attrs in rows.items()
    ]}
    return state, plan


@pytest.mark.parametrize("imported,count", [(False, 3), (True, 5)])
def test_setup_and_original_imported_fixture_layouts(imported, count):
    state, plan = installation(imported)
    assert len(fixtures.validate(state, plan, ACCOUNT, TARGET)) == count


def test_original_setup_state_without_outputs_remains_supported():
    state, plan = installation(False)
    state.pop("outputs")
    assert len(fixtures.validate(state, plan, ACCOUNT, TARGET)) == 3


def test_other_state_owner_is_rejected_before_planning():
    state, _ = installation()
    state["resources"].append({"mode": "managed", "type": "aws_iam_role", "name": "operator",
                               "instances": [{"attributes": {"id": "operator"}}]})
    with pytest.raises(ValueError, match="unknown resources"):
        fixtures.fixture_owners(state, ACCOUNT, TARGET)


@pytest.mark.parametrize("output", ["evaluator_security_group", "api_fixture_role"])
def test_imported_fixture_requires_matching_original_output(output):
    state, plan = installation()
    state["outputs"][output]["value"] = "different-resource"
    with pytest.raises(ValueError, match="output identity"):
        fixtures.validate(state, plan, ACCOUNT, TARGET)


@pytest.mark.parametrize("field,value", [
    ("name", "adp-example-other-evaluator"),
    ("arn", "arn:aws:ec2:us-east-1:000000000000:security-group/sg-00000000000000001"),
    ("tags_all", {"Purpose": "e2e-testing", "Environment": "another-target", "Owner": "reviewed-installation"}),
    ("tags_all", {"Purpose": "e2e-testing", "Environment": TARGET, "Owner": "another-installation"}),
])
def test_imported_group_cannot_borrow_another_owner(field, value):
    state, plan = installation()
    state["resources"][0]["instances"][0]["attributes"][field] = value
    with pytest.raises(ValueError):
        fixtures.validate(state, plan, ACCOUNT, TARGET)


@pytest.mark.parametrize("field,value", [
    ("id", "sg-00000000000000002"), ("name", "another-name"),
    ("vpc_id", "vpc-00000000000000002"), ("tags_all", {"Purpose": "e2e-testing"}),
])
def test_refresh_cannot_change_reviewed_identity(field, value):
    state, plan = installation()
    plan["resource_changes"][0]["change"]["before"][field] = value
    with pytest.raises(ValueError, match="identity changed"):
        fixtures.validate(state, plan, ACCOUNT, TARGET)


def test_api_policy_must_belong_to_exact_recorded_role():
    state, plan = installation()
    state["resources"][-1]["instances"][0]["attributes"]["role"] = "operator"
    with pytest.raises(ValueError, match="policy owner"):
        fixtures.validate(state, plan, ACCOUNT, TARGET)


def test_unrecorded_delete_and_non_delete_actions_are_rejected():
    state, plan = installation()
    plan["resource_changes"][0]["address"] = "aws_security_group.untracked"
    with pytest.raises(ValueError, match="Unrecorded"):
        fixtures.validate(state, plan, ACCOUNT, TARGET)
    state, plan = installation()
    plan["resource_changes"][0]["change"]["actions"] = ["delete", "create"]
    with pytest.raises(fixtures.shared.TeardownError, match="Non-delete"):
        fixtures.validate(state, plan, ACCOUNT, TARGET)


def test_live_security_group_must_be_unused():
    state, plan = installation()
    rows = fixtures.validate(state, plan, ACCOUNT, TARGET)[:1]
    before = rows[0]["change"]["before"]
    group = {"OwnerId": ACCOUNT, "VpcId": before["vpc_id"], "GroupName": before["name"],
             "Tags": [{"Key": k, "Value": v} for k, v in before["tags_all"].items()]}
    with patch.object(fixtures.shared, "aws", side_effect=[{"SecurityGroups": [group]},
                      {"NetworkInterfaces": [{"NetworkInterfaceId": "eni-in-use"}]}]):
        with pytest.raises(ValueError, match="still in use"):
            fixtures.verify_live(rows, ACCOUNT)


def test_live_role_replacement_or_retagging_is_rejected():
    state, plan = installation()
    rows = fixtures.validate(state, plan, ACCOUNT, TARGET)[1:2]
    before = rows[0]["change"]["before"]
    for role, error in [
        ({"Arn": before["arn"], "RoleId": "replacement"}, "replaced"),
        ({"Arn": before["arn"], "RoleId": before["unique_id"], "Tags": []}, "ownership differs"),
    ]:
        with patch.object(fixtures.shared, "aws", return_value={"Role": role}):
            with pytest.raises(ValueError, match=error):
                fixtures.verify_live(rows, ACCOUNT)
