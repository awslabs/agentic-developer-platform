"""Keep ingestion maintenance from rewriting unrelated live services."""

import importlib.util
import json
from io import BytesIO
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[4]
SPEC = importlib.util.spec_from_file_location(
    "selection", ROOT / "modules/agent-context/scripts/select-auto-deployment.py"
)
selection = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(selection)


def payload(*names):
    jobs = [{"name": name, "status": "completed", "conclusion": "success"} for name in names]
    return {"total_count": len(jobs), "jobs": jobs}


def held_policy():
    return {"schema_version": 1, "automatic_full_deployment": "held",
            "reason": "Fixture release", "tracking_issue": "https://github.com/fixture/context/issues/1"}


@pytest.mark.parametrize("names,expected", [
    (("Detect Changed Images", "Build ingestion"), False),
    (("Detect Changed Images", "Build deepwiki"), False),
    (("Detect Changed Images",), False),
    (("Build context-mcp",), True),
    (("Build ingestion", "Build deepwiki"), True),
    (tuple(sorted(selection.BUILD_JOBS)), True),
])
def test_select_actual_built_services(names, expected):
    assert selection.requires_full_deployment(payload(*names)) is expected


@pytest.mark.parametrize("mutation", ["incomplete", "unknown", "failed", "running"])
def test_uncertain_inventory_cannot_deploy(mutation):
    data = payload("Build ingestion")
    if mutation == "incomplete":
        data["total_count"] += 1
    elif mutation == "unknown":
        data["jobs"][0]["name"] = "Build unknown"
    elif mutation == "failed":
        data["jobs"][0]["conclusion"] = "failure"
    else:
        data["jobs"][0]["status"] = "in_progress"
    with pytest.raises(ValueError):
        selection.requires_full_deployment(data)


def test_full_rollout_requires_selection_but_scoped_promotion_remains_independent():
    workflow = yaml.safe_load((ROOT / ".github/workflows/agent-context-deploy.yml").read_text())
    jobs = workflow["jobs"]
    assert jobs["deploy"]["needs"] == ["select-deployment", "verify-ingestion-gateway"]
    assert "needs.select-deployment.outputs.full_deployment == 'true'" in jobs["deploy"]["if"]
    assert jobs["select-deployment"]["permissions"] == {"contents": "read", "actions": "read"}
    assert "environment" not in jobs["select-deployment"]
    checkout = jobs["select-deployment"]["steps"][0]
    assert checkout["with"]["ref"] == "${{ github.workflow_sha }}"
    for name in ("promote-ingestion", "promote-deepwiki"):
        assert "needs" not in jobs[name]
        assert "github.event_name == 'workflow_dispatch'" in jobs[name]["if"]


def test_held_automatic_builds_never_request_deployment(tmp_path, monkeypatch):
    monkeypatch.setattr(selection, "load_policy", held_policy)
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"workflow_run": {
        "head_branch": "main", "head_repository": {"full_name": "fixture/context"},
        "path": ".github/workflows/agent-context-images-build.yml", "conclusion": "success",
    }}))
    output = tmp_path / "output"
    for key, value in {"GITHUB_EVENT_NAME": "workflow_run", "GITHUB_EVENT_PATH": str(event),
                       "GITHUB_REPOSITORY": "fixture/context", "GITHUB_OUTPUT": str(output)}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(selection, "urlopen", lambda *_a, **_kw: pytest.fail("Held build must not query/deploy latest artifacts"))
    selection.main()
    assert output.read_text() == "full_deployment=false\n"


def test_hold_allows_only_source_pinned_full_dispatch_and_existing_scoped_promotions():
    policy = held_policy()
    for source in ("", "main", "latest", "abcd123"):
        with pytest.raises(ValueError, match="immutable source"):
            selection.manual_full_deployment({"manual_source_revision": source}, policy)
    for field in ("manual_source_revision", "adp_source_revision"):
        assert selection.manual_full_deployment({field: "a" * 40,
                                                 "release_receipt_sha256": "b" * 64}, policy)
    with pytest.raises(ValueError, match="receipt digest"):
        selection.manual_full_deployment({"manual_source_revision": "a" * 40}, policy)
    for field in ("ingestion_only", "deepwiki_only"):
        assert selection.manual_full_deployment({field: "true"}, policy) is False
    with pytest.raises(ValueError, match="Choose one"):
        selection.manual_full_deployment({"ingestion_only": "true", "manual_source_revision": "a" * 40}, policy)


def test_releasing_hold_restores_inventory_based_selection(tmp_path, monkeypatch):
    policy = held_policy()
    policy["automatic_full_deployment"] = "enabled"
    monkeypatch.setattr(selection, "load_policy", lambda: policy)
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"workflow_run": {
        "head_branch": "main", "head_repository": {"full_name": "fixture/context"},
        "path": ".github/workflows/agent-context-images-build.yml", "conclusion": "success",
        "id": 12, "run_attempt": 2,
    }}))
    output = tmp_path / "output"
    for key, value in {"GITHUB_EVENT_NAME": "workflow_run", "GITHUB_EVENT_PATH": str(event),
                       "GITHUB_REPOSITORY": "fixture/context", "GITHUB_OUTPUT": str(output),
                       "GITHUB_API_URL": "https://example.invalid", "GH_TOKEN": "fixture"}.items():
        monkeypatch.setenv(key, value)
    requests = []

    def completed_build(request, *, timeout):
        requests.append(request.full_url)
        return BytesIO(json.dumps(payload("Build context-mcp")).encode())

    monkeypatch.setattr(selection, "urlopen", completed_build)
    selection.main()
    assert output.read_text() == "full_deployment=true\n"
    assert requests == ["https://example.invalid/repos/fixture/context/actions/runs/12/attempts/2/jobs?per_page=100"]


def test_committed_policy_is_valid_and_policy_edits_run_context_ci():
    selection.load_policy()
    workflow = yaml.load((ROOT / ".github/workflows/agent-context-ci.yml").read_text(), Loader=yaml.BaseLoader)
    for event in ("pull_request", "push"):
        assert "modules/agent-context/deployment-policy.json" in workflow["on"][event]["paths"]
        assert ".github/workflows/agent-context-images-build.yml" in workflow["on"][event]["paths"]


@pytest.mark.parametrize("mutation", ["missing", "malformed", "unknown-state"])
def test_invalid_hold_cannot_enable_automatic_deployment(tmp_path, mutation):
    path = tmp_path / "policy.json"
    if mutation != "missing":
        path.write_text("{" if mutation == "malformed" else json.dumps({
            "schema_version": 1, "automatic_full_deployment": "unknown",
            "reason": "Fixture", "tracking_issue": "https://github.com/fixture/context/issues/1",
        }))
    with pytest.raises((ValueError, FileNotFoundError)):
        selection.load_policy(path)


def test_hold_does_not_admit_foreign_or_unreviewed_builds():
    event = {"workflow_run": {"head_branch": "feature", "head_repository": {"full_name": "fixture/context"},
                             "path": ".github/workflows/agent-context-images-build.yml", "conclusion": "success"}}
    with pytest.raises(ValueError, match="successful main"):
        selection.automatic_build_run(event, "fixture/context")
