import base64
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.task_gitlab_connection import TaskGitlabClient
from src.agentauth.task_release_gitlab import observe_gitlab_repair, transport_inputs
from src.agentauth.task_release_provider import dispatch_release, inspect_release
from src.agentauth.task_repository_scope import object_sha
from src.orchestration.delivery_contract import DeliveryContract
from tests.agentauth import test_task_tool_authorization
from tests.agentauth.test_task_release_provider import DISPATCH_SHA, RELEASE, REPOSITORY, SOURCE_SHA
from tests.agentauth.test_task_release_settings import RELEASE_CONTRACT

authority = test_task_tool_authorization.authority


@pytest.fixture
def native(monkeypatch):
    release = deepcopy(RELEASE)
    release["pipeline"].update(workflow_id=".gitlab-ci.yml", release_contract=deepcopy(RELEASE_CONTRACT), component_id="api")
    repository = deepcopy(REPOSITORY)
    repository["binding"]["provider"] = "gitlab"
    source = b"release:\n  script: ./release.sh\n  artifacts:\n    paths: [delivery.json]\n"
    state = SimpleNamespace(
        status="success",
        dispatched=False,
        unknown=False,
        head=DISPATCH_SHA,
        report=True,
        pipeline_source="api",
        approvals=True,
        merged=False,
        checks="success",
        input_override={},
        requests=[],
        correlation="task-123",
    )
    binding = SimpleNamespace(instance="https://gitlab.example.test", project_id=123, repo="example/release")

    def pipeline():
        return {"id": 456, "project_id": 123, "sha": DISPATCH_SHA, "source": state.pipeline_source, "ref": "main", "status": state.status}

    def job():
        return {
            "id": 12,
            "name": "integration",
            "pipeline": {"id": 456},
            "commit": {"id": DISPATCH_SHA},
            "allow_failure": False,
            "status": state.status,
            "artifacts_file": {"filename": "artifacts.zip"},
        }

    receipt = {"number": 21, "provider_head": "d" * 40, "branch": "task-repair", "url": binding.instance + "/example/release/-/merge_requests/21"}

    def respond(request):
        state.requests.append(request)
        path = request.url.path.removeprefix("/api/v4/projects/123")
        if path == "/":
            value = {"id": 123, "path_with_namespace": binding.repo, "archived": False, "default_branch": "main", "ci_config_path": ".gitlab-ci.yml"}
        elif path == "/repository/branches/main":
            value = {"name": "main", "commit": {"id": state.head}}
        elif path == "/repository/files/.gitlab-ci.yml":
            value = {
                "file_path": ".gitlab-ci.yml",
                "encoding": "base64",
                "size": len(source),
                "blob_id": object_sha("blob", source),
                "commit_id": request.url.params["ref"],
                "content": base64.b64encode(source).decode(),
            }
        elif path == "/pipeline":
            assert request.method == "POST"
            body = json.loads(request.content)
            assert body["ref"] == "main"
            assert {item["key"]: item["value"] for item in body["variables"]} == transport_inputs(release, state.correlation, DISPATCH_SHA)
            state.dispatched = True
            if state.unknown:
                raise httpx.ReadTimeout("fixture lost dispatch acknowledgment")
            value = pipeline()
        elif path == "/pipelines":
            value = [{"id": 789}] if request.url.params.get("sha") == "c" * 40 else [pipeline()] if state.dispatched else []
        elif path == "/pipelines/456":
            value = pipeline()
        elif path == "/pipelines/456/variables":
            value = [
                {"key": key, "value": value}
                for key, value in (transport_inputs(release, state.correlation, DISPATCH_SHA) | state.input_override).items()
            ]
        elif path == "/pipelines/456/jobs":
            value = [job()]
        elif path == "/jobs/12/trace":
            return httpx.Response(200, text="ERROR: integration failed token=private-token")
        elif path == "/jobs/12/artifacts/delivery.json":
            if not state.report:
                return httpx.Response(404)
            value = {
                "schema_version": 2,
                "contract_digest": DeliveryContract.model_validate(RELEASE_CONTRACT).digest,
                "correlation": state.correlation,
                "repository_id": 123,
                "run_id": 456,
                "run_attempt": 1,
                "workflow_path": ".gitlab-ci.yml",
                "workflow_revision": DISPATCH_SHA,
                "source_revision": SOURCE_SHA,
                "actual_revision": SOURCE_SHA,
                "account_id": "000000000000",
                "region": "us-east-1",
                "resource_kind": RELEASE_CONTRACT["resource_kind"],
                "resource_id": RELEASE_CONTRACT["resource_id"],
                "component": "api",
                "checks": [{"id": name, "outcome": "passed", "evidence_ref": "gitlab/job/12"} for name in RELEASE_CONTRACT["required_checks"]],
                "cleanup": "not_required",
                "produced_at": "2026-11-30T00:00:00Z",
            }
        elif path == "/merge_requests/21":
            value = {
                "id": 100,
                "iid": 21,
                "project_id": 123,
                "source_project_id": 123,
                "target_project_id": 123,
                "sha": receipt["provider_head"],
                "source_branch": receipt["branch"],
                "target_branch": "main",
                "state": "merged" if state.merged else "opened",
                "draft": False,
                "web_url": receipt["url"],
                "author": {"id": 11},
                "detailed_merge_status": "mergeable",
                "merge_commit_sha": "c" * 40 if state.merged else None,
            }
        elif path == "/merge_requests/21/approvals":
            value = {"approved_by": [{"user": {"id": 22}}] if state.approvals else [], "approvals_left": 0 if state.approvals else 1}
        elif path == "/merge_requests/21/approval_state":
            value = {"rules": [{"approvals_required": 1, "approved": state.approvals}]}
        elif path == "/approvals":
            value = {"reset_approvals_on_push": True}
        elif path == "/pipelines/789":
            value = {"id": 789, "project_id": 123, "sha": "c" * 40, "source": "push", "ref": "main", "status": state.checks}
        elif path == "/pipelines/789/jobs":
            value = [
                {"id": 13, "name": "integration", "pipeline": {"id": 789}, "commit": {"id": "c" * 40}, "allow_failure": False, "status": state.checks}
            ]
        else:
            raise AssertionError(path)
        return httpx.Response(200, json=value)

    @asynccontextmanager
    async def client(**kwargs):
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as provider:
            yield TaskGitlabClient(binding, {"token": "private-token"}, kwargs["reauthorize"], provider)

    monkeypatch.setattr("src.agentauth.task_release_gitlab.task_client", client)
    arguments = dict(db=None, tenant="tenant", release=release, repository=repository, reauthorize=AsyncMock())
    return state, arguments, receipt


@pytest.mark.asyncio
async def test_native_success_uses_selected_pipeline_revision_and_delivery_report(native):
    state, arguments, _ = native
    preflight = await inspect_release(**arguments, correlation="task-123")
    await dispatch_release(**arguments, preflight=preflight, correlation="task-123")
    state.head = "f" * 40
    observed = await inspect_release(**arguments, correlation="task-123", journal={"binding": preflight, "observed": {"run_id": 456}})
    assert observed["observed_run"]["revision_evidence"]["status"] == "verified"
    assert observed["observed_run"]["delivery_evidence"]["status"] == "workflow_verified"
    assert observed["observed_run"]["verification"] == "unverified"
    state.report = False
    missing = await inspect_release(**arguments, correlation="task-123", journal={"binding": preflight, "observed": {"run_id": 456}})
    assert missing["observed_run"]["revision_evidence"]["status"] == "missing_report"


@pytest.mark.asyncio
async def test_native_unknown_dispatch_reconciles_without_repeating_effect(native):
    from src.agentauth.github_provider import ProviderUnavailableError

    state, arguments, _ = native
    preflight = await inspect_release(**arguments, correlation="task-123")
    state.unknown = True
    with pytest.raises(ProviderUnavailableError):
        await dispatch_release(**arguments, preflight=preflight, correlation="task-123")
    observed = await inspect_release(**arguments, correlation="task-123", journal={"binding": preflight})
    assert observed["observed_run"]["run_id"] == 456
    assert len([request for request in state.requests if request.method == "POST"]) == 1


@pytest.mark.asyncio
async def test_native_revocation_at_dispatch_boundary_is_proven_unsent(native):
    state, arguments, _ = native
    preflight = await inspect_release(**arguments, correlation="task-123")
    state.requests.clear()

    async def authorize():
        if len(state.requests) == 4:
            raise OperationRefusedError("revoked before write")

    arguments["reauthorize"] = authorize
    effect = Mock()
    with pytest.raises(OperationRefusedError, match="revoked before write"):
        await dispatch_release(**arguments, preflight=preflight, correlation="task-123", on_effect=effect)
    effect.assert_not_called()
    assert not any(request.method == "POST" for request in state.requests)


@pytest.mark.asyncio
async def test_native_repair_reads_diagnostics_and_requires_approval_and_merged_checks(native):
    state, arguments, receipt = native
    state.dispatched, state.status = True, "failed"
    observation = await inspect_release(**arguments, correlation="task-123")
    assert observation["observed_run"]["diagnostics"]["status"] == "observed"
    assert "private-token" not in observation["observed_run"]["diagnostics"]["excerpt"]
    approved = await observe_gitlab_repair(**arguments, receipt=receipt)
    assert approved["approval_gate"] == "policy_observed"
    state.approvals = False
    assert (await observe_gitlab_repair(**arguments, receipt=receipt))["approval"] == "unverified"
    state.approvals, state.merged = True, True
    merged = await observe_gitlab_repair(**arguments, receipt=receipt)
    assert merged["merged_revision_checks"]["status"] == "passed"
    assert merged["merged_revision_checks"]["revision"] == "c" * 40
    state.checks = "failed"
    assert (await observe_gitlab_repair(**arguments, receipt=receipt))["merged_revision_checks"]["status"] == "failed_or_pending"


@pytest.mark.asyncio
async def test_native_run_cannot_substitute_selected_inputs(native):
    state, arguments, _ = native
    state.dispatched = True
    state.input_override = {"adp_source_revision": "f" * 40}
    with pytest.raises(OperationRefusedError, match="inputs changed"):
        await inspect_release(**arguments, correlation="task-123")


@pytest.mark.parametrize("journey", ["success", "repair", "unknown", "preflight_refused"])
def test_native_task_entrypoints_dispatch_reconcile_and_retain_evidence(native, authority, monkeypatch, journey):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.agentauth import task_tool_routes as routes
    from src.agentauth.task_repository_policy import freeze_repository
    from src.agentauth.task_repository_publication import task_publication_branch
    from src.orchestration.environment_leases import LeaseOutcomeKind
    from src.products.delivery_profile import DeliveryPipeline
    from src.tasks.store import _deserialize, _protected_grant_digest
    from tests.agentauth.test_task_release_routes import release_authority

    state, arguments, receipt = native
    frozen, _ = release_authority(authority)
    frozen["pipeline"].update(arguments["release"]["pipeline"])
    frozen["pipeline"] = DeliveryPipeline.model_validate(frozen["pipeline"]).model_dump(mode="json")
    arguments["release"].update(deepcopy(frozen))
    binding = {
        **arguments["repository"]["binding"],
        "provider_instance": "https://gitlab.example.test",
        "connection_id": "gitlab:" + "a" * 64 + ":123",
    }
    repository = freeze_repository({"repository_binding": "app"}, {"repositories": {"app": binding}})
    authority.grant["repository_binding"] = repository
    authority.task["grant_digest"] = _protected_grant_digest(authority.grant)
    state.correlation = authority.identity.task_id
    state.status = "failed" if journey == "repair" else "success"
    state.unknown = journey == "unknown"
    rows = {}

    def write(**kwargs):
        row = _deserialize(kwargs["TransactItems"][0]["Put"]["Item"])
        rows[row["arrived_at"]] = row

    authority.repo._get.side_effect = lambda partition, key: rows.get(key)
    authority.repo._client = SimpleNamespace(transact_write_items=write)
    authority.repo.table_name = "task-records"
    authority.repo._authority_condition_checks = lambda **kwargs: []
    from datetime import UTC, datetime

    authority.repo._clock = lambda: datetime.now(UTC)
    physical = SimpleNamespace(
        canonical_key="v1:" + "f" * 64,
        account_id="000000000000",
        region="us-east-1",
        resource_kind=RELEASE_CONTRACT["resource_kind"],
        resource_id=RELEASE_CONTRACT["resource_id"],
        evidence=SimpleNamespace(verified_at="2026-11-30T00:00:00Z"),
    )
    lease = SimpleNamespace(
        canonical_target_key=physical.canonical_key,
        held=True,
        owner_org_id=authority.identity.tenant,
        owner_action_id="task:" + authority.identity.task_id,
        owner_generation=1,
    )
    db = SimpleNamespace(
        expire_all=lambda: None,
        commit=AsyncMock(),
        rollback=AsyncMock(),
        execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: None)),
    )
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.require_agent_transport] = lambda: None
    app.dependency_overrides[routes.get_db] = lambda: db
    monkeypatch.setattr(routes, "authenticate_task_attempt", AsyncMock(return_value=authority.identity))
    monkeypatch.setattr(routes, "get_task_agent_runtime", lambda: None)
    monkeypatch.setattr(routes, "task_runtime", lambda runtime: SimpleNamespace(repository=authority.repo))
    monkeypatch.setattr(routes, "TaskServicePolicyStore", lambda **kwargs: None)
    monkeypatch.setattr(routes, "require_current_owner", AsyncMock())
    monkeypatch.setattr(routes, "authorize_tool", lambda *args: {"task": authority.task})
    monkeypatch.setattr("src.agentauth.task_release_target.resolve_release_target", AsyncMock(return_value=physical))
    monkeypatch.setattr(
        "src.orchestration.environment_leases.acquire_lease", AsyncMock(return_value=SimpleNamespace(kind=LeaseOutcomeKind.APPLIED, lease=lease))
    )
    released = AsyncMock()
    if journey == "preflight_refused":
        monkeypatch.setattr(
            "src.agentauth.task_release_gitlab.dispatch_gitlab_release",
            AsyncMock(side_effect=OperationRefusedError("access revoked before provider write")),
        )
        monkeypatch.setattr("src.orchestration.environment_leases.release_lease", released)
    attempt = {
        "run": {key: getattr(authority.identity, key) for key in ("task_id", "invocation_id", "generation")},
        "runtime_attempt_id": authority.identity.runtime_attempt_id,
    }
    with TestClient(app) as client:
        dispatched = client.post(
            "/internal/v1/agent/task/release-dispatch",
            json={"schema_version": "1.0", "attempt": attempt, "operation_id": "send", "operation": "dispatch", "payload": {}},
        )
        assert dispatched.status_code == (409 if journey in {"unknown", "preflight_refused"} else 200), dispatched.text
        if journey == "preflight_refused":
            assert rows["RELEASE#DISPATCH_ABSENT#" + SOURCE_SHA]["reason"] == "provider_effect_not_started"
            released.assert_awaited_once()
            assert not any(request.method == "POST" for request in state.requests)
            return
        body = {"schema_version": "1.0", "attempt": attempt, "operation_id": "observe", "operation": "inspect", "payload": {}}
        observed = client.post("/internal/v1/agent/task/release-inspect", json=body)
        assert observed.status_code == 200, observed.text
        assert observed.json()["result"]["dispatch_reconciliation"]["run_id"] == 456
        if journey == "repair":
            assert "RELEASE#FAILURE#" + SOURCE_SHA in rows
            receipt.update(
                task_id=authority.identity.task_id,
                provider="gitlab",
                repository_id="123",
                source_revision=SOURCE_SHA,
                branch=task_publication_branch(authority.identity.task_id),
                state="open",
                draft=False,
            )
            rows["PUBLICATION#v1"] = {
                "operation_status": "confirmed",
                "binding": {"identity": {"task_id": authority.identity.task_id}, "repository_binding": repository},
                "result": receipt,
            }
            reviewed = client.post("/internal/v1/agent/task/release-inspect", json=body)
            assert reviewed.status_code == 200, reviewed.text
            assert "RELEASE#REPAIR_APPROVAL#" + SOURCE_SHA in rows
        else:
            assert rows["RELEASE#WORKFLOW_EVIDENCE#" + SOURCE_SHA]["observation"]["observed_run"]["verification"] == "verified"
    assert len([request for request in state.requests if request.method == "POST"]) == 1
