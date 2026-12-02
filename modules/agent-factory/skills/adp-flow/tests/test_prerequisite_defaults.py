"""Product defaults fill facts while preserving scope and explicit choices."""

from copy import deepcopy
import json
from pathlib import Path
import runpy

import pytest

from test_plan_writer import WRITER, published_plan as published_plan_fixture, release_plan

RESOLVE = runpy.run_path(str(Path(__file__).resolve().parents[2] / "_shared/prerequisite_defaults.py"))["resolve_defaults"]


@pytest.fixture
def example(tmp_path):
    intent, ledger, facts = release_plan(published_plan_fixture.__wrapped__(tmp_path))
    facts["project_id"] = "example-project"
    facts["repositories"]["example/code"]["default_branch"] = "trunk"
    facts["product_profile"] = {
        "product_id": facts["product_id"], "revision": 3,
        "resources": [{"id": "example-resource", "kind": "environment", "bindings": [
            {"project_id": "example-project", "status": "healthy"}]}],
        "environments": [{"id": "development", "name": "Development", "environment_class": "development",
                          "resource_id": "example-resource", "deployment_target": "example-target"}],
    }
    facts["deployment_manifests"] = {"example/code": {"schema_version": 1, "entries": [
        {"entry_id": "example-target", "status": "enabled", "connection_id": "example-connection",
         "component_selectors": ["component"], "workflow": {"path": ".github/workflows/deploy.yml"}},
    ]}}
    # A future build is a planning dependency; defaults fill only environment facts.
    contract = intent["node_contracts"]["release"]
    contract["required_inputs"] = [item for item in contract["required_inputs"] if item["name"] == "build"]
    contract["evidence_expectations"] = []
    for key in ("repository", "target", "workflows", "default_branch", "component"):
        contract["operational_release_binding"].pop(key)
    return intent, ledger, facts


def test_writer_fills_profile_defaults_and_explains_sources(example):
    intent, ledger, facts = example
    original = deepcopy((intent, ledger, facts))
    proposal, policy, readme = WRITER.build_plan(intent, ledger, facts)
    node = next(n for n in proposal["nodes"] if n.get("issue_ref") == "103")
    assert node["operational_release_binding"]["target"] == "example-target"
    assert node["operational_release_binding"]["default_branch"] == "trunk"
    assert node["operational_release_binding"]["workflows"] == ["deploy.yml"]
    assert node["evidence_expectations"] == ["runtime_verified:component"]
    assert {i["source"] for i in node["required_inputs"]} >= {
        "environment_connection:example-connection", "deployment_workflow:deploy.yml"}
    assert "Product profile revision 3" in readme
    assert policy["prerequisite_defaults"]["applied"]
    assert not policy["prerequisite_defaults"]["unresolved"]
    assert (intent, ledger, facts) == original


def direct_document(example):
    intent, ledger, facts = example
    proposal, _, _ = WRITER.build_plan(intent, ledger, facts)
    node = next(n for n in proposal["nodes"] if n.get("issue_ref") == "103")
    # Simulate the incomplete proposal written directly by AI-DLC.
    node["operational_release_binding"] = deepcopy(intent["node_contracts"]["release"]["operational_release_binding"])
    node["required_inputs"] = node["required_inputs"][:1]
    node["evidence_expectations"] = []
    return proposal, node, facts


def test_same_defaults_for_direct_aidlc_document_and_idempotent(example):
    proposal, node, facts = direct_document(example)
    filled, report = RESOLVE(proposal, facts)
    release = next(n for n in filled["nodes"] if n["address"] == node["address"])
    assert release["operational_release_binding"]["target"] == "example-target"
    assert report["applied"] and not report["unresolved"]
    again, second_report = RESOLVE(filled, facts)
    assert again == filled
    assert not second_report["applied"]


@pytest.mark.parametrize("field,value", [("default_branch", "release"), ("component", "component")])
def test_explicit_values_win(example, field, value):
    intent, ledger, facts = example
    intent["node_contracts"]["release"]["operational_release_binding"][field] = value
    proposal, _, _ = WRITER.build_plan(intent, ledger, facts)
    node = next(n for n in proposal["nodes"] if n.get("issue_ref") == "103")
    assert node["operational_release_binding"][field] == value


@pytest.mark.parametrize("problem", ["other_project", "degraded", "disabled", "docs_only", "conflicting_target", "conflicting_workflow", "wildcard_component", "production"])
def test_unsafe_or_unknown_defaults_remain_unresolved(example, problem):
    proposal, node, facts = direct_document(example)
    entry = facts["deployment_manifests"]["example/code"]["entries"][0]
    if problem == "other_project":
        facts["product_profile"]["resources"][0]["bindings"][0]["project_id"] = "other-project"
    elif problem == "degraded":
        facts["product_profile"]["resources"][0]["bindings"][0]["status"] = "degraded"
    elif problem == "disabled":
        entry["status"] = "disabled"
    elif problem == "docs_only":
        entry["docs_only"] = True
    elif problem == "conflicting_target":
        node["operational_release_binding"]["target"] = "another-target"
    elif problem == "conflicting_workflow":
        node["required_inputs"].append({"name": "workflow", "source": "deployment_workflow:other.yml"})
    elif problem == "wildcard_component":
        entry["component_selectors"] = ["*"]
    else:
        facts["product_profile"]["environments"][0]["environment_class"] = "production"
    _, report = RESOLVE(proposal, facts)
    assert report["unresolved"] and not report["applied"]


def test_ambiguous_environments_offer_concrete_choices(example):
    proposal, node, facts = direct_document(example)
    env = facts["product_profile"]["environments"][0]
    facts["product_profile"]["environments"].append({**env, "id": "staging", "name": "Staging", "environment_class": "staging", "deployment_target": "staging-target"})
    manifest = facts["deployment_manifests"]["example/code"]
    manifest["entries"].append({**manifest["entries"][0], "entry_id": "staging-target"})
    _, report = RESOLVE(proposal, facts)
    assert {c["environment"] for c in report["unresolved"][0]["candidates"]} == {"Development", "Staging"}
    facts["node_environment_selections"] = {node["address"]: "staging"}
    filled, report = RESOLVE(proposal, facts)
    assert not report["unresolved"]
    assert next(n for n in filled["nodes"] if n["address"] == node["address"])["operational_release_binding"]["target"] == "staging-target"


def test_default_does_not_expand_policy(example):
    proposal, _, facts = direct_document(example)
    proposal["proposed_execution_policy"]["environment_connection_ids"] = []
    filled, report = RESOLVE(proposal, facts)
    assert filled["proposed_execution_policy"]["environment_connection_ids"] == []
    assert report["policy_suggestions"][0]["environment_connection_id"] == "example-connection"


def test_scope_mismatch_is_refused(example):
    proposal, _, facts = direct_document(example)
    facts["product_profile"]["product_id"] = "other-product"
    with pytest.raises(ValueError, match="matching Product"):
        RESOLVE(proposal, facts)


def test_cli_fills_aidlc_proposal_and_writes_report(example, tmp_path):
    import subprocess
    import sys

    proposal, _, facts = direct_document(example)
    (tmp_path / "proposal.json").write_text(json.dumps(proposal))
    (tmp_path / "facts.json").write_text(json.dumps(facts))
    result = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[2] / "_shared/prerequisite_defaults.py"),
                             str(tmp_path / "proposal.json"), str(tmp_path / "facts.json"),
                             "--output", str(tmp_path / "proposal.json"), "--report", str(tmp_path / "defaults.json")], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads((tmp_path / "defaults.json").read_text())["applied"]
    assert json.loads((tmp_path / "proposal.json").read_text()) == RESOLVE(proposal, facts)[0]


def test_writer_reports_policy_suggestion_without_publishing_partial_plan(example, tmp_path):
    intent, ledger, facts = example
    intent["policy"]["environment_connection_ids"] = []
    (tmp_path / "intent.md").write_text("```json\n" + json.dumps(intent) + "\n```\n")
    (tmp_path / "story-mapping.json").write_text(json.dumps(ledger))
    (tmp_path / "facts.json").write_text(json.dumps(facts))
    with pytest.raises(ValueError, match="Product defaults guidance:.*example-connection"):
        WRITER.write_plan(tmp_path, tmp_path / "facts.json")
    assert not (tmp_path / "proposal.authored.json").exists()


def test_complete_contract_cannot_bypass_conflicting_environment_choice(example, tmp_path):
    intent, ledger, facts = example
    proposal, _, _ = WRITER.build_plan(intent, ledger, facts)
    release = next(n for n in proposal["nodes"] if n.get("issue_ref") == "103")
    intent["node_contracts"]["release"] = {k: release[k] for k in (
        "executor", "required_inputs", "evidence_expectations", "operational_release_binding")}
    facts["node_environment_selections"] = {"release": "staging"}
    (tmp_path / "intent.md").write_text("```json\n" + json.dumps(intent) + "\n```\n")
    (tmp_path / "story-mapping.json").write_text(json.dumps(ledger))
    (tmp_path / "facts.json").write_text(json.dumps(facts))
    with pytest.raises(ValueError, match="Product prerequisite defaults remain unresolved"):
        WRITER.write_plan(tmp_path, tmp_path / "facts.json")
    assert not (tmp_path / "proposal.authored.json").exists()


def test_cli_unresolved_selection_fails_even_for_structurally_complete_proposal(example, tmp_path):
    import subprocess
    import sys

    intent, ledger, facts = example
    proposal, _, _ = WRITER.build_plan(intent, ledger, facts)
    release = next(n for n in proposal["nodes"] if n.get("issue_ref") == "103")
    facts["node_environment_selections"] = {release["address"]: "staging"}
    (tmp_path / "proposal.json").write_text(json.dumps(proposal))
    (tmp_path / "facts.json").write_text(json.dumps(facts))
    result = subprocess.run([sys.executable, str(Path(__file__).resolve().parents[2] / "_shared/prerequisite_defaults.py"),
                             str(tmp_path / "proposal.json"), str(tmp_path / "facts.json"),
                             "--output", str(tmp_path / "proposal.json"), "--report", str(tmp_path / "defaults.json")], capture_output=True, text=True)
    assert result.returncode == 1
    assert "remain unresolved" in result.stderr
    assert json.loads((tmp_path / "proposal.json").read_text()) == proposal
    assert json.loads((tmp_path / "defaults.json").read_text())["unresolved"]


def test_environment_choice_requires_profile_snapshot(example):
    proposal, node, facts = direct_document(example)
    facts.pop("product_profile")
    facts["node_environment_selections"] = {node["address"]: "staging"}
    with pytest.raises(ValueError, match="Read the Product profile"):
        RESOLVE(proposal, facts)
