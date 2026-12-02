"""Exercise the shared checker with directly authored (AI-DLC) proposals."""

from copy import deepcopy
from pathlib import Path
import runpy

import pytest

CHECK = runpy.run_path(str(Path(__file__).resolve().parents[2] / "_shared/check_proposal.py"))["check"]
BUILD = "example/epic-1/w1/build"
DEPLOY = "example/epic-1/w2/deploy"


@pytest.fixture
def proposal():
    common = {"kind": "story", "repository_identity": "example/code", "provider_repository_id": 1,
              "repository_connection": {"provider": "github", "installation_id": 2}}
    return {
        "product_id": "example-product", "edges": [],
        "proposed_execution_policy": {"repository_ids": ["example/code"], "environment_connection_ids": ["example-connection"],
                                      "allowed_actions": ["develop", "merge", "operate"], "evaluation_acceptance": {}},
        "nodes": [
            {**deepcopy(common), "address": BUILD, "title": "Build", "evidence_expectations": ["verified-merge"]},
            {**deepcopy(common), "address": DEPLOY, "title": "Deploy",
             "executor": {"schema_version": 1, "kind": "agent", "role": "operate", "persona": "operations"},
             "evidence_expectations": ["runtime_verified:service"],
             "required_inputs": [{"name": "build", "source": f"node:{BUILD}"},
                                 {"name": "environment", "source": "environment_connection:example-connection"},
                                 {"name": "workflow", "source": "deployment_workflow:deploy.yml"}],
             "operational_release_binding": {
                 "repository": "example/code", "target": "example-target", "component": "service",
                 "default_branch": "main", "workflows": ["deploy.yml"],
                 "predecessors": [{"address": BUILD, "receipt_kind": "verified_merge"}], "build_prerequisites": [BUILD],
             }},
        ],
    }


def test_future_receipt_is_valid_without_live_artifact_or_explicit_edge(proposal):
    CHECK(proposal)


@pytest.mark.parametrize("field", ["target", "repository", "component", "default_branch", "workflows", "predecessors", "build_prerequisites"])
def test_incomplete_release_binding_names_affected_node(proposal, field):
    del proposal["nodes"][1]["operational_release_binding"][field]
    with pytest.raises(ValueError, match=DEPLOY):
        CHECK(proposal)


@pytest.mark.parametrize("mutation,message", [
    ("empty_inputs", "required_inputs"), ("wrong_executor", "operate story"),
    ("wrong_persona", "operations persona"), ("no_authority", "allowed_actions"),
    ("wrong_workflow", "workflows"), ("many_workflows", "exactly one deployment_workflow"),
    ("wrong_component", "component"), ("missing_environment", "environment connection input"),
    ("policy_scope", "outside the proposed policy"), ("unknown_producer", "does not exist"),
    ("wrong_producer", "verified merge"), ("cycle", "cycle"), ("self_dependency", "cycle"),
    ("duplicate_name", "distinct nonblank"), ("mixed_pins", "mixed with literal"),
    ("unsupported_input", "unsupported source"), ("code_only", "code_only"),
    ("no_binding_or_pins", "release binding or"),
])
def test_authoring_rejects_known_stall_causes(proposal, mutation, message):
    node = proposal["nodes"][1]
    binding = node["operational_release_binding"]
    if mutation == "empty_inputs":
        node["required_inputs"] = []
    elif mutation == "wrong_executor":
        node.pop("executor")
    elif mutation == "wrong_persona":
        node["executor"]["persona"] = "agent-codex-developer"
    elif mutation == "no_authority":
        proposal["proposed_execution_policy"]["allowed_actions"] = ["deploy"]
    elif mutation == "wrong_workflow":
        binding["workflows"] = ["other.yml"]
    elif mutation == "many_workflows":
        node["required_inputs"].append({"name": "other", "source": "deployment_workflow:other.yml"})
        binding["workflows"].append("other.yml")
    elif mutation == "wrong_component":
        binding["component"] = "other"
    elif mutation == "missing_environment":
        node["required_inputs"].pop(1)
    elif mutation == "policy_scope":
        proposal["proposed_execution_policy"]["environment_connection_ids"] = []
    elif mutation == "unknown_producer":
        node["required_inputs"][0]["source"] = "node:missing"
    elif mutation == "wrong_producer":
        proposal["nodes"][0]["kind"] = "gate"
    elif mutation == "cycle":
        proposal["edges"] = [{"from_address": DEPLOY, "to_address": BUILD}]
    elif mutation == "self_dependency":
        node["required_inputs"].append({"name": "self", "source": f"node:{DEPLOY}"})
    elif mutation == "duplicate_name":
        node["required_inputs"][1]["name"] = "build"
    elif mutation == "mixed_pins":
        node["required_inputs"].append({"name": "source", "source": "deployment_source_revision:" + "a" * 40})
    elif mutation == "unsupported_input":
        node["required_inputs"].append({"name": "secret", "source": "secret:example"})
    elif mutation == "code_only":
        node["delivery_mode"] = "code_only"
    else:
        node.pop("operational_release_binding")
    with pytest.raises(ValueError, match=message):
        CHECK(proposal)


def test_literal_pins_supported_for_already_existing_artifacts(proposal):
    node = proposal["nodes"][1]
    node.pop("operational_release_binding")
    node["required_inputs"] += [
        {"name": "source", "source": "deployment_source_revision:" + "a" * 40},
        {"name": "definition", "source": "deployment_definition_revision:" + "b" * 40},
        {"name": "branch", "source": "deployment_branch:main"},
    ]
    CHECK(proposal)
    node["required_inputs"].append({"name": "second-source", "source": "deployment_source_revision:" + "c" * 40})
    with pytest.raises(ValueError, match="exactly one deployment_source_revision"):
        CHECK(proposal)


def test_generic_operations_do_not_require_deployment_contract(proposal):
    node = proposal["nodes"][1]
    node.pop("operational_release_binding")
    node["evidence_expectations"] = []
    node["required_inputs"] = [{"name": "repository", "source": "repository:example/code"}]
    CHECK(proposal)


def test_code_prerequisites_are_checked_too(proposal):
    proposal["nodes"] = proposal["nodes"][:1]
    proposal["nodes"][0]["required_inputs"] = [{"name": "repository", "source": "repository:example/other"}]
    with pytest.raises(ValueError, match="outside the proposed policy"):
        CHECK(proposal)


def test_operations_story_with_merge_completion_can_produce_build_receipt(proposal):
    build = proposal["nodes"][0]
    build["executor"] = {"kind": "agent", "role": "operate", "persona": "operations"}
    build["required_inputs"] = [{"name": "repository", "source": "repository:example/code"}]
    CHECK(proposal)


def test_directly_authored_gitlab_operations_are_refused(proposal):
    proposal["project_id"] = "example-project"
    for node in proposal["nodes"]:
        node["repository_connection"] = {"provider": "gitlab", "instance": "https://gitlab.example.com", "project_id": 1}
    with pytest.raises(ValueError, match="supported GitHub operations adapter"):
        CHECK(proposal)
