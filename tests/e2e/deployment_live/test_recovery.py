"""Response-loss, native cleanup, credential isolation and artifact binding tests."""
import contextlib
import copy
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

from . import common, devbox, gitlab, run
from .common import Refused
from .gitlab import Gitlab, validate_proposal
from .test_contracts import BOUNDS, fixture_plan, fixture_story, journal
from .tools import Tools


def lost():
    raise TimeoutError("private response")


def test_journal_readback_confirms_original_without_new_mutation(tmp_path):
    j = journal(tmp_path)
    with pytest.raises(TimeoutError):
        j.once("original", {"bounded": 1}, lost)
    answer = j.once("original", {"bounded": 1}, lambda: pytest.fail("no replay"),
                    reconcile=lambda attempted: {"id": "original", "readback": attempted["status"]})
    assert answer == {"id": "original", "readback": "attempted"}
    assert j.value["operations"]["original"]["reconciled"] is True


@pytest.mark.parametrize("change", ["expiry", "machine_evaluation", "unrelated_story", "story_title", "story_dependency"])
def test_proposal_cannot_change_approved_deadline_evaluation_or_actual_task(change):
    config, document = fixture_plan()
    story = fixture_story()
    if change == "expiry":
        document["proposed_execution_policy"]["expires_at"] = "2031-01-01T00:00:00Z"
    elif change == "machine_evaluation":
        document["proposed_execution_policy"]["evaluation_acceptance"] = {"flow/epic/wave/eval": "machine"}
    elif change == "unrelated_story":
        story["description"] = "Mention qualification/live-1.json but replace the production configuration."
    elif change == "story_title":
        document["nodes"][0]["title"] = "Unrelated task"
    else:
        story["depends_on"] = ["external"]
    with pytest.raises(Refused):
        validate_proposal(document, config, "qualification/live-1.json", BOUNDS, story)


def devbox_context(tmp_path, mode="cleanup"):
    return SimpleNamespace(target={"devbox": {"box_id": "box", "timeout_seconds": 30}},
        journal=journal(tmp_path), qualification="live-1", mode=mode)


def test_lost_stop_response_uses_exact_canonical_key_not_new_operation(tmp_path):
    c = devbox_context(tmp_path)
    calls = []
    box = {"desktop_id": "box", "machine_generation": 7}
    receipt = {"desktop_id": "box", "operation_id": "operation", "status": "succeeded"}

    def request(method, path, body=None, **kwargs):
        if method == "GET":
            return receipt if "/operations/" in path else box
        calls.append((path, body, kwargs))
        if len(calls) == 1:
            raise TimeoutError()
        return receipt  # Canonical replay returns the existing operation receipt.

    c.api = SimpleNamespace(request=request)
    suite = devbox.Devbox(c)
    with pytest.raises(TimeoutError):
        suite.operation("stop")
    assert suite.operation("stop") == receipt
    assert len(calls) == 2 and calls[0] == calls[1]
    assert calls[0] == ("/cloud-desktops/box/stop", None, {"extra_headers": {"Idempotency-Key": "live-1-stop"}})
    assert suite.operation("stop") == receipt
    assert len(calls) == 2


def test_changed_devbox_generation_cannot_reconcile_previous_stop(tmp_path):
    c = devbox_context(tmp_path)
    generation = [7]
    posts = []

    def request(method, path, *args, **kwargs):
        if method == "GET":
            return {"desktop_id": "box", "machine_generation": generation[0]}
        posts.append(path)
        raise TimeoutError()

    c.api = SimpleNamespace(request=request)
    suite = devbox.Devbox(c)
    with pytest.raises(TimeoutError):
        suite.operation("stop")
    generation[0] = 8
    with pytest.raises(Refused, match="operation_binding_changed"):
        suite.operation("stop")
    assert len(posts) == 1


@pytest.mark.parametrize("mode", ["observe", "continue", "cleanup"])
def test_recovery_never_posts_devbox_start(tmp_path, mode):
    suite = devbox.Devbox(devbox_context(tmp_path, mode))
    with pytest.raises(Refused, match="start_not_allowed"):
        suite.operation("start")


def tool_context(tmp_path):
    return SimpleNamespace(target={"tools": {"facade_execution_table": "executions", "team_id": "team"},
                                    "owner": {"org_id": "org", "user_id": "user"}}, journal=journal(tmp_path))


def execution_row(**changes):
    row = {"execution_id": {"S": "execution"}, "tenant_id": {"S": "org"}, "owner_id": {"S": "user"},
           "team_id": {"S": "team"}, "binding": {"S": "human"}, "tool": {"S": "websearch___search"},
           "state": {"S": "closed"}, "cleanup_status": {"S": "confirmed"},
           "cleanup_evidence": {"S": "all_operations_settled"}, "operation_tracking": {"S": "1"},
           "accepted_operations": {"N": "1"}, "unresolved_operations": {"N": "0"}}
    row.update(changes)
    return row


@pytest.mark.parametrize("response_lost", [False, True])
def test_pending_or_lost_execution_close_recovers_by_store_without_second_close(tmp_path, response_lost):
    c = tool_context(tmp_path)
    c.client = lambda _: SimpleNamespace(get_item=lambda **_: {"Item": execution_row()})
    tool = Tools(c)
    requests = []
    receipt = {"operation_ref": "request", "execution_id": "execution"}

    def request(*args):
        requests.append(args)
        if response_lost:
            raise TimeoutError()
        return {"isError": True, "content": [{"type": "text", "text": json.dumps({
            "execution_id": "execution", "state": "closing", "cleanup_status": "pending"})}]}

    tool.client = SimpleNamespace(request=request)
    if response_lost:
        with pytest.raises(TimeoutError):
            tool.close_execution("search", receipt, "websearch___search")
    tool.close_execution("search", receipt, "websearch___search")
    assert len(requests) == 1
    assert c.journal.value["tools.search.closed"]["cleanup_status"] == "confirmed"


@pytest.mark.parametrize("changes", [{"state": {"S": "closing"}}, {"cleanup_status": {"S": "pending"}}])
def test_close_needs_both_terminal_state_and_confirmed_cleanup(tmp_path, changes):
    c = tool_context(tmp_path)
    c.client = lambda _: SimpleNamespace(get_item=lambda **_: {"Item": execution_row(**changes)})
    assert Tools(c).execution_closed({"execution_id": "execution"}, "websearch___search") is None


def test_confirmed_close_cannot_hide_unsettled_search_operations(tmp_path):
    c = tool_context(tmp_path)
    c.client = lambda _: SimpleNamespace(get_item=lambda **_: {"Item": execution_row(unresolved_operations={"N": "1"})})
    with pytest.raises(Refused, match="not_settled"):
        Tools(c).execution_closed({"execution_id": "execution"}, "websearch___search")


def gitlab_context(tmp_path):
    c = SimpleNamespace(target={"gitlab": {"gitlab_project_id": 1, "instance": "https://gitlab.example.test"},
                                  "owner": {"user_id": "internal-user", "subject": "owner", "org_id": "org"}},
        actor_id="owner", auth_root=tmp_path / "auth", journal=journal(tmp_path), qualification="live-1")
    c.mutate = lambda *args, **kwargs: common.Context.mutate(c, *args, **kwargs)
    return c


def promotion_fixture():
    """Actual PlanVersionResponse v1/v2 shape from test_proposed_policy_activation.

    Reuse canonical policy model/stamps and compile.plan_hash's actual source,
    rather than making the hash stay unchanged across the grant.
    """
    import ast
    import hashlib
    from modules.gateway.src.orchestration.execution_policy import ExecutionPolicy, stamp_policy
    source = ast.parse((common.ROOT / "modules/gateway/src/orchestration/compile.py").read_text())
    keep = [n for n in source.body if (isinstance(n, ast.FunctionDef) and n.name == "plan_hash")
            or (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in {
                "HASH_EXCLUDED_FIELDS", "HASH_OMITTED_WHEN_ABSENT"} for t in n.targets))]
    namespace = {"LoopProposal": object, "json": json, "hashlib": hashlib}
    exec(compile(ast.Module(body=keep, type_ignores=[]), "canonical-plan-hash", "exec"), namespace)

    class Document:
        def __init__(self, document):
            self.document = document

        def model_dump(self, *, mode, exclude):
            return copy.deepcopy({k: v for k, v in self.document.items() if k not in exclude})

    policy = json.loads((common.ROOT / "modules/agent-factory/skills/_shared/policy.default.json").read_text())
    policy.update(org_id="org", repository_ids=["group/test"], expires_at=BOUNDS["expires_at"],
                  evaluation_acceptance={"flow/epic/wave/eval": "human"})
    policy["limits"]["max_spend_usd"] = "2.00"
    policy = ExecutionPolicy.model_validate(policy)
    draft = {"nodes": [], "product_id": "product", "execution_policy": None,
             "proposed_execution_policy": policy.model_dump(mode="json")}
    granted = {**draft, "proposed_execution_policy": None, "execution_policy": stamp_policy(
        policy, principal_id="owner", org_id="org").model_dump(mode="json")}
    versions = [
        {"version": 1, "plan_hash": namespace["plan_hash"](Document(draft)), "plan_document": draft,
         "accepted_by_decision_id": "registration", "superseded_at": "2030-01-01T00:00:00Z"},
        {"version": 2, "plan_hash": namespace["plan_hash"](Document(granted)), "plan_document": granted,
         "accepted_by_decision_id": "decision", "superseded_at": None},
    ]
    binding = {"hash": versions[0]["plan_hash"], "version": 1, "document_sha256": common.digest(draft)}
    return versions, binding


@pytest.mark.parametrize("reason_changed", [False, True])
def test_lost_gate_approval_reconciles_exact_decision_and_granted_successor(tmp_path, reason_changed):
    from .gitlab_policy import stamped_reason
    c = gitlab_context(tmp_path)
    versions, draft = promotion_fixture()
    assert versions[0]["plan_hash"] != versions[1]["plan_hash"]
    c.journal.record("gitlab.flow_id", "flow")
    c.journal.record("gitlab.draft_plan", draft)
    c.journal.record("gitlab.plan", draft)
    writes = []
    body = {"expected_plan_hash": draft["hash"], "reason": "bounded original live-1"}
    now = datetime.now(timezone.utc).isoformat()

    def request(method, path, *_args, **_kwargs):
        if method == "POST":
            writes.append(path)
            raise TimeoutError()
        if path.endswith("/plans"):
            return versions if writes else [{**versions[0], "superseded_at": None}]
        assert path.endswith("/decisions")
        return [{"id": "decision", "node_id": "gate", "kind": "gate_approved", "actor_kind": "human", "actor_id": "owner",
                 "reason": "someone else" if reason_changed else stamped_reason(body), "to_state": "passed", "created_at": now}]

    c.api = SimpleNamespace(request=request)
    suite = Gitlab(c)
    with pytest.raises(TimeoutError):
        suite.approve_gate("accept_flow", {"id": "gate"}, body)
    if reason_changed:
        with pytest.raises(Refused, match="decision_not_confirmed"):
            suite.approve_gate("accept_flow", {"id": "gate"}, body)
    else:
        assert suite.approve_gate("accept_flow", {"id": "gate"}, body)["readback"] is True
        assert c.journal.value["gitlab.draft_plan"] == draft
        assert c.journal.value["gitlab.plan"]["hash"] == versions[1]["plan_hash"]
        assert suite.current_plan()["version"] == 2
    assert len(writes) == 1


@pytest.mark.parametrize("change", ["bound_decision", "actor", "expiry", "actions", "graph", "version"])
def test_granted_successor_cannot_widen_or_rebind_reviewed_draft(change):
    from .gitlab_policy import granted_successor
    versions, binding = promotion_fixture()
    granted = versions[1]
    if change == "bound_decision":
        granted["accepted_by_decision_id"] = "different"
    elif change == "actor":
        granted["plan_document"]["execution_policy"]["principal_id"] = "different"
    elif change == "expiry":
        granted["plan_document"]["execution_policy"]["expires_at"] = "2031-01-01T00:00:00Z"
    elif change == "actions":
        granted["plan_document"]["execution_policy"]["allowed_actions"].append("deploy")
    elif change == "graph":
        granted["plan_document"]["nodes"].append({"kind": "story"})
    else:
        granted["version"] = 3
    with pytest.raises(Refused):
        granted_successor(versions, draft_binding=binding, decision_id="decision", owner={"user_id": "owner", "org_id": "org"})


def test_harness_reason_matches_canonical_dashboard_stamp():
    import ast
    from .gitlab_policy import stamped_reason
    source = ast.parse((common.ROOT / "modules/gateway/src/orchestration/adapters/github_comments.py").read_text())
    functions = [n for n in source.body if isinstance(n, ast.FunctionDef) and n.name in {"_neutralize_marker", "_stamp_input_path"}]
    namespace = {"InputPath": object, "_INPUT_PATH_PREFIX": "input-path", "_PLAN_HASH_PREFIX": "plan-hash", "_REASON_MAX_LEN": 2000}
    exec(compile(ast.Module(body=functions, type_ignores=[]), "canonical-reason", "exec"), namespace)
    body = {"reason": "Dedicated bounded fixture live-1", "expected_plan_hash": "1" * 64}
    assert stamped_reason(body) == namespace["_stamp_input_path"](SimpleNamespace(value="dashboard"), body["reason"], bound_plan_hash=body["expected_plan_hash"])


def test_strict_revoke_failure_does_not_clear_only_private_credentials(tmp_path, monkeypatch):
    c = gitlab_context(tmp_path)
    native = SimpleNamespace(location=lambda: tmp_path / "config", locked=lambda _: contextlib.nullcontext(),
        load_owners=lambda _: {"gitlab.example.test": {"gitlab_url": "https://gitlab.example.test"}},
        common=SimpleNamespace(Api=lambda: SimpleNamespace(identity=lambda: "owner", binding=None)),
        ours=lambda *_: True, revoke=lambda *_: lost(), write_config=lambda *_: pytest.fail("must retain token"))
    monkeypatch.setattr(gitlab, "module", lambda _: native)
    with pytest.raises(Refused, match="revocation_unconfirmed"):
        Gitlab(c).logout()
    assert "gitlab.credential_cleanup" not in c.journal.value


def test_failed_revoke_preserves_runner_only_directory_and_fails_suite(tmp_path, monkeypatch):
    auth = tmp_path / "gitlab-auth"
    auth.mkdir()
    (auth / "private-config").write_text("private-test-marker")
    j = journal(tmp_path / "journal")
    context = SimpleNamespace(journal=j, retained_health=lambda: None, provenance=lambda: None)
    scenario = SimpleNamespace(preflight=lambda: None, logout=lost)
    monkeypatch.setattr(run, "Context", lambda *_args, **_kwargs: context)
    monkeypatch.setattr(gitlab, "Gitlab", lambda _: scenario)
    monkeypatch.setenv("ADP_LIVE_TARGET_JSON", "{}")
    code = run.main(["--suite", "gitlab", "--mode", "preflight", "--qualification", "live-1",
                     "--release-sha", "1" * 40, "--directory", str(tmp_path / "evidence")])
    assert code == 1 and auth.is_dir()
    report = (tmp_path / "evidence/summary.json").read_text()
    assert "pending_private_runner_container_retained" in report and "private-test-marker" not in report


def test_gitlab_provider_uses_canonical_sanitized_environment_and_temporary_cwd(tmp_path, monkeypatch):
    native = common.module("adp_gitlab_auth")
    observed = []
    for key in ("GITLAB_TOKEN", "GLAB_TOKEN", "OAUTH_TOKEN", "GIT_CONFIG", "CI_JOB_TOKEN"):
        monkeypatch.setenv(key, "ambient-credential")

    def invoke(args, *, env, cwd, **_kwargs):
        assert all("ambient-credential" != value for value in env.values())
        assert env["GLAB_CONFIG_DIR"] == str(tmp_path / "auth/glab")
        assert str(cwd) != str(tmp_path)
        observed.append(args)
        return '{"id":1}'

    monkeypatch.setattr(native, "run", invoke)
    monkeypatch.setattr(gitlab, "module", lambda _: native)
    assert Gitlab(gitlab_context(tmp_path)).provider("user") == {"id": 1}
    assert observed[0][0:2] == ["glab", "api"]


@pytest.mark.parametrize("suite", ["devbox", "tools", "gitlab"])
def test_gateway_only_artifact_receipt_cannot_qualify_other_runtime(suite):
    context = SimpleNamespace(suite=suite, target={"provenance": [{"module": "gateway", "kind": "kubernetes"}]})
    with pytest.raises(Refused, match="required_suite_provenance_missing"):
        common.Context.provenance(context)


def test_ci_dependency_install_has_same_no_provider_environment_as_pytest():
    import yaml
    value = yaml.load((common.ROOT / ".github/workflows/deployment-live-tests-ci.yml").read_text(), Loader=yaml.BaseLoader)
    env = value["jobs"]["offline"]["env"]
    assert env == {"AWS_EC2_METADATA_DISABLED": "true", "AWS_CONFIG_FILE": "/dev/null", "AWS_SHARED_CREDENTIALS_FILE": "/dev/null"}
    workflow = (common.ROOT / ".github/workflows/deployment-live-tests.yml").read_text()
    assert "persist-credentials: false" in workflow
    assert workflow.index("CI_EVIDENCE_RUNNER_ROLE_ARN=") < workflow.index("uses: ./.github/actions/trusted-deployment")
    assert workflow.index("Validate runner dependencies") < workflow.index("uses: ./.github/actions/trusted-deployment")


def eks_fixture():
    image = "000000000000.dkr.ecr.us-east-1.amazonaws.com/worker@sha256:" + "1" * 64
    selected = {"cluster": "cluster", "namespace": "agents", "scaled_job": "agent-scaledjob",
                "service_account": "worker", "authority_table": "authority"}
    rows = {
        ("INVOCATION#invocation", "DISPATCH"): {"tenant_id": {"S": "tenant"}},
        ("TENANT#tenant", "EXEC#invocation"): {"workload_binding": {"S": "pod-uid"}, "pod_name": {"S": "pod-name"}, "current_attempt": {"N": "1"}},
        ("POD#pod-uid", "BINDING"): {"invocation_id": {"S": "invocation"}, "tenant_id": {"S": "tenant"}, "attempt": {"N": "1"}},
    }
    resources = {
        "pod": {"metadata": {"name": "pod-name", "uid": "pod-uid", "namespace": "agents", "ownerReferences": [
            {"kind": "Job", "controller": True, "name": "job-name", "uid": "job-uid"}]},
            "spec": {"serviceAccountName": "worker", "containers": [{"name": "agent-worker", "image": image}]},
            "status": {"phase": "Succeeded", "containerStatuses": [{"name": "agent-worker", "imageID": image,
                "state": {"terminated": {"exitCode": 0}}}]}},
        "job": {"metadata": {"uid": "job-uid", "ownerReferences": [
            {"kind": "ScaledJob", "controller": True, "name": "agent-scaledjob", "uid": "scaled-uid"}]},
            "status": {"conditions": [{"type": "Complete", "status": "True"}]}},
        "scaledjob": {"metadata": {"uid": "scaled-uid"}},
    }
    context = SimpleNamespace(target={"gitlab": {"eks": selected}, "owner": {"org_id": "tenant"},
        "provenance": [{"module": "agent-worker", "kind": "ecr", "artifact": image, "source_sha": "2" * 40}]})
    context.client = lambda _: SimpleNamespace(get_item=lambda **q: {"Item": rows[(q["Key"]["pk"]["S"], q["Key"]["sk"]["S"])]})
    context.kube = lambda cluster, namespace, kind, name: copy.deepcopy(resources[kind])
    return context, rows, resources


@pytest.mark.parametrize("image_form", ["pullable", "containerd", "digest"])
def test_gitlab_trigger_binds_actual_eks_worker_and_terminal_image(image_form):
    from .gitlab_eks import observe_trigger
    context, _, resources = eks_fixture()
    status = resources["pod"]["status"]["containerStatuses"][0]
    if image_form == "pullable":
        status["imageID"] = "docker-pullable://" + status["imageID"]
    elif image_form == "containerd":
        status["imageID"] = "containerd://" + status["imageID"].rsplit("@", 1)[-1]
    else:
        status["imageID"] = status["imageID"].rsplit("@", 1)[-1]
    result = observe_trigger(context, {"invocation_id": "invocation", "run_id": "pod-name"})
    assert result["job_complete"] is True and result["pod_uid"] == "pod-uid"
    assert result["exit_code"] == 0


@pytest.mark.parametrize("changed", ["tenant", "reverse", "pod_uid", "job_uid", "image", "exit", "run_id_override"])
def test_gitlab_worker_evidence_rejects_unrelated_or_failed_runtime(changed):
    from .gitlab_eks import observe_trigger
    context, rows, resources = eks_fixture()
    if changed == "tenant":
        rows[("INVOCATION#invocation", "DISPATCH")]["tenant_id"] = {"S": "other"}
    elif changed == "reverse":
        rows[("POD#pod-uid", "BINDING")]["invocation_id"] = {"S": "other"}
    elif changed == "pod_uid":
        resources["pod"]["metadata"]["uid"] = "other"
    elif changed == "job_uid":
        resources["job"]["metadata"]["uid"] = "other"
    elif changed == "image":
        resources["pod"]["status"]["containerStatuses"][0]["imageID"] = "sha256:" + "3" * 64
    elif changed == "exit":
        resources["pod"]["status"]["containerStatuses"][0]["state"]["terminated"]["exitCode"] = 1
    else:
        resources["pod"]["spec"]["containers"][0]["env"] = [{"name": "JOB_NAME", "value": "not-pod-name"}]
    with pytest.raises(Refused):
        observe_trigger(context, {"invocation_id": "invocation", "run_id": "pod-name"})


def test_publication_only_aidlc_worker_does_not_require_or_invent_model_cost():
    from .gitlab import planner_usage
    detail = {"invocation_id": "publication", "status": "complete", "total_cost_usd": None,
              "call_count": None, "total_tokens": None, "budget_usage": None}
    assert planner_usage(detail, model_required=False)["model_accounting"] == "not_claimed"
    assert planner_usage(detail, model_required=True) is None
    detail["call_count"] = 1
    with pytest.raises(Refused, match="unexpected_model_usage"):
        planner_usage(detail, model_required=False)


def test_model_stage_needs_positive_usage_and_zero_outstanding_reservations():
    from .gitlab import planner_usage
    detail = {"invocation_id": "model", "status": "complete", "total_cost_usd": 0.02,
              "call_count": 1, "total_tokens": 45, "budget_usage": {"outstanding_reservations_usd": 0.01}}
    assert planner_usage(detail, model_required=True) is None
    detail["budget_usage"]["outstanding_reservations_usd"] = 0
    assert planner_usage(detail, model_required=True)["total_cost_usd"] == 0.02


def test_tools_preflight_refuses_disabled_browser_step_before_runtime_calls(tmp_path):
    c = tool_context(tmp_path)
    access = {"tenant_id": "org", "user_id": "user", "team_id": "team", "tools": [
        {"name": name, "ready": name != "browser.step"} for name in (
            "websearch.search", "websearch.answer", "browser.start", "browser.inspect", "browser.step", "browser.close")]}
    c.api = SimpleNamespace(request=lambda *args: access)
    suite = Tools(c)
    suite.runtime_bindings = lambda: pytest.fail("disabled capability must refuse before runtime preparation")
    with pytest.raises(Refused, match="tool_not_ready_browser_step"):
        suite.preflight()


def test_evaluation_observes_scheduler_transition_and_preview_readiness(tmp_path):
    c = gitlab_context(tmp_path)
    c.journal.record("gitlab.flow_id", "flow")
    c.journal.record("gitlab.plan", {"hash": "granted-plan"})
    states = iter(["pending", "awaiting_gate", "awaiting_gate"])
    previews = iter([{"ready": False}, {"ready": True, "problems": [], "evidence": {"plan_hash": "granted-plan"}}])

    def request(method, path):
        assert method == "GET"
        if path.endswith("execution-preview"):
            return next(previews)
        return {"nodes": [{"id": "evaluation", "kind": "eval", "state": next(states)}]}

    c.api = SimpleNamespace(request=request)
    suite = Gitlab(c)
    assert suite.evaluation_ready("evaluation") is None
    assert suite.evaluation_ready("evaluation") is None
    assert suite.evaluation_ready("evaluation")[1]["evidence"]["plan_hash"] == "granted-plan"


def test_delayed_evaluation_then_passed_state_never_duplicates_approval(tmp_path):
    from .gitlab_policy import stamped_reason
    c = gitlab_context(tmp_path)
    c.journal.record("gitlab.flow_id", "flow")
    c.journal.record("gitlab.plan", {"hash": "granted-plan"})
    state, posts, decisions = ["pending"], [], []
    body = {"expected_plan_hash": "granted-plan", "reason": "Independent evaluation live-1"}

    def request(method, path, request_body=None, **_kwargs):
        if method == "POST":
            posts.append((path, request_body))
            assert state[0] == "awaiting_gate"
            state[0] = "passed"
            decisions.append({"id": "eval-decision", "node_id": "evaluation", "kind": "gate_approved", "actor_kind": "human",
                              "actor_id": "owner", "to_state": "passed", "reason": stamped_reason(body),
                              "created_at": datetime.now(timezone.utc).isoformat()})
            return {"node_id": "evaluation", "state": "passed", "decision_id": "eval-decision"}
        if path.endswith("/plans"):
            return [{"plan_hash": "granted-plan"}]
        if path.endswith("/decisions"):
            return decisions
        if path.endswith("execution-preview"):
            return {"ready": True, "problems": [], "evidence": {"plan_hash": "granted-plan"}}
        return {"nodes": [{"id": "evaluation", "kind": "eval", "state": state[0]}]}

    c.api = SimpleNamespace(request=request)
    suite = Gitlab(c)
    assert suite.evaluation_ready("evaluation") is None
    state[0] = "awaiting_gate"
    evaluation, _ = suite.evaluation_ready("evaluation")
    assert suite.approve_gate("accept_evaluation", evaluation, body)["state"] == "passed"
    assert suite.approve_gate("accept_evaluation", evaluation, body)["state"] == "passed"
    assert len(posts) == 1


def test_recorded_model_usage_can_pass_without_optional_run_cap_display():
    from .gitlab import planner_usage
    detail = {"invocation_id": "model", "status": "complete", "total_cost_usd": 0.02,
              "call_count": 1, "total_tokens": 45, "budget_usage": None}
    evidence = planner_usage(detail, model_required=True)
    assert evidence["usage_evidence"] == "recorded_usage"
    assert evidence["reservation_visibility"] == "unavailable_not_claimed"
    assert evidence["budget_usage"] is None


def test_browser_system_dependencies_are_ready_before_target_identity():
    import shlex
    import yaml
    workflow = yaml.load((common.ROOT / ".github/workflows/deployment-live-tests.yml").read_text(), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["acceptance"]["steps"]
    install_index = next(i for i, step in enumerate(steps) if step.get("name") == "Install test dependencies")
    identity_index = next(i for i, step in enumerate(steps) if step.get("uses") == "./.github/actions/trusted-deployment")
    assert install_index < identity_index
    commands = [shlex.split(line) for line in steps[install_index]["run"].splitlines()
                if line.strip() and not line.lstrip().startswith("#")]
    atomic = ["sudo", "apt-get", "install", "-y", "--no-install-recommends", "libatomic1"]
    browser = ["python", "-m", "playwright", "install", "chromium", "--with-deps"]
    assert commands.index(["sudo", "apt-get", "update"]) < commands.index(atomic) < commands.index(browser)
    assert all("playwright" not in command for command in commands[:commands.index(atomic)])
