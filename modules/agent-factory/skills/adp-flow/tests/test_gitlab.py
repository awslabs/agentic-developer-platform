"""Publish through glab, compile, validate and hand a GitLab proposal to the ADP CLI."""

import importlib.util
import json
import os
import sys
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[5]
SKILL = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PUBLISH = load("gitlab_publisher", SKILL / "scripts/publish.py")
WRITER = load("gitlab_writer", SKILL / "scripts/plan_writer.py")
CHECK = load("authoring_check", SKILL.parent / "_shared/check_proposal.py")
DISCOVERY = load("gitlab_discovery", SKILL / "scripts/gitlab_repositories.py")


def save(path, value):
    path.write_text(json.dumps(value))


@pytest.fixture
def backlog(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = bin_dir / "glab"
    executable.write_bytes((SKILL / "tests/fixtures/glab_stub.py").read_bytes())
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    state = tmp_path / "remote.json"
    monkeypatch.setenv("FLOW_GLAB_STATE", str(state))
    for key in ("GITLAB_TOKEN", "CI_JOB_TOKEN", "GITLAB_HOST", "GLAB_API_HOST"):
        monkeypatch.setenv(key, "wrong-ambient-value")
    projects = {"27": "example/product/home", "28": "example/product/component"}
    facts = {"org_id": "example-org", "product_id": "example-product", "project_id": "example-project",
             "home_repository": projects["27"], "spec_revision": "example-sha", "emitted_at": "2026-11-17T12:00:00Z",
             "project_budget": {"available_usd": None}, "repositories": {
                 repo: {"provider_repository_id": int(pid), "repository_connection": {
                     "provider": "gitlab", "instance": "https://gitlab.example.com/gitlab", "project_id": int(pid)}}
                 for pid, repo in projects.items()}}
    registry = [{"repository": repo, "project_id": facts["project_id"], "repository_connection": binding["repository_connection"]}
                for repo, binding in facts["repositories"].items()]
    monkeypatch.setattr(sys.modules["gitlab_repositories"], "discover", lambda product, project: registry)
    save(tmp_path / "facts.json", facts)
    items = [{"alias": alias, "kind": kind, "repository": projects[pid], "title": title, "body": body}
             for alias, kind, pid, title, body in (
                 ("epic", "epic", "27", "Epic", "Outcome"), ("story", "story", "28", "Feature", "Epic: {{epic_url}}"),
                 ("eval", "eval", "27", "Evaluate", "Verify the feature"))]
    save(tmp_path / "backlog.json", {"issues": items})
    intent = {"epic": "epic", "title": "Example", "description": "Deliver a checked feature",
              "story_repositories": {"story": projects["28"]},
              "waves": [{"ref": "w1", "title": "Feature", "description": "Deliver", "stories": ["story"], "evaluation": "eval"}]}
    (tmp_path / "intent.md").write_text("```json\n" + json.dumps(intent) + "\n```\n")
    save(state, {"projects": projects, "issues": []})
    return SimpleNamespace(directory=tmp_path, state=state, facts=facts, registry=registry, intent=intent, items=items)


def test_publish_resume_and_compile_native_identities(backlog):
    ledger = PUBLISH.publish(backlog.directory)
    assert ledger["issues"]["epic"]["number"] == ledger["issues"]["story"]["number"] == 1
    assert ledger["issues"]["story"]["node_id"] > 5000
    assert all(item["linked"] for alias, item in ledger["issues"].items() if alias != "epic")
    assert PUBLISH.publish(backlog.directory) == ledger
    state = json.loads(backlog.state.read_text())
    creates = [r for r in state["requests"] if r["method"] == "POST" and not r["path"].endswith("links")]
    assert len(creates) == 3
    assert creates[1]["body"]["description"] == "Epic: " + ledger["issues"]["epic"]["url"]
    proposal = WRITER.write_plan(backlog.directory, backlog.directory / "facts.json")
    CHECK.check(proposal)
    assert proposal["project_id"] == backlog.facts["project_id"]
    assert proposal["origin_ref"]["project_id"] == 27
    assert proposal["origin_ref"]["issue_number"] == 1
    assert proposal["tracker_refs"][0]["issue"] == proposal["origin_ref"]
    story, evaluation = proposal["nodes"]
    assert story["repository_connection"]["project_id"] == 28
    assert story["issue_ref"] == "1"
    assert story["delivery_mode"] == "code_only" and story["evidence_expectations"] == ["verified-merge"]
    assert evaluation["repository_connection"]["project_id"] == 27
    assert "installation_id" not in json.dumps(proposal)
    assert proposal == WRITER.write_plan(backlog.directory, backlog.directory / "facts.json")


def test_generated_gitlab_plan_passes_gateway_contract_and_inert_registration(backlog, monkeypatch):
    PUBLISH.publish(backlog.directory)
    proposal = WRITER.write_plan(backlog.directory, backlog.directory / "facts.json")
    monkeypatch.syspath_prepend(str(ROOT / "modules/gateway"))
    from src.orchestration.proposal import LoopProposal, validate_proposal
    from src.orchestration.gitlab_flow import acceptance_violations

    model = LoopProposal.model_validate(proposal)
    assert validate_proposal(model) == []
    assert acceptance_violations(model) == []
    monkeypatch.syspath_prepend(str(ROOT / "modules/gateway/cli"))
    cli = load("gitlab_flow_cli", ROOT / "modules/gateway/cli/adp-flow.py")
    monkeypatch.setattr(cli, "registration_refusal", lambda api, doc: ({"plan_hash": "example-hash", "plan_hash_is_bindable": True}, None))
    monkeypatch.setattr(cli.common, "crew_binding", lambda: True)
    calls = []

    def request(method, path, body):
        calls.append((method, path, body))
        return {"flow_id": "example-flow", "plan_hash": "example-hash", "plan_version": 1,
                "acceptance_gate_address": "example-flow/acceptance"}

    result = cli.register_preview_accept(SimpleNamespace(request=request), proposal, verb="flow create",
                                         reason="confirmed intent", assume_yes=False)
    assert len(calls) == 1 and calls[0][0] == "POST" and calls[0][1].startswith("/orchestration/flows/drafts?")
    assert calls[0][2]["origin_ref"] == proposal["origin_ref"]
    assert result["status"] == "pending"
    assert result["detail"]["accepted"] is False


def test_ambiguous_create_resumes_without_duplicate(backlog):
    state = json.loads(backlog.state.read_text())
    state["lose_create_response"] = True
    save(backlog.state, state)
    with pytest.raises(ValueError, match="HTTP 502") as error:
        PUBLISH.publish(backlog.directory)
    assert "private credential" not in str(error.value)
    assert json.loads((backlog.directory / "story-mapping.json").read_text())["pending_create"]["alias"] == "epic"
    state = json.loads(backlog.state.read_text())
    state["hide_created"] = True
    save(backlog.state, state)
    with pytest.raises(ValueError, match="outcome is unknown"):
        PUBLISH.publish(backlog.directory)
    assert len(json.loads(backlog.state.read_text())["issues"]) == 1
    state["hide_created"] = False
    save(backlog.state, state)
    assert len(PUBLISH.publish(backlog.directory)["issues"]) == 3
    assert len(json.loads(backlog.state.read_text())["issues"]) == 3


def test_definite_authentication_refusal_allows_retry_after_refresh(backlog):
    state = json.loads(backlog.state.read_text())
    state["reject_create_once"] = True
    save(backlog.state, state)
    with pytest.raises(ValueError, match="HTTP 401"):
        PUBLISH.publish(backlog.directory)
    assert "pending_create" not in json.loads((backlog.directory / "story-mapping.json").read_text())
    assert len(PUBLISH.publish(backlog.directory)["issues"]) == 3
    assert len(json.loads(backlog.state.read_text())["issues"]) == 3


@pytest.mark.parametrize("field", ["product_id", "project_id", "org_id"])
def test_changed_context_cannot_reuse_ledger(backlog, field):
    PUBLISH.publish(backlog.directory)
    backlog.facts[field] = "another-context"
    save(backlog.directory / "facts.json", backlog.facts)
    with pytest.raises(ValueError, match="context changed"):
        PUBLISH.publish(backlog.directory)
    with pytest.raises(ValueError, match="context changed"):
        WRITER.write_plan(backlog.directory, backlog.directory / "facts.json")


@pytest.mark.parametrize("failure", ["unregistered", "wrong-project", "wrong-host", "quick-action", "mention", "http-config"])
def test_all_targets_and_content_checked_before_writes(backlog, failure):
    if failure == "unregistered":
        backlog.registry.pop()
    elif failure == "wrong-project":
        state = json.loads(backlog.state.read_text())
        state["metadata_override"] = {"id": 999}
        save(backlog.state, state)
    elif failure == "wrong-host":
        backlog.facts["repositories"]["example/product/component"]["repository_connection"]["instance"] = "https://other.example.com"
        save(backlog.directory / "facts.json", backlog.facts)
    elif failure == "http-config":
        state = json.loads(backlog.state.read_text())
        state["config"] = {"api_protocol": "http"}
        save(backlog.state, state)
    else:
        backlog.items[-1]["body"] = "/assign someone" if failure == "quick-action" else "Ask @someone to work"
        save(backlog.directory / "backlog.json", {"issues": backlog.items})
    with pytest.raises(ValueError):
        PUBLISH.publish(backlog.directory)
    assert json.loads(backlog.state.read_text())["issues"] == []


def test_link_denial_is_nonblocking_and_reported(backlog, capsys):
    state = json.loads(backlog.state.read_text())
    state["links_denied"] = True
    save(backlog.state, state)
    ledger = PUBLISH.publish(backlog.directory)
    assert not ledger["issues"]["story"]["linked"]
    assert "related-issue link failure" in capsys.readouterr().err
    WRITER.write_plan(backlog.directory, backlog.directory / "facts.json")


@pytest.mark.parametrize("action", ["deploy", "operate"])
def test_unsupported_gitlab_operations_rejected_before_plan_write(backlog, action):
    PUBLISH.publish(backlog.directory)
    backlog.intent["policy"] = {"allowed_actions": ["develop", action]}
    with pytest.raises(ValueError, match="code-only"):
        WRITER.build_plan(backlog.intent, json.loads((backlog.directory / "story-mapping.json").read_text()), backlog.facts)
    assert not (backlog.directory / "proposal.authored.json").exists()


def test_closed_exact_title_on_second_page_is_reused(backlog):
    state = json.loads(backlog.state.read_text())
    state["issues"] = [{"id": 7000 + n, "iid": n, "project_id": 27, "title": "Epic" if n == 101 else f"Epic {n}",
                        "state": "closed", "web_url": f"https://gitlab.example.com/gitlab/example/product/home/-/issues/{n}"}
                       for n in range(1, 102)]
    save(backlog.state, state)
    ledger = PUBLISH.publish(backlog.directory)
    assert ledger["issues"]["epic"]["number"] == 101
    assert len(json.loads(backlog.state.read_text())["issues"]) == 103


@pytest.mark.parametrize("instance", ["http://gitlab.example.com", "https://gitlab.example.com/", "https://gitlab.example.com/a/../gitlab",
                                      "https://user:pass@gitlab.example.com", "https://gitlab.example.com/%61", "https://GITLAB.example.com"])
def test_ambiguous_instance_is_rejected(backlog, instance):
    for binding in backlog.facts["repositories"].values():
        binding["repository_connection"]["instance"] = instance
    save(backlog.directory / "facts.json", backlog.facts)
    with pytest.raises(ValueError, match="instance"):
        PUBLISH.publish(backlog.directory)
    assert json.loads(backlog.state.read_text())["issues"] == []


def test_gitlab_binding_ids_and_evaluation_context_are_checked(backlog):
    ledger = PUBLISH.publish(backlog.directory)
    changed = deepcopy(backlog.facts)
    changed["repositories"]["example/product/component"]["provider_repository_id"] = 999
    with pytest.raises(ValueError, match="project_id must match"):
        WRITER.build_plan(backlog.intent, ledger, changed)
    ledger["issues"]["eval"]["repository_connection"]["project_id"] = 999
    with pytest.raises(ValueError, match="ledger GitLab binding"):
        WRITER.build_plan(backlog.intent, ledger, backlog.facts)


def test_gitlab_slug_is_scoped_to_product_project_and_instance(backlog):
    ledger = PUBLISH.publish(backlog.directory)
    original = WRITER.build_plan(backlog.intent, ledger, backlog.facts)[0]
    changed = deepcopy(backlog.facts)
    changed["project_id"] = "another-adp-project"
    ledger["context"]["project_id"] = changed["project_id"]
    second = WRITER.build_plan(backlog.intent, ledger, changed)[0]
    assert original["flow_slug"] != second["flow_slug"]


def test_discovery_uses_installed_adp_session_transport(tmp_path, monkeypatch):
    executable = tmp_path / "adp"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    (tmp_path / "adp_common.py").write_text('''
class CliError(Exception):
    pass
class Api:
    def request(self, method, path):
        assert method == "GET"
        assert path == "/orchestration/intake/gitlab-repositories?product_id=product%2Bone&project_id=project+one"
        return [{"repository": "example/product/home"}]
''')
    monkeypatch.setenv("PATH", str(tmp_path))
    assert DISCOVERY.discover("product+one", "project one") == [{"repository": "example/product/home"}]


def test_discovery_rechecks_configured_repository_after_freshness_gap(monkeypatch):
    responses = iter([[], {"available": True, "enabled": True, "status": "ready", "repositories": [{"adp_project_id": "project"}]},
                      [{"repository": "example/product/home"}]])
    calls, pauses = [], []

    def request(method, path):
        calls.append((method, path))
        return next(responses)

    monkeypatch.setattr(DISCOVERY, "sleep", pauses.append)
    assert DISCOVERY.ready_repositories(SimpleNamespace(request=request), "product", "project") == [{"repository": "example/product/home"}]
    assert pauses == [15]
    assert all(method == "GET" for method, _ in calls)
    assert calls[0] == calls[-1]


def test_discovery_never_substitutes_stale_automation_for_live_binding(monkeypatch):
    pauses = []
    monkeypatch.setattr(DISCOVERY, "sleep", pauses.append)

    def request(method, path):
        if path.endswith("automation"):
            return {"available": True, "enabled": True, "status": "ready", "repositories": [{"adp_project_id": "project"}]}
        return []

    with pytest.raises(ValueError, match="configured.*temporarily not ready"):
        DISCOVERY.ready_repositories(SimpleNamespace(request=request), "product", "project")
    assert pauses == [15, 15]


@pytest.mark.parametrize("automation", [{"available": False}, {"enabled": False},
                                       {"available": True, "enabled": True, "repositories": [{"adp_project_id": "other-project"}]}])
def test_discovery_does_not_retry_missing_or_disabled_setup(monkeypatch, automation):
    def pause(_):
        raise AssertionError("must not wait for unrelated or disabled automation")

    monkeypatch.setattr(DISCOVERY, "sleep", pause)
    api = SimpleNamespace(request=lambda method, path: automation if path.endswith("automation") else [])
    assert DISCOVERY.ready_repositories(api, "product", "project") == []
