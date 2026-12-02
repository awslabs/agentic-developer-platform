"""Optional planning context is source-bound and never a credential carrier."""
import copy
import json

import pytest
from lib.repository_context import ENVIRONMENT_KEY, repository_context_environment


def envelope(provider="github"):
    source = {"provider": provider, "instance": "https://github.com" if provider == "github" else "https://gitlab.example.test",
              "repository_id": 15, "repository": "owner/repo", "issue": 7}
    return {"channel": provider, "persona": "superplane-operator" if provider == "github" else "agent-codex-developer",
            "product_id": "product-a", "project_id": "project-a",
            "source_ref": {"repo": "owner/repo", "issue": 7, "provider_repository_id": 15},
            "payload": {"provider": provider, "source": {"instance": source["instance"], "project_id": 15}},
            "repository_context": {"schema_version": 1, "status": "resolved", "source": source,
                "product": {"id": "product-a", "name": "Product"}, "project": {"id": "project-a", "name": "Project"},
                "superplane": {"status": "resolved", "workspaces": [{"id": "workspace-a", "name": "GPU workspace"}],
                               "selected_workspace_id": "workspace-a"}}}


@pytest.mark.parametrize("provider", ["github", "gitlab"])
def test_bound_ids_and_names_reach_environment_without_changing_queue(provider):
    message = envelope(provider)
    before = copy.deepcopy(message)
    assert json.loads(repository_context_environment(message)[ENVIRONMENT_KEY]) == message["repository_context"]
    assert message == before


@pytest.mark.parametrize("field,value", [("provider", "gitlab"), ("instance", "https://other.example.test"),
    ("repository_id", 16), ("repository", "other/repo"), ("issue", 8)])
def test_foreign_source_never_reaches_prompt(field, value):
    message = envelope()
    message["repository_context"]["source"][field] = value
    assert repository_context_environment(message) == {ENVIRONMENT_KEY: ""}


@pytest.mark.parametrize("location", ["root", "product", "source", "workspace"])
def test_unexpected_secret_fields_are_not_projected(location):
    message = envelope()
    ctx = message["repository_context"]
    target = {"root": ctx, "product": ctx["product"], "source": ctx["source"],
              "workspace": ctx["superplane"]["workspaces"][0]}[location]
    target["token"] = "must-not-reach-model"
    assert repository_context_environment(message) == {ENVIRONMENT_KEY: ""}


def test_non_superplane_github_and_absent_context_clear_inherited_value():
    message = envelope()
    message["persona"] = "developer"
    assert repository_context_environment(message) == {ENVIRONMENT_KEY: ""}
    del message["repository_context"]
    assert repository_context_environment(message) == {ENVIRONMENT_KEY: ""}


@pytest.mark.parametrize("field", ["product_id", "project_id"])
def test_gitlab_existing_product_project_cannot_be_replaced(field):
    message = envelope("gitlab")
    message[field] = "another"
    assert repository_context_environment(message) == {ENVIRONMENT_KEY: ""}


def test_protected_repository_id_wins_over_raw_payload():
    message = envelope()
    message["payload"]["repository"] = {"id": 16}
    assert repository_context_environment(message)[ENVIRONMENT_KEY]
    message["repository_context"]["source"]["repository_id"] = 16
    assert not repository_context_environment(message)[ENVIRONMENT_KEY]


def test_oversize_context_becomes_unavailable_without_targets():
    message = envelope()
    message["repository_context"]["product"]["name"] = "x" * 17000
    result = json.loads(repository_context_environment(message)[ENVIRONMENT_KEY])
    assert result["status"] == "unavailable"
    assert result["source"] == message["repository_context"]["source"]
    assert result["superplane"] == {"status": "unavailable", "workspaces": []}
    assert "product" not in result


def test_bounded_workspace_ambiguity_is_not_truncated_or_selected():
    message = envelope()
    message["repository_context"]["superplane"] = {"status": "selection_required", "workspaces": [
        {"id": f"workspace-{i}", "name": f"Workspace {i}"} for i in range(64)]}
    result = json.loads(repository_context_environment(message)[ENVIRONMENT_KEY])
    assert len(result["superplane"]["workspaces"]) == 64
    assert "selected_workspace_id" not in result["superplane"]
    message["repository_context"]["superplane"]["workspaces"].append({"id": "overflow", "name": "Overflow"})
    assert not repository_context_environment(message)[ENVIRONMENT_KEY]


@pytest.mark.parametrize("bad", [[], {"status": []}, {"schema_version": True}, {"choices_truncated": "true"}])
def test_malformed_optional_context_does_not_fail_worker(bad):
    message = envelope()
    if isinstance(bad, dict):
        message["repository_context"].update(bad)
    else:
        message["repository_context"] = bad
    assert not repository_context_environment(message)[ENVIRONMENT_KEY]
