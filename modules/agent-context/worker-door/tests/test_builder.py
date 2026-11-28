"""Run the canonical builder plan and immutable image publication contract."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[4]
SPEC = importlib.util.spec_from_file_location("worker_door_builder", ROOT / "modules/agent-context/scripts/prepare-worker-door-build.py")
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)
ACCOUNT, REGION, ENVIRONMENT = "123456789012", "us-east-1", "test"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/adp-test-codebuild-agent-context-context-mcp"
REPO = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/adp-test-agent-context-context-mcp"


def contract(plan):
    return module.plan_contract(plan, account=ACCOUNT, region=REGION, environment=ENVIRONMENT, role_arn=ROLE)


@pytest.fixture(scope="module")
def plans(tmp_path_factory):
    root = tmp_path_factory.mktemp("worker-door-builder-plan") / "terraform"
    shutil.copytree(module.INFRA, root, ignore=shutil.ignore_patterns(".terraform"))
    result = subprocess.run(["terraform", "init", "-backend=false", "-input=false", "-no-color"], cwd=root,
                            capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stdout + result.stderr
    result = subprocess.run(["terraform", "test", "-filter=tests/worker_door_builder.tftest.hcl", "-json", "-verbose", "-no-color"],
                            cwd=root, capture_output=True, text=True, timeout=180)
    events = [json.loads(line) for line in result.stdout.splitlines()]
    if result.returncode:
        pytest.fail(result.stderr + "\n".join(json.dumps(event) for event in events if event.get("@level") == "error"))
    # Provider schemas are large and irrelevant to the saved-plan contract.
    return [{**{key: value for key, value in event["test_plan"].items() if key != "provider_schemas"}, "errored": False}
            for event in events if event.get("type") == "test_plan"]


def test_actual_full_root_selected_plan_has_only_original_three_resources(plans):
    assert contract(plans[0]) == {"iam_resources": [], "target": "module.images_build", "unselected_unknown_checks": [], "pass_role": [
        {"action": "iam:PassRole", "resource": ROLE, "service": "codebuild.amazonaws.com"}]}


def test_named_target_records_only_known_unselected_unknown_variable_checks(plans):
    plan = copy.deepcopy(plans[0])
    # Terraform 1.14.6's real retained-builder preview: two passing selected
    # checks and four unexpanded unknowns, including the root parser variable.
    # Keep the native address/instances shape instead of a to_display-only mock.
    plan["checks"] = json.loads((Path(__file__).parent / "fixtures/builder-target-checks.json").read_text())
    plan["complete"] = False
    assert contract(plan)["unselected_unknown_checks"] == [
        "module.product_context_storage.var.alias_prefix",
        "module.product_context_storage.var.managed_product_keys",
        "module.product_context_storage.var.upload_origins",
        "var.product_parser_nodes",
    ]


@pytest.mark.parametrize("address,status", [("module.images_build.var.image_names", "unknown"),
    ("module.images_build.var.codebuild_service_role_arns", "unknown"), ("var.image_names", "unknown"),
    ("module.images_build.var.image_names", "fail"), ("module.other.var.future_dependency", "unknown"),
    ("module.product_context_storage.var.alias_prefix", "fail"), ("var.product_parser_nodes", "fail"),
    ("var.future_parser_setting", "unknown")])
def test_unexpected_or_failed_plan_checks_still_block(plans, address, status):
    plan = copy.deepcopy(plans[0])
    plan["checks"] = [{"address": {"to_display": address}, "status": status}]
    with pytest.raises(module.common.InstallError, match="check"):
        contract(plan)


@pytest.mark.parametrize("defect", ["kind", "name", "module", "display", "instances", "selected_instance"])
def test_target_unknown_exception_requires_native_pruned_check_shape(plans, defect):
    plan = copy.deepcopy(plans[0])
    checks = json.loads((Path(__file__).parent / "fixtures/builder-target-checks.json").read_text())
    parser = next(row for row in checks if row["address"]["to_display"] == "var.product_parser_nodes")
    if defect == "kind":
        parser["address"]["kind"] = "resource"
    elif defect == "name":
        parser["address"]["name"] = "image_names"
    elif defect == "module":
        parser["address"]["module"] = "module.images_build"
    elif defect == "display":
        parser["address"]["to_display"] = "module.images_build.var.product_parser_nodes"
    elif defect == "instances":
        parser["instances"] = [{"address": {"to_display": "var.product_parser_nodes"}, "status": "unknown"}]
    else:
        checks[0]["instances"][0]["status"] = "unknown"
    plan["checks"] = checks
    with pytest.raises(module.common.InstallError, match="check"):
        contract(plan)


@pytest.mark.parametrize("consumer", ["kubernetes_manifest.product_parser_nodeclass[0]",
    "kubernetes_manifest.product_parser_nodepool[0]", "module.product_context_storage[0].aws_iam_role.product_session"])
def test_pruned_checks_do_not_admit_their_unselected_consumers(plans, consumer):
    plan = copy.deepcopy(plans[0])
    plan["checks"] = json.loads((Path(__file__).parent / "fixtures/builder-target-checks.json").read_text())
    plan["resource_changes"].append({"address": consumer, "mode": "managed", "change": {"actions": ["no-op"]}})
    with pytest.raises(module.common.InstallError, match="exact original module addresses"):
        contract(plan)


@pytest.mark.parametrize("instances", [None, {}, False, 0, ""])
@pytest.mark.parametrize("check_index", [0, -1])
def test_falsey_nonlist_instances_cannot_hide_selected_or_pruned_checks(plans, instances, check_index):
    plan = copy.deepcopy(plans[0])
    checks = json.loads((Path(__file__).parent / "fixtures/builder-target-checks.json").read_text())
    checks[check_index]["instances"] = instances
    plan["checks"] = checks
    with pytest.raises(module.common.InstallError, match="malformed check instances"):
        contract(plan)


def test_default_keeps_all_five_original_builders(plans):
    addresses = {row["address"] for row in plans[1]["resource_changes"] if row.get("mode", "managed") == "managed"}
    assert addresses == {
        f'module.images_build.{kind}.agent_context_images["{name}"]'
        for kind in ("aws_ecr_repository", "aws_ecr_lifecycle_policy", "aws_codebuild_project")
        for name in ("ingestion", "codegraph-context", "litellm-proxy", "deepwiki", "context-mcp")}


@pytest.mark.parametrize("defect", ["extra", "missing", "delete", "replace", "role", "source", "buildspec", "mutable",
                                   "force_delete", "retention", "compute", "logs", "repository", "deferred", "errored"])
def test_actual_builder_plan_refuses_scope_escape_or_unreviewed_settings(plans, defect):
    plan = copy.deepcopy(plans[0])
    rows = {row["type"]: row for row in plan["resource_changes"] if row.get("mode", "managed") == "managed"}
    project = rows["aws_codebuild_project"]["change"]
    repository = rows["aws_ecr_repository"]["change"]["after"]
    if defect == "extra":
        plan["resource_changes"].append({"address": "aws_iam_role.unreviewed"})
    elif defect == "missing":
        plan["resource_changes"] = [row for row in plan["resource_changes"] if row != rows["aws_ecr_repository"]]
    elif defect in {"delete", "replace"}:
        project["actions"] = ["delete"] if defect == "delete" else ["delete", "create"]
    elif defect == "role":
        project["after"]["service_role"] = ROLE + "-foreign"
    elif defect == "source":
        project["after"]["source"][0]["location"] = "foreign/source.zip"
    elif defect == "buildspec":
        project["after"]["source"][0]["buildspec"] = "unreviewed.yml"
    elif defect == "mutable":
        repository["image_tag_mutability"] = "MUTABLE"
    elif defect == "force_delete":
        repository["force_delete"] = True
    elif defect == "retention":
        rows["aws_ecr_lifecycle_policy"]["change"]["after"]["policy"] = '{"rules":[]}'
    elif defect == "compute":
        project["after"]["environment"][0]["compute_type"] = "BUILD_GENERAL1_LARGE"
    elif defect == "logs":
        project["after"]["logs_config"][0]["cloudwatch_logs"][0]["group_name"] = "foreign"
    elif defect == "repository":
        next(value for value in project["after"]["environment"][0]["environment_variable"] if value["name"] == "ECR_REPO")["value"] = "foreign"
    elif defect == "deferred":
        plan["deferred_changes"] = [{}]
    else:
        plan["errored"] = True
    with pytest.raises(module.common.InstallError):
        contract(plan)


def builder_state(plan):
    return {"resources": [{"module": "module.images_build", "mode": "managed", "type": row["type"], "name": "agent_context_images",
                           "instances": [{"index_key": "context-mcp", "attributes": row["change"]["after"]}]}
                          for row in plan["resource_changes"] if row.get("mode", "managed") == "managed"]}


def test_door_accepts_exact_original_builder_state_and_refuses_full_runtime(plans):
    state = builder_state(plans[0])
    assert set(module.door.build.resources(state)) == module.build.ADDRESSES
    state["resources"].append({"module": "module.iam", "type": "aws_iam_role", "name": "runtime", "instances": [{"attributes": {}}]})
    with pytest.raises(ValueError, match="outside"):
        module.door.build.resources(state)


def test_unowned_image_repository_is_not_adopted():
    runtime = object.__new__(module.Installer)
    runtime.args = SimpleNamespace(env="test")
    runtime.owned = {}
    runtime.client = lambda _: SimpleNamespace(describe_repositories=lambda **kw: {"repositories": [{"repositoryArn": REPO}]})
    with pytest.raises(module.common.InstallError, match="outside its original state"):
        runtime.verify_ownership()


def test_sdk_ignores_environment_or_profile_endpoint_substitution():
    calls = []
    runtime = object.__new__(module.Installer)
    runtime.session = SimpleNamespace(client=lambda name, **kw: calls.append((name, kw)))
    runtime.client("sts")
    assert calls[0][0] == "sts"
    assert calls[0][1]["config"].ignore_configured_endpoint_urls is True


@pytest.fixture
def publication(tmp_path):
    """Execute actual buildspec commands with an immutable-registry Docker double."""
    commands = yaml.safe_load((ROOT / "codebuild/bs-agent-context-image.yml").read_text())["phases"]
    script = "set -euo pipefail\n" + "\n".join(command for phase in commands.values() for command in phase["commands"])
    script_path = tmp_path / "build.sh"
    script_path.write_text(script)
    for path in ("libs/python/adp-common", "modules/gateway/security/stdlib", "modules/agent-context/images/context-mcp",
                 "modules/agent-context/door", "modules/agent-context/alembic", "modules/agent-context/personal_context"):
        directory = tmp_path / path
        directory.mkdir(parents=True)
        (directory / "fixture.txt").write_text(path)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text('''#!/usr/bin/env python3
import json, os, pathlib, sys
path = pathlib.Path(os.environ["DOCKER_EVENTS"])
events = json.loads(path.read_text()) if path.exists() else []
operation = sys.argv[1:]
if operation[0] == "push" and operation in events:
    sys.exit("immutable tag already exists")
if operation[0] == "login":
    sys.stdin.read()
events.append(operation)
path.write_text(json.dumps(events))
''')
    docker.chmod(0o755)
    aws = bin_dir / "aws"
    aws.write_text("#!/bin/sh\nprintf 'fixture-password'\n")
    aws.chmod(0o755)
    env = {**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "AWS_REGION": REGION,
           "ECR_REPO": REPO, "BUILD_DIR": "modules/agent-context/images/context-mcp", "DOCKER_EVENTS": str(tmp_path / "events.json")}
    env.pop("IMAGE_TAG", None)
    env.pop("ADP_SOURCE_SHA", None)
    def run(**overrides):
        result = subprocess.run(["bash", str(script_path)], cwd=tmp_path, env={**env, **overrides},
                                capture_output=True, text=True, timeout=15)
        events_path = tmp_path / "events.json"
        return result, json.loads(events_path.read_text()) if events_path.exists() else []
    return run


def test_two_successive_release_sources_publish_to_immutable_repository(publication):
    for source in ("a" * 40, "b" * 40):
        result, events = publication(ADP_SOURCE_SHA=source, IMAGE_TAG=source)
        assert result.returncode == 0, result.stdout + result.stderr
    assert [event for event in events if event[0] == "push"] == [["push", REPO + ":" + source] for source in ("a" * 40, "b" * 40)]
    assert all("latest" not in value for event in events for value in event)


@pytest.mark.parametrize("overrides", [{}, {"ADP_SOURCE_SHA": "abc123"}, {"ADP_SOURCE_SHA": "A" * 40},
    {"ADP_SOURCE_SHA": "a" * 40, "IMAGE_TAG": "latest"}, {"ADP_SOURCE_SHA": "a" * 40, "IMAGE_TAG": "b" * 40}])
def test_unbound_image_publication_fails_before_login_or_build(publication, overrides):
    result, events = publication(**overrides)
    assert result.returncode != 0
    assert events == []
