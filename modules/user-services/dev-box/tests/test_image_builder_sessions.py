"""Offline IAM cases for the actual builder policy and representative contexts."""

import copy
from fnmatch import fnmatchcase
import importlib.util
import json
from pathlib import Path
import sys

import pytest


ROOT = Path(__file__).resolve().parents[4]
SOURCE = ROOT / "modules/user-services/dev-box/infra/platform/main.tf"
SPEC = importlib.util.spec_from_file_location(
    "devbox_session_policy_hcl", ROOT / "modules/gateway/tests/infra/hcl_policy_render.py"
)
HCL = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = HCL
SPEC.loader.exec_module(HCL)

ACCOUNT = "111122223333"
REGION = "us-east-1"
CALLER = "AROATESTBUILDER:AWSCodeBuild-current-build"
PROJECT = "adp-example-dev-box-image"
INSTANCE = f"arn:aws:ec2:{REGION}:{ACCOUNT}:instance/i-0123456789abcdef0"
DOCUMENT = f"arn:aws:ssm:{REGION}::document/AWS-StartPortForwardingSession"
SESSION = f"arn:aws:ssm:{REGION}:{ACCOUNT}:session/arbitrary-service-generated-id"
CHECK = "ssm:SessionDocumentAccessCheck"
OWNER_TAG = "ssm:resourceTag/adp:builder-caller"
PROJECT_TAG = "ssm:resourceTag/adp:image-builder"
SESSION_OWNER_TAG = "ssm:resourceTag/aws:ssmmessages:session-id"


def render_builder_policy(values=None):
    """Reuse the repository's HCL renderer; unknown source references fail loudly."""
    bindings = {
        "var.account_id": ACCOUNT,
        "var.region": REGION,
        "var.environment": "example",
        "var.state_bucket": f"adp-terraform-state-{ACCOUNT}",
        "var.build_subnet_id": "subnet-0123456789abcdef0",
        "var.image_builder_enabled": True,
        "aws_cloudwatch_log_group.image_builder[0].arn": f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:/aws/codebuild/{PROJECT}",
        "aws_security_group.image_builder[0].id": "sg-0123456789abcdef0",
        "aws_iam_instance_profile.image_builder_instance[0].arn": f"arn:aws:iam::{ACCOUNT}:instance-profile/example-build",
        "aws_iam_role.image_builder_instance[0].arn": f"arn:aws:iam::{ACCOUNT}:role/example-build",
        "aws_kms_key.workspace.arn": f"arn:aws:kms:{REGION}:{ACCOUNT}:key/00000000-0000-0000-0000-000000000000",
    }
    bindings.update(values or {})
    policies = HCL.render_role_policies(
        [SOURCE], HCL.Scope(bindings, local_files=[SOURCE]),
        role_matches=lambda role: role == "aws_iam_role.image_builder[0].id",
    )
    assert len(policies) == 1
    return policies[0].document


@pytest.fixture
def statements():
    policy = render_builder_policy()
    rows = [row for row in policy["Statement"] if any(
        action.startswith(("ssm:", "ssmmessages:")) for action in row["Action"]
    )]
    assert all("*" not in action for row in rows for action in row["Action"])
    return rows


def allowed(statements, action, resource, context):
    """Evaluate only the Allow/condition subset used by these policy statements.

    Each StartSession resource is evaluated with its own explicitly supplied
    context. This is not an IAM service simulator or a context-key oracle.
    """
    for row in statements:
        assert row["Effect"] == "Allow" and "NotAction" not in row and "NotResource" not in row
        resources = row["Resource"] if isinstance(row["Resource"], list) else [row["Resource"]]
        if action not in row["Action"] or not any(fnmatchcase(resource, value) for value in resources):
            continue
        matched = True
        for operator, conditions in row.get("Condition", {}).items():
            assert operator in ("StringEquals", "StringEqualsIfExists", "StringLike", "Null", "Bool", "BoolIfExists")
            for key, value in conditions.items():
                if operator == "Null":
                    matched &= (key not in context) == (value == "true")
                    continue
                if key not in context:
                    matched &= operator.endswith("IfExists")
                    continue
                if value == "${aws:userid}":
                    value = context.get("aws:userid")
                values = value if isinstance(value, list) else [value]
                matched &= any(fnmatchcase(context[key], item) if operator == "StringLike"
                               else context[key] == item for item in values)
        if matched:
            return True
    return False


def start_allowed(statements, check=None, *, instance=INSTANCE, document=DOCUMENT, tags=None):
    instance_context = {"aws:userid": CALLER, OWNER_TAG: CALLER, PROJECT_TAG: PROJECT}
    if tags is not None:
        instance_context = {"aws:userid": CALLER, **tags}
    document_context = {"aws:userid": CALLER}
    if check is not None:
        instance_context[CHECK] = document_context[CHECK] = check
    return allowed(statements, "ssm:StartSession", instance, instance_context) and allowed(
        statements, "ssm:StartSession", document, document_context
    )


@pytest.mark.parametrize("check,expected", [(None, True), ("true", True), ("false", False)])
def test_explicit_forwarding_document_with_optional_check_context(statements, check, expected):
    assert start_allowed(statements, check) is expected


def test_plain_bool_regression_rejects_absent_document_check(statements):
    legacy = copy.deepcopy(statements)
    instance = next(row for row in legacy if row["Sid"] == "SessionManagerBuilder")
    instance["Condition"]["Bool"] = instance["Condition"].pop("BoolIfExists")
    assert start_allowed(statements)
    assert not start_allowed(legacy)


@pytest.mark.parametrize("check", [None, "true"])
@pytest.mark.parametrize("tags", [
    {},
    {OWNER_TAG: CALLER},
    {PROJECT_TAG: PROJECT},
    {OWNER_TAG: "AROATESTBUILDER:AWSCodeBuild-other-build", PROJECT_TAG: PROJECT},
    {OWNER_TAG: CALLER, PROJECT_TAG: "adp-other-dev-box-image"},
    # EC2's namespace alone must not satisfy the service-native SSM conditions.
    {"aws:ResourceTag/adp:builder-caller": CALLER, "aws:ResourceTag/adp:image-builder": PROJECT},
])
def test_instance_requires_both_matching_service_ownership_tags(statements, check, tags):
    assert not start_allowed(statements, check, tags=tags)


@pytest.mark.parametrize("document", [
    f"arn:aws:ssm:{REGION}::document/AWS-StartSSHSession",
    f"arn:aws:ssm:{REGION}::document/AWS-StartPortForwardingSessionToRemoteHost",
    f"arn:aws:ssm:{REGION}:{ACCOUNT}:document/SSM-SessionManagerRunShell",
    f"arn:aws:ssm:{REGION}:{ACCOUNT}:document/AWS-StartPortForwardingSession",
    "arn:aws:ssm:us-west-2::document/AWS-StartPortForwardingSession",
])
def test_other_document_and_default_shell_have_no_allow(statements, document):
    assert not start_allowed(statements, document=document)


@pytest.mark.parametrize("instance", [
    INSTANCE.replace(ACCOUNT, "444455556666"),
    INSTANCE.replace(REGION, "us-west-2"),
])
def test_owned_tags_do_not_cross_account_or_region(statements, instance):
    assert not start_allowed(statements, instance=instance)


@pytest.mark.parametrize("action", ["ssm:ResumeSession", "ssm:TerminateSession", "ssmmessages:OpenDataChannel"])
@pytest.mark.parametrize("owner,expected", [(CALLER, True), ("AROATESTBUILDER:AWSCodeBuild-other-build", False), (None, False)])
def test_session_lifecycle_remains_bound_to_exact_sts_caller(statements, action, owner, expected):
    context = {"aws:userid": CALLER}
    if owner is not None:
        context[SESSION_OWNER_TAG] = owner
    assert allowed(statements, action, SESSION, context) is expected
    assert not allowed(statements, action, SESSION.replace(ACCOUNT, "444455556666"), context)
    assert not allowed(statements, action, SESSION.replace(REGION, "us-west-2"), context)


def test_document_check_applies_to_every_start_allow_and_ownership_is_not_optional(statements):
    start = [row for row in statements if "ssm:StartSession" in row["Action"]]
    assert {row["Sid"] for row in start} == {"SessionManagerBuilder", "SessionManagerForwardingDocument"}
    for row in start:
        assert row["Condition"]["BoolIfExists"] == {CHECK: "true"}
    target = next(row for row in start if row["Sid"] == "SessionManagerBuilder")
    assert target["Condition"]["StringEquals"] == {OWNER_TAG: "${aws:userid}", PROJECT_TAG: PROJECT}


@pytest.fixture
def image_statements():
    return [row for row in render_builder_policy()["Statement"]
            if "ec2:ModifyImageAttribute" in row["Action"]]


@pytest.fixture
def description_request():
    # Sanitized shape of a decoded EC2 authorization context: the typed value
    # and normalized selector coexist even though Packer sends Description.Value.
    return json.loads((Path(__file__).parent / "fixtures/image-description-auth-context.json").read_text())


def image_allowed(statements, request):
    return allowed(statements, request["action"], request["resource"], request["context"])


def test_decoded_description_context_regression(image_statements, description_request):
    assert image_allowed(image_statements, description_request)
    legacy = copy.deepcopy(image_statements)
    for row in legacy:
        row["Condition"].pop("StringEqualsIfExists")
        row["Condition"]["Null"]["ec2:Attribute"] = "true"
    assert not image_allowed(legacy, description_request)


@pytest.mark.parametrize("field,value", [
    ("Description", "Clean Dev Box Linux base, source " + "a" * 40),
    ("Description", "Pinned Crew profile on approved private Dev Box base"),
    ("ImdsSupport", "v2.0"),
])
@pytest.mark.parametrize("selector_present", [False, True])
def test_typed_image_fields_allow_matching_or_absent_selector(
    image_statements, description_request, field, value, selector_present
):
    context = description_request["context"]
    context.pop("ec2:Attribute/Description")
    context[f"ec2:Attribute/{field}"] = value
    if selector_present:
        context["ec2:Attribute"] = field
    else:
        context.pop("ec2:Attribute")
    assert image_allowed(image_statements, description_request)


@pytest.mark.parametrize("selector", ["ImdsSupport", "LaunchPermission", "ProductCodes", "description"])
def test_description_rejects_wrong_or_unsupported_selector(image_statements, description_request, selector):
    description_request["context"]["ec2:Attribute"] = selector
    assert not image_allowed(image_statements, description_request)


@pytest.mark.parametrize("field,value,selector", [
    ("Description", "arbitrary description", "Description"),
    ("Description", "Clean Dev Box Linux base, source " + "a" * 39, "Description"),
    ("Description", "Clean Dev Box Linux base, source " + "a" * 41, "Description"),
    ("ImdsSupport", "v1.0", "ImdsSupport"),
    ("ImdsSupport", "v2.0", "Description"),
])
def test_wrong_image_value_or_selector_has_no_allow(
    image_statements, description_request, field, value, selector
):
    context = description_request["context"]
    context.pop("ec2:Attribute/Description")
    context[f"ec2:Attribute/{field}"] = value
    context["ec2:Attribute"] = selector
    assert not image_allowed(image_statements, description_request)


@pytest.mark.parametrize("selector", [None, "Description", "ImdsSupport", "LaunchPermission", "ProductCodes"])
def test_selector_alone_never_grants_image_mutation(image_statements, description_request, selector):
    context = description_request["context"]
    context.pop("ec2:Attribute/Description")
    if selector is None:
        context.pop("ec2:Attribute")
    else:
        context["ec2:Attribute"] = selector
    assert not image_allowed(image_statements, description_request)


@pytest.mark.parametrize("selector", [None, "Description", "ImdsSupport"])
def test_mixed_typed_image_fields_have_no_allow(image_statements, description_request, selector):
    context = description_request["context"]
    context["ec2:Attribute/ImdsSupport"] = "v2.0"
    if selector is None:
        context.pop("ec2:Attribute")
    else:
        context["ec2:Attribute"] = selector
    assert not image_allowed(image_statements, description_request)


@pytest.mark.parametrize("key,value", [
    ("aws:ResourceTag/adp:builder-caller", None),
    ("aws:ResourceTag/adp:builder-caller", "AROATESTBUILDER:AWSCodeBuild-other-build"),
    ("aws:ResourceTag/adp:image-builder", None),
    ("aws:ResourceTag/adp:image-builder", "adp-other-dev-box-image"),
])
def test_image_attribute_requires_both_owned_tags(image_statements, description_request, key, value):
    if value is None:
        description_request["context"].pop(key)
    else:
        description_request["context"][key] = value
    assert not image_allowed(image_statements, description_request)


def test_image_attribute_stays_in_its_region(image_statements, description_request):
    description_request["resource"] = description_request["resource"].replace(REGION, "us-west-2")
    assert not image_allowed(image_statements, description_request)
