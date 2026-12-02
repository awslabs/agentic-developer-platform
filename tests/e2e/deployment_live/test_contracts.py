"""Offline failure/recovery tests. No credentials, cloud, model or SCM calls."""
import copy
import hashlib
import io
import json
from types import SimpleNamespace

import pytest
import yaml

from .common import Journal, Refused, ROOT
from .gitlab import Gitlab, artifact_digest, fixture_task, validate_proposal, validate_stage
from .tools import Tools, unique


class MemoryS3:
    def __init__(self):
        self.rows = {}
        self.events = []

    def put_object(self, **request):
        key = request["Key"]
        previous = self.rows.get(key)
        if request.get("IfNoneMatch") == "*" and previous:
            raise Refused("concurrent_journal")
        if request.get("IfMatch") and (not previous or previous[1] != request["IfMatch"]):
            raise Refused("concurrent_journal")
        etag = hashlib.sha256(request["Body"]).hexdigest()
        self.rows[key] = request["Body"], etag
        self.events.append(json.loads(request["Body"]))
        return {"VersionId": str(len(self.events)), "ETag": etag}

    def get_object(self, **request):
        body, etag = self.rows[request["Key"]]
        return {"Body": io.BytesIO(body), "ETag": etag, "VersionId": "1"}


def journal(tmp_path, store=None):
    return Journal(store or MemoryS3(), "private-evidence", "test", tmp_path,
                   binding={"owner": "fixture", "source": "1" * 40})


def test_intent_is_remotely_durable_before_side_effect_and_confirmed_call_does_not_replay(tmp_path):
    j = journal(tmp_path)
    calls = []

    def action():
        assert j.s3.events[-1]["operations"]["trigger"]["status"] == "attempted"
        calls.append(1)
        return {"id": 7}

    assert j.once("trigger", {"body": "@agent-aidlc"}, action) == {"id": 7}
    assert j.once("trigger", {"body": "@agent-aidlc"}, action) == {"id": 7}
    assert calls == [1]


def test_lost_reply_survives_new_process_and_never_replays(tmp_path):
    j = journal(tmp_path)
    calls = []

    def lost():
        calls.append(1)
        raise TimeoutError("private provider body must never be published")

    with pytest.raises(TimeoutError):
        j.once("start", {"box": "fixture"}, lost)
    restored = Journal(j.s3, j.bucket, j.prefix, tmp_path / "reattach", binding=j.value["binding"], restore=True)
    with pytest.raises(Refused, match="uncertain_operation"):
        restored.once("start", {"box": "fixture"}, lost)
    assert calls == [1]


def test_restore_refuses_changed_owner_or_test_source(tmp_path):
    j = journal(tmp_path)
    with pytest.raises(Refused, match="journal_target_or_source_changed"):
        Journal(j.s3, j.bucket, j.prefix, tmp_path / "reattach", binding={"owner": "different"}, restore=True)


def test_new_run_refuses_existing_journal(tmp_path):
    j = journal(tmp_path)
    with pytest.raises(Refused, match="concurrent_journal"):
        journal(tmp_path / "other", j.s3)


def test_changed_arguments_do_not_reuse_an_operation_receipt(tmp_path):
    j = journal(tmp_path)
    j.once("note", {"body": "one"}, lambda: {"id": 1})
    with pytest.raises(Refused, match="operation_binding_changed"):
        j.once("note", {"body": "two"}, lambda: pytest.fail("must not send"))


BOUNDS = {"max_spend_usd": "2.00", "expires_at": "2030-01-01T00:00:00Z"}


def fixture_story():
    return {"key": "story", "title": "Qualification", "repository": "group/test", "depends_on": [],
            "description": fixture_task("qualification/live-1.json")}


def fixture_plan():
    config = {"repository": "group/test", "instance": "https://gitlab.example.test",
              "gitlab_project_id": 1, "product_id": "product", "project_id": "project",
              "max_spend_usd": "2.00", "max_attempts_per_node": 3}
    connection = {"provider": "gitlab", "instance": config["instance"], "project_id": 1}
    story = {"address": "flow/epic/wave/story", "title": "Qualification", "issue_ref": "2", "kind": "story", "delivery_mode": "code_only", "evidence_expectations": ["verified-merge"],
             "executor": {"persona": "agent-codex-developer"}, "repository_identity": "group/test",
             "provider_repository_id": 1, "repository_connection": connection}
    evaluation = {**story, "kind": "eval", "address": "flow/epic/wave/eval"}
    document = {"product_id": "product", "project_id": "project", "nodes": [story, evaluation],
                "proposed_execution_policy": {"expires_at": BOUNDS["expires_at"],
                    "evaluation_acceptance": {evaluation["address"]: "human"}, "allowed_actions": ["develop", "review", "repair", "merge"],
                    "repository_ids": ["group/test"], "environment_connection_ids": [],
                    "limits": {"max_spend_usd": "2.00", "max_attempts_per_node": 3}}}
    return config, document


@pytest.mark.parametrize("change", ["budget", "deploy", "repository", "executor", "product", "extra_story"])
def test_planner_cannot_expand_fixture_execution(change):
    config, plan = fixture_plan()
    policy = plan["proposed_execution_policy"]
    if change == "budget":
        policy["limits"]["max_spend_usd"] = "2.01"
    elif change == "deploy":
        policy["allowed_actions"].append("deploy")
    elif change == "repository":
        policy["repository_ids"].append("other/repo")
    elif change == "executor":
        plan["nodes"][0]["executor"]["persona"] = "operator"
    elif change == "product":
        plan["product_id"] = "different"
    else:
        plan["nodes"].append(copy.deepcopy(plan["nodes"][0]))
    with pytest.raises(Refused):
        validate_proposal(plan, config, "qualification/live-1.json", BOUNDS, fixture_story())


def test_valid_native_code_only_plan():
    config, plan = fixture_plan()
    validate_proposal(plan, config, "qualification/live-1.json", BOUNDS, fixture_story())


@pytest.mark.parametrize("changed", ["questions", "bounds", "scope"])
def test_stage_gate_requires_no_questions_exact_bounds_and_fixture_scope(changed):
    config, _ = fixture_plan()
    bounds = {"max_spend_usd": "2.00", "expires_at": "2030-01-01T00:00:00Z"}
    stage = {"stage": "intent-capture", "report": "qualification/live-1.json", "questions": [],
             "execution_bounds": bounds.copy()}
    if changed == "questions":
        stage["questions"] = ["Missing input"]
    elif changed == "bounds":
        stage["execution_bounds"]["max_spend_usd"] = "3.00"
    else:
        stage["report"] = "Something unrelated"
    with pytest.raises(Refused):
        validate_stage("intent-capture", stage, config, "qualification/live-1.json", bounds)


def test_artifact_digest_matches_native_gitlab_host_for_unicode():
    source = (ROOT / "modules/agent-factory/agent-worker-image/lib/gitlab_aidlc.py").read_text()
    import ast
    tree = ast.parse(source)
    functions = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in {"encoded", "digest"}]
    namespace = {"json": json, "hashlib": hashlib}
    exec(compile(ast.Module(body=functions, type_ignores=[]), "native-digest", "exec"), namespace)
    value = {"report": "Résumé", "stage": "intent-capture"}
    assert artifact_digest(value) == namespace["digest"](value)


def test_tools_artifact_pages_are_hashed_and_offset_checked():
    raw = json.dumps({"answer": "Example cited answer"}).encode()
    packet = {"offset": 0, "length": len(raw), "total_length": len(raw),
              "data_base64": __import__("base64").b64encode(raw).decode(), "sha256": hashlib.sha256(raw).hexdigest()}
    tool = Tools(SimpleNamespace(target={"tools": {}}))
    tool.read = lambda *_: packet
    assert tool.artifact({"operation_ref": "reference"})["answer"] == "Example cited answer"
    packet["offset"] = 1
    with pytest.raises(Refused, match="artifact_page"):
        tool.artifact({"operation_ref": "reference"})


def test_ambiguous_browser_handles_are_rejected():
    with pytest.raises(Refused, match="ambiguous_tool"):
        unique({"result": [{"session_id": "one"}, {"session_id": "two"}]}, "session_id")


def test_cleanup_does_not_label_unfinished_gitlab_flow_a_pass(tmp_path):
    j = journal(tmp_path)
    j.once("gitlab.issue", {}, lambda: {"iid": 1})
    suite = Gitlab(SimpleNamespace(target={"gitlab": {"gitlab_project_id": 1}}, auth_root=tmp_path,
                                  journal=j, qualification="live-1"))
    suite.issue = lambda: {"iid": 1, "state": "opened"}
    with pytest.raises(Refused, match="requires_settlement"):
        suite.cleanup()
    assert "gitlab.cleanup" not in j.value


def test_workflow_manual_protected_bounded_and_no_actions_artifact_secrets():
    value = yaml.load((ROOT / ".github/workflows/deployment-live-tests.yml").read_text(), Loader=yaml.BaseLoader)
    assert set(value["on"]) == {"workflow_dispatch"}
    job = value["jobs"]["acceptance"]
    assert job["environment"] == "${{ inputs.environment }}"
    assert job["strategy"]["fail-fast"] == "false"
    assert int(job["timeout-minutes"]) <= 120
    assert value["concurrency"]["cancel-in-progress"] == "false"
    source = (ROOT / ".github/workflows/deployment-live-tests.yml").read_text()
    assert 'test "$GITHUB_RUN_ATTEMPT" = 1' in source
    assert 'git merge-base --is-ancestor "$TEST_SOURCE" origin/main' in source
    assert "upload-artifact" not in source
    assert "upload-ci-evidence-s3" in source
    assert "id-token: write" in source


def test_imports_and_cli_help_are_offline(monkeypatch, capsys):
    from .run import main
    with pytest.raises(SystemExit) as stopped:
        main(["--help"])
    assert stopped.value.code == 0
    assert "--release-sha" in capsys.readouterr().out


def test_pending_mcp_receipt_is_polled_not_rejected_as_transport_failure():
    tool = Tools(SimpleNamespace(target={"tools": {}}))
    receipt = {"operation_ref": "original", "status": "pending", "result_status": "pending"}
    tool.client = SimpleNamespace(request=lambda *_: {"isError": True, "content": [{"type": "text", "text": json.dumps(receipt)}]})
    assert tool.read("adp___operation_status", {"operation_ref": "original"}) == receipt


def test_lost_mcp_reply_reattaches_without_tool_or_provider_replay(tmp_path):
    j = journal(tmp_path)
    arguments = {"query": "example"}
    with pytest.raises(TimeoutError):
        j.once("tools.search", {"name": "websearch___search", "arguments": arguments},
               lambda: (_ for _ in ()).throw(TimeoutError()))
    context = SimpleNamespace(target={"tools": {}}, journal=j)
    tool = Tools(context)
    tool.records = lambda: [{"tool": "websearch___search", "arguments": arguments, "request_id": "original"}]
    calls = []

    def read(name, body):
        calls.append((name, body))
        return {"operation_ref": "original", "status": "confirmed", "result_status": "success"}

    tool.read = read
    assert tool.call("websearch___search", arguments, "search")["operation_ref"] == "original"
    assert calls == [("adp___operation_retry", {"operation_ref": "original"})]


def test_gitlab_repository_content_is_never_executed(tmp_path):
    import base64
    sentinel = tmp_path / "must-not-exist"
    raw = f"open({str(sentinel)!r}, 'w').write('executed')".encode()
    suite = Gitlab(SimpleNamespace(target={"gitlab": {"gitlab_project_id": 1}}, auth_root=tmp_path, qualification="live-1"))
    suite.provider = lambda *_: {"file_path": "qualification/live-1.json", "encoding": "base64",
        "content": base64.b64encode(raw).decode(), "content_sha256": hashlib.sha256(raw).hexdigest(), "execute_filemode": False}
    with pytest.raises(ValueError):
        suite.file("qualification/live-1.json", "1" * 40)
    assert not sentinel.exists()


def test_gitlab_run_triggers_catalogue_aidlc_not_a_synthetic_flow(tmp_path):
    j = journal(tmp_path)
    config = {"gitlab_project_id": 1, "product_id": "product", "max_spend_usd": "2.00", "timeout_seconds": 900}
    suite = Gitlab(SimpleNamespace(target={"gitlab": config}, auth_root=tmp_path, qualification="live-1", journal=j))
    writes = []
    suite.mutation = lambda name, path, body: writes.append((name, path, body))
    suite.issue = lambda: {"iid": 7}
    suite.advance = lambda: None
    suite.run()
    assert [name for name, _, _ in writes] == ["issue", "trigger"]
    assert writes[1] == ("trigger", "projects/1/issues/7/notes", {"body": "@agent-aidlc"})
    assert "qualification/live-1.json" in writes[0][2]["description"]


def test_unknown_gitlab_note_is_reconciled_by_exact_author_body_and_time(tmp_path):
    j = journal(tmp_path)
    config = {"gitlab_project_id": 1, "gitlab_user_id": 8}
    suite = Gitlab(SimpleNamespace(target={"gitlab": config}, auth_root=tmp_path, qualification="live-1", journal=j))
    path, body = "projects/1/issues/7/notes", {"body": "@agent-aidlc"}
    request = {"path": path, "method": "POST", "body": body}
    with pytest.raises(TimeoutError):
        j.once("gitlab.trigger", request, lambda: (_ for _ in ()).throw(TimeoutError()))
    from datetime import datetime, timezone
    created = datetime.now(timezone.utc).isoformat()
    reads = []

    def provider(url, *args):
        assert not args  # A POST retry would fail this test.
        reads.append(url)
        return [{"id": 99, "body": body["body"], "author": {"id": 8}, "created_at": created}]

    suite.provider = provider
    assert suite.mutation("trigger", path, body) == {"id": 99}
    assert len(reads) == 1


def test_observation_does_not_pass_previous_acceptance_with_pending_cleanup(tmp_path, monkeypatch):
    from . import run, devbox
    j = journal(tmp_path)
    context = SimpleNamespace(journal=j, retained_health=lambda: None, provenance=lambda: None)
    monkeypatch.setattr(run, "Context", lambda *_args, **_kwargs: context)
    monkeypatch.setattr(devbox, "Devbox", lambda _: SimpleNamespace(preflight=lambda: None, observe=lambda: None))
    monkeypatch.setenv("ADP_LIVE_TARGET_JSON", "{}")
    result = run.main(["--suite", "devbox", "--mode", "observe", "--qualification", "live-1",
                       "--release-sha", "1" * 40, "--directory", str(tmp_path / "report")])
    assert result == 1
    assert json.loads((tmp_path / "report/summary.json").read_text())["failure"] == "original_acceptance_cleanup_pending"


@pytest.mark.parametrize("suite,missing,provenance", [
    ("devbox", "openssl", []),
    ("devbox", "ssh", []),
    ("devbox", "ssh-keygen", []),
    ("devbox", "session-manager-plugin", []),
    ("tools", "kubectl", [{"kind": "kubernetes"}]),
    ("gitlab", "glab", []),
    ("tools", "jq", []),
])
def test_required_tools_fail_before_any_cloud_or_login(suite, missing, provenance, tmp_path, monkeypatch):
    from . import common
    import boto3
    target = json.loads((ROOT / "tests/e2e/deployment_live/target.example.json").read_text())
    target["provenance"] = provenance
    monkeypatch.setattr(common.shutil, "which", lambda name: None if name == missing else "/example/bin/" + name)
    monkeypatch.setattr(boto3, "Session", lambda **_: pytest.fail("dependency failure must precede AWS/auth"))
    with pytest.raises(Refused, match="runner_dependency_missing_" + missing.replace("-", "_")):
        common.Context(target, tmp_path / "evidence", "live-1", "1" * 40, mode="run", suite=suite)
    assert not (tmp_path / "evidence").exists()


@pytest.mark.parametrize("version,allowed", [
    ("glab 1.124.9 (example)", False),
    ("unparseable version", False),
    ("glab 1.125.0 (example)", True),
    ("glab version 2.0.0", True),
])
def test_glab_minimum_is_checked_locally_without_update_or_prompt(version, allowed, monkeypatch):
    from . import common
    monkeypatch.setattr(common.shutil, "which", lambda name: "/example/bin/" + name)
    calls = []

    def fake_command(argv, *, env, timeout):
        calls.append(argv)
        assert env["GLAB_CHECK_UPDATE"] == "false" and env["GLAB_PROMPT_DISABLED"] == "true"
        assert timeout == 10
        return version.encode()

    monkeypatch.setattr(common, "command", fake_command)
    if allowed:
        common.validate_dependencies({"provenance": []}, "gitlab")
    else:
        with pytest.raises(Refused, match="runner_glab_version_unsupported"):
            common.validate_dependencies({"provenance": []}, "gitlab")
    assert calls == [["glab", "version"]]


def test_tools_only_without_kubernetes_does_not_require_unselected_clients(monkeypatch):
    from . import common
    checked = []

    def installed(name):
        checked.append(name)
        return "/example/bin/" + name if name in {"aws", "bash", "git", "jq"} else None

    monkeypatch.setattr(common.shutil, "which", installed)
    common.validate_dependencies({"provenance": [{"kind": "lambda"}]}, "tools")
    assert set(checked) == {"aws", "bash", "git", "jq"}
