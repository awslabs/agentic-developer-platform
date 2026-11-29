import json
from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace

import pytest

from l5_services.devops.code_risk import CONTRACT, branch_matches, description, effective_depth, final_report, review_execution, validate_selection
from l5_services.devops.release_prerequisites import INDEXING_UNAVAILABLE, release_eligible
from l5_services.adapters.devops.release_readiness import ReleaseReadinessAdapter

BASE, HEAD = "a" * 40, "b" * 40


def context():
    ref = {"tenant_id": "tenant", "project_id": "project", "source_connection_id": "product", "record_type": "repository_commit",
           "record_id": "31", "record_revision": HEAD}
    options = {"kind": "release_readiness", "repository_ref": ref, "base_revision": BASE, "head_revision": HEAD,
               "code_review": {"change_number": 2, "review_depth": "verification-testing"}}
    association = {"agentSpaceId": "space", "associationId": "assoc", "serviceId": "service", "status": "valid",
                   "configuration": {"gitlab": {"projectId": "31", "projectPath": "team/service", "instanceIdentifier": "gitlab.example"}},
                   "capabilities": {"RELEASE_READINESS_REVIEW": {"enabled": False}, "RELEASE_READINESS_REVIEW_AUTOMATED_TESTING": {"enabled": True}}}
    review = {"contract": CONTRACT, "provider": "gitlab", "repository": "team/service", "hostname": "gitlab.example", "change_number": 2,
              "base_revision": BASE, "head_revision": HEAD, "target_revision": BASE,
              "requested_depth": "verification-testing", "effective_depth": "verification-testing",
              "depth_policy": {"revision": BASE, "effective_depth": "verification-testing"}}
    scope = {"tenant_id": "tenant", "product_id": "product", "project_id": "project"}
    connection = {**ref, "record_type": "connection", "record_id": "aws", "source_connection_id": "aws"}
    space = {**connection, "record_type": "agent_space", "record_id": "space"}
    eligibility = {"status": "ready", "task_permission": "allowed", "permission_action": "CreateBacklogTask", "permission_space_id": "space",
                   "repository_ref": ref, "base_revision": BASE, "head_revision": HEAD, "native_association": association,
                   "source_indexing": dict(INDEXING_UNAVAILABLE), "source_indexed": None, "indexed_revisions": [],
                   "association_id": "assoc", "code_review": review, "reference_id": "2", "reference_url": "https://gitlab.example/team/service/-/merge_requests/2",
                   "eligibility_ref": {**ref, "record_type": "native_eligibility", "record_id": "mr-2", "record_revision": "f" * 64}}
    identity = {"account_id": "000000000000", "region": "us-east-1", "role_arn": "arn:aws:iam::000000000000:role/reader"}
    admission = {"scope": scope, "native_space_ref": space, "provider_identity": identity, "release_eligibility": eligibility,
                 "connection_ref": connection, "source_snapshots": []}
    manifest = {"scope": scope, "admission_hash": sha256(json.dumps(admission, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                "source_snapshot_ids": [], "sources": [], "run_id": "run", "configuration_revision": 1, "binding_generation": 1,
                "repository_ref": ref, "base_revision": BASE, "head_revision": HEAD, "release_eligibility": eligibility,
                "changed_paths": ["pricing.py"], "archive": {"artifact_id": "archive"}}
    digest = sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    run = SimpleNamespace(**scope, run_id="run", service_id="devops", input={"capability": "release_readiness", "devops_input": options},
                          admission=admission, manifest=manifest, configuration_revision=1, binding_generation=1)
    attempt = SimpleNamespace(run_id="run", input_hash=digest, idempotency_token=sha256(f"tenant:run:{digest}".encode()).hexdigest())
    return options, association, review, scope, connection, space, eligibility, identity, run, attempt


def test_documented_mr_transport_has_no_guessed_provider_fields():
    options, association, review, *_ = context()
    assert validate_selection(review, options, association)
    assert json.loads(description(review)) == {"agentInput": {"content": {"gitlabMrContent": [
        {"repository": "team/service", "mergeRequestIid": "2", "hostname": "gitlab.example"}]}}}


def test_predeployment_review_does_not_require_a_candidate_deployment():
    options, association, review, scope, connection, space, eligibility, *_ = context()
    assert "deployment_context" not in eligibility
    assert release_eligible(options, eligibility, scope, connection, space)


@pytest.mark.parametrize("mutate", [
    lambda s, o, a: s.update(head_revision="c" * 40),
    lambda s, o, a: s.update(base_revision="c" * 40),
    lambda s, o, a: s.update(change_number=3),
    lambda s, o, a: s.update(hostname="foreign.example"),
    lambda s, o, a: s.update(effective_depth="static-analysis"),
    lambda s, o, a: s["depth_policy"].update(revision="c" * 40),
    lambda s, o, a: a["configuration"]["gitlab"].update(projectId="32"),
    lambda s, o, a: a["capabilities"]["RELEASE_READINESS_REVIEW"].update(enabled=True),
    lambda s, o, a: a["capabilities"]["RELEASE_READINESS_REVIEW_AUTOMATED_TESTING"].update(enabled=False),
])
def test_selection_rejects_changed_source_depth_identity_or_automatic_trigger(mutate):
    options, association, review, *_ = context()
    mutate(review, options, association)
    assert not validate_selection(review, options, association)


def test_depth_uses_target_branch_rules_and_does_not_guess_unknown_conditions():
    data = b"version: 1\nreviews:\n  default:\n    review_depth: static-analysis\n  overrides:\n    - when:\n        target_branch: main\n      review_depth: verification-testing\n"
    assert effective_depth(data, target_branch="main")["effective_depth"] == "verification-testing"
    assert effective_depth(data, target_branch="develop")["effective_depth"] == "static-analysis"
    assert not branch_matches("release/a/b", "release/*")
    assert branch_matches("release/a/b", "release/**")
    with pytest.raises(ValueError, match="unqualified"):
        effective_depth(data.replace(b"target_branch", b"unknown_condition"), target_branch="main")


def journal(report=None):
    return {"agentSpaceId": "space", "executionId": "execution", "recordType": "release_analysis_report", "recordId": "record",
            "content": json.dumps({"type": "release_analysis_report", "report": report or {"recommendedAction": "BLOCK", "risks": [
                {"title": "Incorrect order total", "description": "A percentage is treated as a multiplier.", "severity": "critical"}],
                "unknownFutureTestField": {"retained": True}}})}


def test_report_is_bound_to_native_execution_and_never_upgraded_from_green_status():
    result = final_report([journal()], space_id="space", execution_id="execution")
    assert result["report"]["unknownFutureTestField"] == {"retained": True}
    with pytest.raises(ValueError, match="identity_mismatch"):
        final_report([journal()], space_id="space", execution_id="foreign")
    with pytest.raises(ValueError, match="finality_unqualified"):
        final_report([journal(), {**journal({"recommendedAction": "Standard Deployment", "risks": []}), "recordId": "later"}],
                     space_id="space", execution_id="execution")


@pytest.mark.parametrize("task_has_execution", [True, False])
async def test_native_submission_tracks_task_before_execution_is_assigned_and_retains_partial_report(task_has_execution):
    *_, identity, run, attempt = context()
    calls = []
    task = {}
    class Native:
        def get_association(self, **args):
            return {"association": run.admission["release_eligibility"]["native_association"]}
        def create_backlog_task(self, **args):
            calls.append(args)
            task.update(args, taskId="task", status="PENDING_START")
            return {"task": task}
        def get_backlog_task(self, **args):
            return {"task": task}
        def list_executions(self, **args):
            assert not task_has_execution
            if "nextToken" not in args:
                assert args == {"agentSpaceId": "space", "taskId": "task", "limit": 100}
                return {"executions": [], "nextToken": "second-page"}
            assert args == {"agentSpaceId": "space", "taskId": "task", "limit": 100, "nextToken": "second-page"}
            return {"executions": [{"agentSpaceId": "space", "executionId": "execution", "agentSubTask": "release_readiness_review"}]}
        def list_journal_records(self, **args):
            assert args["recordType"] == "release_analysis_report"
            return {"records": [journal()]}
    native = Native()
    provider = SimpleNamespace(**identity, client=lambda name: native)
    adapter = ReleaseReadinessAdapter()
    accepted = await adapter.submit(run, run.manifest, attempt, provider)
    assert accepted.classification == "accepted"
    assert accepted.native_job_ref["record_id"] == "task"
    assert len(calls) == 1
    task.update(status="COMPLETED", **({"executionId": "execution"} if task_has_execution else {}))
    result = await adapter.collect(run, accepted.native_job_ref, attempt, provider)
    assert result.result["native_execution_id"] == "execution"
    assert result.result["recommended_action"] == "BLOCK"
    assert result.result["coverage"] == "unknown"
    assert result.result["verification"]["status"] == "unqualified"
    assert result.result["finding_count"] == 1
    assert result.result["findings"][0]["validation"] == "unverified"
    from l5_services.findings import normalize_result

    run.native_job_ref = accepted.native_job_ref
    detail, findings = normalize_result(run, "result", 1, result.result, datetime.now(UTC))
    assert detail.payload["evidence_ref"]["artifact_id"] == "readback-result"
    assert detail.payload["code_review"]["verification"]["status"] == "unqualified"
    assert len(findings) == 1 and findings[0].kind == "code_change_risk"
    assert findings[0].payload["evidence"] == [detail.payload["evidence_ref"]]
    assert detail.payload["native_execution_id"] == "execution"
    if not task_has_execution:
        assert "executionId" not in result.result["task"]  # Keep the original provider evidence intact.
        proof = result.result["execution_lookup"]
        proof["task_id"] = "another-task"
        with pytest.raises(ValueError, match="differs from accepted native task"):
            normalize_result(run, "result", 1, result.result, datetime.now(UTC))
        proof["task_id"] = "task"
    result.result["review_request"] = {**result.result["review_request"], "head_revision": "d" * 40}
    with pytest.raises(ValueError, match="differs from accepted native task"):
        normalize_result(run, "result", 1, result.result, datetime.now(UTC))


@pytest.mark.parametrize("pages", [
    [{"executions": []}],
    [{"executions": [{"agentSpaceId": "space", "executionId": value, "agentSubTask": "release_readiness_review"} for value in ("first", "second")]}],
    [{"executions": [{"agentSpaceId": "foreign", "executionId": "execution", "agentSubTask": "release_readiness_review"}]}],
    [{"executions": [{"agentSpaceId": "space", "executionId": "execution", "agentSubTask": True}]}],
    [{"executions": [{"agentSpaceId": "space", "executionId": "execution", "parentExecutionId": False}]}],
    [{"executions": [{"agentSpaceId": "space", "executionId": "execution", "agentSubTask": "release_readiness_review", "parentExecutionId": "other"}]}],
    [{"executions": [{"agentSpaceId": "space", "executionId": "execution", "agentSubTask": "release_readiness_review"}], "nextToken": "more"}],
    [{"executions": []}, {"executions": [{"agentSpaceId": "space", "executionId": "execution", "agentSubTask": "release_readiness_review"}]}],
])
def test_optional_execution_lookup_never_collects_ambiguous_foreign_or_incomplete_evidence(pages):
    task = {"agentSpaceId": "space", "taskId": "task"}
    proof = {"agent_space_id": "space", "task_id": "task", "pages": pages}
    with pytest.raises(ValueError, match="execution_unverified"):
        review_execution(task, proof)


async def test_execution_fallback_refuses_multiple_native_executions_before_fetching_any_report():
    *_, identity, run, attempt = context()
    class Native:
        def list_executions(self, **args):
            assert args["agentSpaceId"] == "space" and args["taskId"] == "task"
            return {"executions": [{"agentSpaceId": "space", "executionId": value, "agentSubTask": "release_readiness_review"}
                                    for value in ("first", "second")]}
        def list_journal_records(self, **args):
            pytest.fail("No report may be selected from ambiguous native executions")
    result = await ReleaseReadinessAdapter()._collect_code_review(
        run, Native(), {"agentSpaceId": "space", "taskId": "task", "status": "COMPLETED"}, {"record_id": "task"})
    assert result.classification == "unknown" and result.result is None


def test_optional_execution_lookup_uses_pinned_sdk_string_subtask_and_parent_contract():
    from botocore.exceptions import ParamValidationError
    from botocore.session import Session
    from botocore.validate import validate_parameters

    model = Session().get_service_model("devops-agent")
    output = model.operation_model("ListExecutions").output_shape
    summary = output.members["executions"].member
    assert summary.members["agentSubTask"].type_name == "string"
    assert summary.members["parentExecutionId"].type_name == "string"
    assert "parentExecutionId" not in summary.required_members
    task_shape = model.operation_model("GetBacklogTask").output_shape.members["task"]
    assert "executionId" not in task_shape.required_members
    task = {"agentSpaceId": "space", "taskId": "task"}
    execution = {"agentSpaceId": "space", "executionId": "execution",
                 "agentSubTask": "release_readiness_review", "executionStatus": "STOPPED",
                 "createdAt": datetime.now(UTC), "updatedAt": datetime.now(UTC)}
    page = {"executions": [execution]}
    validate_parameters(page, output)
    proof = {"agent_space_id": "space", "task_id": "task", "pages": [page]}
    assert review_execution(task, proof) == "execution"
    execution["agentSubTask"] = False
    with pytest.raises(ParamValidationError):
        validate_parameters(page, output)
    with pytest.raises(ValueError, match="execution_unverified"):
        review_execution(task, proof)
    execution.pop("agentSubTask")  # The label is not the task/execution identity authority.
    assert review_execution(task, proof) == "execution"
    execution["parentExecutionId"] = "another-execution"
    with pytest.raises(ValueError, match="execution_unverified"):
        review_execution(task, proof)
