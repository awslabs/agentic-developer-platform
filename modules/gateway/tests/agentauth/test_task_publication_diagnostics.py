"""Provider failures retain bounded evidence, not authority to replay publication."""

# ruff: noqa: F811 -- imported pytest fixtures
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.admin.installations import resolver
from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.github_provider import ProviderFailure, ProviderRequestError, ProviderUnavailableError, WorkflowPermissionRequiredError
from src.agentauth.task_publication_diagnostics import failure_diagnostic
from src.agentauth.task_repository_publication import TaskChangeManifest, TaskGitHubPublication, publish_task_change
from src.tasks.store import TaskStoreError, _serialize
from tests.agentauth.test_task_publication_background import background  # noqa: F401
from tests.agentauth.test_task_publication_service import publication  # noqa: F401
from tests.agentauth.test_task_repository_policy import BINDING
from tests.agentauth.test_task_repository_publication import MANIFEST, TASK, publish, scope  # noqa: F401
from tests.tasks.test_store import client  # noqa: F401
from tests.tasks.test_store import concurrent_store as store  # noqa: F401

MESSAGE = "refusing to allow a GitHub App to create or update workflow `.github/workflows/private.yml` without `workflows` permission"
ROOT = "/repos/org/repo"
BRANCH = "adp-task-" + TASK.removeprefix("tsk_")


async def failed_call(response, *, method="POST", path=ROOT + "/git/refs", expect=(201,)):
    requests = []

    def handle(request):
        requests.append(request)
        if isinstance(response, Exception):
            raise response
        return response

    async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(handle)) as client:
        provider = TaskGitHubPublication(
            token="private-token",
            binding=BINDING,
            task_id=TASK,
            manifest=TaskChangeManifest.model_validate(MANIFEST),
            reauthorize=AsyncMock(),
            client=client,
        )
        with pytest.raises(OperationRefusedError) as raised:
            await provider._call(method, path, expect=expect)
    assert len(requests) == 1, "Provider diagnostics must not cause another request"
    return raised.value


@pytest.mark.parametrize(
    "method,path,stage",
    [
        ("POST", ROOT + "/git/refs", "ref_create"),
        ("PATCH", ROOT + "/git/refs/heads/" + BRANCH, "ref_update"),
    ],
)
async def test_exact_workflow_refusal_classifies_creation_and_assigned_update(method, path, stage):
    error = await failed_call(httpx.Response(403, json={"message": MESSAGE, "token": "private-token"}), method=method, path=path)
    assert isinstance(error, WorkflowPermissionRequiredError)
    assert failure_diagnostic(error) == {"stage": stage, "category": "workflows_permission_required", "http_status": 403}
    assert "private" not in str(error) and "private" not in json.dumps(failure_diagnostic(error))


@pytest.mark.parametrize(
    "status,message,method,path",
    [
        (401, MESSAGE, "POST", ROOT + "/git/refs"),
        (403, "Resource not accessible by integration", "POST", ROOT + "/git/refs"),
        (403, MESSAGE + " extra", "POST", ROOT + "/git/refs"),
        (403, MESSAGE, "POST", ROOT + "/git/blobs"),
        (403, MESSAGE, "PATCH", ROOT + "/git/refs/heads/other-branch"),
        (403, MESSAGE, "GET", ROOT + "/git/refs"),
        (403, MESSAGE, "POST", "/repos/other/repo/git/refs"),
    ],
)
async def test_workflow_prerequisite_is_never_inferred_from_generic_or_unassigned_failure(status, message, method, path):
    error = await failed_call(httpx.Response(status, json={"message": message}), method=method, path=path)
    assert not isinstance(error, WorkflowPermissionRequiredError)
    assert failure_diagnostic(error)["category"] in {"refused", "authentication_required"}


@pytest.mark.parametrize("method", ["POST", "PATCH", "PUT", "DELETE"])
@pytest.mark.parametrize("status", [200, 202, 204, 302, 400, 405, 418])
async def test_out_of_contract_mutation_response_is_unconfirmed_never_known_refusal(method, status):
    error = await failed_call(httpx.Response(status, json={"message": "private"}), method=method)
    assert isinstance(error, ProviderUnavailableError)
    assert error.failure == ProviderFailure("unexpected_response", status)


@pytest.mark.parametrize(
    "response,category,status",
    [
        (httpx.Response(404), "not_found", 404),
        (httpx.Response(409), "conflict", 409),
        (httpx.Response(422), "conflict", 422),
        (httpx.Response(429), "rate_limited", 429),
        (httpx.Response(403, json={"message": MESSAGE}, headers={"x-ratelimit-remaining": "0"}), "rate_limited", 403),
        (httpx.Response(503), "provider_unavailable", 503),
        (httpx.ReadTimeout("private URL and token"), "timeout", None),
        (httpx.ConnectError("private URL and token"), "transport_unavailable", None),
    ],
)
async def test_provider_response_and_transport_failures_have_fixed_diagnostics(response, category, status):
    error = await failed_call(response)
    assert failure_diagnostic(error) == {"stage": "ref_create", "category": category, "http_status": status}


async def test_ref_timeout_retains_diagnostics_and_prepared_tree_without_replay(scope):
    handle = scope.handle

    def timeout(request):
        if request.method == "POST" and request.url.path == ROOT + "/git/refs":
            scope.requests.append((request.method, request.url.path))
            raise httpx.ReadTimeout("private provider details")
        return handle(request)

    scope.handle = timeout
    with pytest.raises(ProviderUnavailableError) as raised:
        await publish(scope)
    assert raised.value.prepared_parent == MANIFEST["source_revision"]
    assert raised.value.prepared_tree == MANIFEST["tree"]
    assert failure_diagnostic(raised.value) == {"stage": "ref_create", "category": "timeout", "http_status": None}
    assert scope.requests.count(("POST", ROOT + "/git/refs")) == 1


@pytest.mark.parametrize("valid_headers", [True, False])
async def test_real_adapter_failure_persists_only_sanitized_diagnostic_and_never_relaunches(background, scope, valid_headers):
    b, s = background, background.s
    scope.branch_name = "adp-task-" + s.identity.task_id.removeprefix("tsk_")
    scope.owner.return_value = (SimpleNamespace(tenant_id=s.identity.tenant), resolver.OwnerState.RESOLVED)
    handle = scope.handle

    def refuse(request):
        if request.method == "POST" and request.url.path == ROOT + "/git/refs":
            scope.requests.append((request.method, request.url.path))
            return httpx.Response(
                403,
                json={"message": MESSAGE, "token": "private-token"},
                headers={
                    "x-github-request-id": "ABCD:12345:ABCDEF:12345678:ABCDEF12" if valid_headers else "private-token",
                    "x-accepted-github-permissions": "contents=write" if valid_headers else "contents=write;private-token",
                    "authorization": "Bearer private-token",
                },
            )
        return handle(request)

    async def publisher(**kwargs):
        async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(refuse)) as client:
            return await publish_task_change(db=None, provider_client=client, **kwargs)

    s.publisher.side_effect = publisher
    await s.service.request(s.identity, **b.parameters, **s.arguments)
    with pytest.raises(WorkflowPermissionRequiredError):
        await b.launch.work[0][1]()
    row = s.service.read(s.identity)
    assert row["operation_status"] == "unknown" and row["automatic_replay_permitted"] is False
    expected = {"stage": "ref_create", "category": "workflows_permission_required", "http_status": 403}
    if valid_headers:
        expected["response"] = {"request_id": "ABCD:12345:ABCDEF:12345678:ABCDEF12", "accepted_permissions": "contents=write"}
    assert row["failure_diagnostic"] == expected
    assert "private" not in json.dumps(row)
    from src.tasks import publication_status

    native = s.service.repository.read_task(s.identity.task_id)
    assert "repository_binding" not in native, "Native META holds only the protected grant digest"
    record = s.artifacts.load_task(task_id=s.identity.task_id)
    projected = publication_status.snapshot(s.artifacts, record)
    assert projected["status"] == "available"
    assert projected["failure_diagnostic"] == row["failure_diagnostic"]
    assert scope.token.await_args.kwargs["permissions"] == {"contents": "write", "pull_requests": "write", "metadata": "read"}
    with pytest.raises(TaskStoreError, match="do not replay"):
        await s.service.request(s.identity, **b.parameters, **s.arguments)
    assert len(b.launch.work) == 1 and scope.requests.count(("POST", ROOT + "/git/refs")) == 1
    assert not any(method == "POST" and path == ROOT + "/pulls" for method, path in scope.requests)


@pytest.mark.parametrize("changed", ["owner", "confirmed", "digest"])
async def test_unknown_diagnostic_cannot_modify_a_replaced_or_confirmed_journal(background, changed):
    b, s = background, background.s
    await s.service.request(s.identity, **b.parameters, **s.arguments)
    original = s.service.read(s.identity)
    replacement = deepcopy(original)
    if changed == "owner":
        replacement["owner_token"] = "replacement"
    elif changed == "confirmed":
        replacement.update(operation_status="confirmed", result=s.result)
    else:
        replacement["request_digest"] = "0" * 64
    s.service.repository._client.put_item(TableName=s.service.repository.table_name, Item=_serialize(replacement))
    s.service._unknown(s.identity, original, RuntimeError("private details"))
    assert s.service.read(s.identity) == replacement


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("private provider URL and body"),
        ProviderRequestError("private", failure=ProviderFailure("private")),
        ProviderRequestError("private", failure=ProviderFailure("refused", True)),
    ],
)
def test_untyped_or_invalid_metadata_cannot_escape_the_diagnostic_allowlist(error):
    assert failure_diagnostic(error) == {"stage": "publication", "category": "unclassified", "http_status": None}
