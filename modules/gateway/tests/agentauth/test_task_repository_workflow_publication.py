"""First publication authenticates inherited workflows before its only ref send."""

# ruff: noqa: F811 -- shared pytest fixture
import base64
from copy import deepcopy

import httpx
import pytest

from src.agentauth import task_repository_publication as publication
from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.task_publication_diagnostics import failure_diagnostic
from tests.agentauth.test_task_repository_scoped import TASK, fetch, provider, workspace  # noqa: F401

PHASE = "22222222-2222-5222-8222-222222222222"


@pytest.fixture
async def prepared(provider, tmp_path, monkeypatch):
    work = workspace(provider, await fetch(provider), tmp_path / "workspace")
    (work.root / "pkg/app/code.py").write_text("unsafe = False\n")
    provider.manifest = work.export_changes(expected_head=work.commit("Repair source")["localHead"])
    provider.calls.clear()
    provider.token.reset_mock()
    provider.permissions, provider.credentials, provider.at_mint = {}, [], []
    provider.race, provider.ref_failure = None, None

    async def mint(**kwargs):
        token = "publication-" + str(len(provider.permissions))
        provider.permissions[token] = kwargs["permissions"]
        provider.at_mint.append(list(provider.calls))
        if kwargs["permissions"].get("workflows") == "write" and provider.race == "after_mint":
            provider.branch = "f" * 40
        return token

    provider.token.side_effect = mint
    original = provider.handle

    def handle(request):
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        permissions = provider.permissions[token]
        method, path = request.method, request.url.path
        provider.credentials.append((method, path, permissions))
        if permissions.get("workflows") == "write":
            assert method == "POST" and path == "/repos/org/repo/git/refs"
        if method == "POST" and path.endswith("/git/refs"):
            if provider.branch is not None:
                return httpx.Response(422, json={"message": "Reference already exists"})
            if provider.ref_failure == "timeout":
                raise httpx.ReadTimeout("private response detail", request=request)
            if provider.ref_failure:
                return httpx.Response(provider.ref_failure, json={"message": "Resource not accessible by integration"})
        response = original(request)
        if method == "GET" and "/git/commits/" in path and not path.endswith(provider.revision):
            if provider.race == "branch":
                provider.branch = "f" * 40
            elif provider.race == "source":
                provider.default_head = "f" * 40
            elif provider.race == "pull":
                provider.pull = {"number": 8, "state": "closed", "head": {"repo": {"id": 987}}}
        return response

    client_type = httpx.AsyncClient

    def client(**kwargs):
        kwargs.setdefault("transport", httpx.MockTransport(handle))
        return client_type(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return provider


async def publish(s, *, operation_id=None, client=None):
    s.branch_name = publication.task_publication_branch(TASK, operation_id)
    return await publication.publish_task_change(
        db=None,
        tenant="tenant",
        task_id=TASK,
        frozen={"alias": "app", "binding": s.binding},
        manifest=s.manifest,
        title="Repair application",
        body="Fresh detached checks passed",
        reauthorize=s.authorize,
        provider_client=client,
        publication_operation_id=operation_id,
    )


@pytest.mark.parametrize("operation_id", [None, PHASE])
@pytest.mark.parametrize("injected_client", [False, True])
async def test_first_task_and_product_publication_use_workflow_token_only_for_assigned_ref(prepared, operation_id, injected_client):
    s = prepared
    if injected_client:
        async with httpx.AsyncClient(base_url="https://api.github.com", headers={"Authorization": "Bearer publication-0"}) as client:
            result = await publish(s, operation_id=operation_id, client=client)
            assert client.headers["authorization"] == "Bearer publication-0"
    else:
        result = await publish(s, operation_id=operation_id)
    assert result["provider_head"] == s.branch and result["tree"] == s.manifest["tree"]
    assert s.git("rev-parse", s.branch + ":.github/workflows") == s.git("rev-parse", s.revision + ":.github/workflows")
    assert s.permissions == {
        "publication-0": {"contents": "write", "pull_requests": "write", "metadata": "read"},
        "publication-1": {"contents": "write", "workflows": "write", "metadata": "read"},
    }
    ref_calls = [(method, path) for method, path, permissions in s.credentials if permissions.get("workflows") == "write"]
    assert ref_calls == [("POST", "/repos/org/repo/git/refs")]
    assert not any(token in str(result) for token in s.permissions)
    assert len([1 for method, path, _ in s.credentials if method == "POST" and path.endswith("/git/refs")]) == 1
    before_mint = s.at_mint[1]
    assert ("GET", "/git/trees/" + result["provider_tree"]) in before_mint
    assert ("GET", "/git/commits/" + s.branch) in before_mint
    assert all(not (method == "POST" and path.endswith("/git/refs")) for method, path in before_mint)
    assert s.authorize.await_count >= len(s.credentials)


@pytest.mark.parametrize("fault", ["sha", "tree", "parent", "message"])
async def test_prepared_commit_mismatch_stops_before_reference_token_or_send(prepared, fault):
    s = prepared

    def alter(method, path, result):
        if method == "GET" and path.startswith("/git/commits/") and not path.endswith(s.revision):
            if fault == "parent":
                result["parents"] = [{"sha": "f" * 40}]
            else:
                result[fault] = {"sha": "f" * 40} if fault == "tree" else "f" * 40
        return result

    s.fault = alter
    with pytest.raises(OperationRefusedError, match="Prepared commit"):
        await publish(s)
    assert len(s.permissions) == 1 and s.branch is None and s.pull is None


@pytest.mark.parametrize("fault", ["truncated", "wrong_hash", "malformed"])
async def test_incomplete_candidate_tree_cannot_grant_workflow_authority(prepared, fault):
    s = prepared

    def alter(method, path, result):
        # The initial scoped projection precedes commit creation. Corrupt only
        # the independently reread candidate root used for workflow authority.
        if method == "GET" and path.startswith("/git/trees/") and ("POST", "/git/commits") in s.calls:
            if fault == "truncated":
                result["truncated"] = True
            elif fault == "wrong_hash":
                result["tree"] = []
            else:
                result["tree"][0]["mode"] = "120001"
        return result

    s.fault = alter
    with pytest.raises(OperationRefusedError):
        await publish(s)
    assert len(s.permissions) == 1 and s.branch is None and s.pull is None


@pytest.mark.parametrize("race", ["branch", "source", "pull"])
async def test_reference_preflight_never_adopts_state_created_during_upload(prepared, race):
    s = prepared
    s.race = race
    with pytest.raises(OperationRefusedError):
        await publish(s)
    assert len(s.permissions) == 1
    assert not any(method == "POST" and path.endswith("/git/refs") for method, path, _ in s.credentials)


async def test_reference_race_after_token_mint_is_one_conditional_creation_without_overwrite(prepared):
    s = prepared
    s.race = "after_mint"
    with pytest.raises(OperationRefusedError):
        await publish(s)
    assert s.branch == "f" * 40 and s.pull is None
    assert [(method, path) for method, path, scope in s.credentials if scope.get("workflows")] == [("POST", "/repos/org/repo/git/refs")]


@pytest.mark.parametrize("fault", [403, 422, "timeout"])
async def test_refusal_or_uncertainty_never_causes_token_escalation_or_a_second_ref_send(prepared, fault):
    s = prepared
    s.ref_failure = fault
    with pytest.raises(OperationRefusedError) as raised:
        await publish(s)
    assert failure_diagnostic(raised.value)["stage"] == "ref_create"
    assert len(s.permissions) == 2
    assert len([1 for method, path, _ in s.credentials if method == "POST" and path.endswith("/git/refs")]) == 1
    assert s.branch is None and s.pull is None


async def test_revocation_after_mint_prevents_the_only_reference_send(prepared):
    s = prepared

    async def authorize():
        if any(permissions.get("workflows") for permissions in s.permissions.values()):
            raise OperationRefusedError("Revoked after reference token mint")

    s.authorize.side_effect = authorize
    with pytest.raises(OperationRefusedError, match="Revoked after"):
        await publish(s)
    assert len(s.permissions) == 2 and s.branch is None
    assert not any(method == "POST" and path.endswith("/git/refs") for method, path, _ in s.credentials)


@pytest.mark.parametrize("path", [".github", ".github/workflows", ".GITHUB/WORKFLOWS", ".github/workflows/build.yml"])
async def test_workflow_files_and_ancestor_replacement_are_rejected_before_mint(prepared, path):
    s = prepared
    s.manifest["changes"][0]["path"] = path
    with pytest.raises(ValueError):
        await publish(s)
    assert s.permissions == {} and s.credentials == []


def full_tree(s, changes, tmp_path):
    base = s.git("rev-parse", s.revision + "^{tree}").decode().strip()
    index = tmp_path / "full-index"
    s.git("read-tree", base, index=index)
    records = bytearray()
    for change in changes:
        raw = base64.b64decode(change["content_base64"])
        blob = s.git("hash-object", "-w", "--stdin", content=raw).decode().strip()
        records.extend(f"{change['mode']} {blob}\t{change['path']}\0".encode())
    s.git("update-index", "-z", "--index-info", content=bytes(records), index=index)
    return base, s.git("write-tree", index=index).decode().strip()


async def test_unscoped_publication_also_authenticates_unchanged_workflows(prepared, tmp_path):
    s = prepared
    s.manifest["base_tree"], s.manifest["tree"] = full_tree(s, s.manifest["changes"], tmp_path)
    s.binding.pop("path_prefixes")
    s.binding.pop("source_revision")
    result = await publish(s)
    assert result["tree"] == s.manifest["tree"]
    assert len(s.permissions) == 2
    assert s.git("rev-parse", s.branch + ":.github/workflows") == s.git("rev-parse", s.revision + ":.github/workflows")


async def test_provider_tree_with_unlisted_workflow_change_cannot_reach_a_ref(prepared, tmp_path):
    s = prepared
    changes = [
        *deepcopy(s.manifest["changes"]),
        {
            "path": ".github/workflows/build.yml",
            "mode": "100644",
            "deleted": False,
            "content_base64": base64.b64encode(b"unreviewed workflow\n").decode(),
        },
    ]
    s.manifest["base_tree"], s.manifest["tree"] = full_tree(s, changes, tmp_path)
    s.binding.pop("path_prefixes")
    s.binding.pop("source_revision")
    # A provider reply names a real but different Git object. Merely checking its
    # root SHA against the manifest must not confer workflow-write authority.
    s.fault = lambda method, path, result: {"sha": s.manifest["tree"]} if method == "POST" and path == "/git/trees" else result
    with pytest.raises(OperationRefusedError, match="workflow subtree"):
        await publish(s)
    assert len(s.permissions) == 1 and s.branch is None and s.pull is None
