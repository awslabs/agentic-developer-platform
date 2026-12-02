"""Real Git object hashing and mocked HTTP verify the narrowly scoped ref token."""

import base64
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.agentauth import task_repository_publication as publication
from src.agentauth import task_repository_ref_recovery as recovery
from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.task_repository_publication import TaskChangeManifest, task_publication_branch
from src.agentauth.task_repository_scope import Entry, object_sha, projection, tree_sha
from tests.agentauth.test_task_repository_policy import BINDING

TASK = "tsk_11111111-1111-4111-8111-111111111111"
PHASE = "22222222-2222-5222-8222-222222222222"
RECOVERY = "33333333-3333-5333-8333-333333333333"
SOURCE, REMOTE, LOCAL = (c * 40 for c in "abc")


@pytest.fixture
def provider(monkeypatch):
    trees, tokens = {}, {}
    state = SimpleNamespace(branch=None, pull=None, commit=None, calls=[], tokens=tokens, reads=0, fault=None, trees=trees)

    def tree(entries):
        sha = tree_sha(entries)
        trees[sha] = {
            "sha": sha,
            "truncated": False,
            "tree": [
                {
                    "path": name,
                    "mode": value.mode,
                    "sha": value.sha,
                    "type": "tree" if value.mode == "040000" else "blob",
                    **({"size": value.size} if value.size is not None else {}),
                }
                for name, value in entries.items()
            ],
        }
        return sha

    old, new = Entry("100644", object_sha("blob", b"old"), 3), Entry("100644", object_sha("blob", b"new"), 3)
    workflow = tree({"ci.yml": Entry("100644", object_sha("blob", b"trusted workflow"), 16)})
    github = tree({"workflows": Entry("040000", workflow)})
    source_tree = tree({"main.txt": old, ".github": Entry("040000", github)})
    candidate_tree = tree({"main.txt": new, ".github": Entry("040000", github)})
    state.source_tree, state.candidate_tree, state.workflow, state.tree = source_tree, candidate_tree, workflow, tree
    state.binding = {**BINDING, "source_revision": SOURCE, "path_prefixes": ["main.txt"]}
    state.manifest = {
        "schema_version": "1.0",
        "provider": "github",
        "repository_id": "456",
        "repository": "org/repo",
        "source_revision": SOURCE,
        "base_tree": projection({"main.txt": old}),
        "tree": projection({"main.txt": new}),
        "local_head": LOCAL,
        "changes": [{"path": "main.txt", "mode": "100644", "deleted": False, "content_base64": base64.b64encode(b"new").decode()}],
    }
    state.branch_name = task_publication_branch(TASK, PHASE)

    async def mint(**kwargs):
        token = "scoped-" + str(len(tokens))
        tokens[token] = kwargs["permissions"]
        return token

    state.mint = AsyncMock(side_effect=mint)
    state.authorize = AsyncMock()
    state.pre_ref = AsyncMock()
    monkeypatch.setattr(recovery, "installation_token", state.mint)
    monkeypatch.setattr(recovery, "authorize_source_connection", AsyncMock(return_value=123))

    def handle(request):
        method, path = request.method, request.url.path
        permissions = tokens[request.headers["authorization"].removeprefix("Bearer ")]
        state.calls.append((method, path, permissions))
        if permissions.get("workflows") == "write":
            assert method == "POST" and path == "/repos/org/repo/git/refs"
        if method != "GET":
            assert permissions.get("contents") == "write"
        data = json.loads(request.content) if request.content else None
        if path == "/repos/org/repo":
            return httpx.Response(200, json={"id": 456})
        if path == "/repos/org/repo/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "f" * 40 if state.fault == "source_moved" and state.commit else SOURCE}})
        if path == "/repos/org/repo/git/ref/heads/" + state.branch_name:
            return httpx.Response(404 if state.branch is None else 200, json={"object": {"sha": state.branch}})
        if path == "/repos/org/repo/git/commits/" + SOURCE:
            return httpx.Response(200, json={"sha": SOURCE, "tree": {"sha": source_tree}})
        if path.startswith("/repos/org/repo/git/trees/"):
            state.reads += 1
            value = deepcopy(trees[path.rsplit("/", 1)[1]])
            if state.fault == "truncated":
                value["truncated"] = True
            if state.fault == "wrong_hash":
                value["tree"] = []
            return httpx.Response(200, json=value)
        if path == "/repos/org/repo/git/commits" and method == "POST":
            assert data["tree"] == state.candidate_tree and data["parents"] == [SOURCE]
            assert data["message"].startswith("ADP-Publication-Ref-Recovery: " + RECOVERY + "\n\n")
            state.commit = {"sha": REMOTE, "tree": {"sha": state.candidate_tree}, "parents": [{"sha": SOURCE}], "message": data["message"]}
            if state.fault == "wrong_parent":
                state.commit["parents"] = [{"sha": "f" * 40}]
            if state.fault == "commit_visible_timeout":
                raise httpx.ReadTimeout("unknown commit", request=request)
            return httpx.Response(201, json=state.commit)
        if path == "/repos/org/repo/git/refs" and method == "POST":
            assert data == {"ref": "refs/heads/" + state.branch_name, "sha": REMOTE}
            if state.fault in {"ref_timeout", "ref_visible_timeout"}:
                if state.fault == "ref_visible_timeout":
                    state.branch = REMOTE
                raise httpx.ReadTimeout("unknown ref", request=request)
            state.branch = REMOTE
            return httpx.Response(201, json={"ref": data["ref"], "object": {"sha": REMOTE}})
        if path == "/repos/org/repo/git/commits/" + REMOTE:
            value = deepcopy(state.commit)
            if state.fault == "prepared_tree":
                value["tree"] = {"sha": "f" * 40}
            if state.fault == "prepared_marker":
                value["message"] = "Another recovery"
            return httpx.Response(200, json=value)
        if path == "/repos/org/repo/pulls" and method == "GET":
            return httpx.Response(200, json=[state.pull] if state.pull else [])
        if path == "/repos/org/repo/pulls" and method == "POST":
            assert permissions.get("workflows") is None and permissions.get("pull_requests") == "write"
            state.pull = {
                "number": 7,
                "html_url": "https://github.com/org/repo/pull/7",
                "state": "open",
                "draft": False,
                "head": {"ref": state.branch_name, "sha": REMOTE, "repo": {"id": 456}},
                "base": {"ref": "main"},
                "body": data["body"],
                "title": data["title"],
            }
            if state.fault == "pr_visible_timeout":
                raise httpx.ReadTimeout("unknown PR", request=request)
            return httpx.Response(201, json=state.pull)
        if path == "/repos/org/repo/pulls/7" and method == "GET":
            return httpx.Response(200, json=state.pull)
        raise AssertionError(f"Unexpected request {method} {path}")

    client_type = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(transport=httpx.MockTransport(handle), **kwargs))
    return state


async def recover(provider):
    return await recovery.recover_ref(
        db=None,
        tenant="tenant",
        task_id=TASK,
        frozen={"alias": "application", "binding": provider.binding},
        manifest=provider.manifest,
        title="Fix application",
        body="Retained validation passed",
        reauthorize=provider.authorize,
        pre_ref=provider.pre_ref,
        publication_operation_id=PHASE,
        recovery_operation_id=RECOVERY,
    )


async def test_ref_only_workflow_token_preserves_tree_parent_and_recovery_marker(provider):
    result = await recover(provider)
    assert result["ref_recovery_operation_id"] == RECOVERY and result["publication_operation_id"] == PHASE
    assert result["workflow_inheritance"]["workflow_tree"] == provider.workflow
    assert result["workflow_inheritance"]["candidate_tree"] == provider.candidate_tree
    writes = [(method, path) for method, path, _ in provider.calls if method != "GET"]
    assert writes == [("POST", "/repos/org/repo/git/commits"), ("POST", "/repos/org/repo/git/refs"), ("POST", "/repos/org/repo/pulls")]
    assert len(provider.tokens) == 3
    assert sum(path.endswith("/git/trees/" + provider.candidate_tree) for _, path, _ in provider.calls) == 1
    assert provider.tokens["scoped-0"] == {"contents": "read", "pull_requests": "read", "metadata": "read"}
    assert provider.tokens["scoped-2"] == {"contents": "write", "workflows": "write", "metadata": "read"}
    provider.pre_ref.assert_awaited_once()


async def test_scoped_source_uses_full_overlay_and_preserves_opaque_workflows(provider):
    provider.binding["path_prefixes"] = ["main.txt"]
    old, new = Entry("100644", object_sha("blob", b"old"), 3), Entry("100644", object_sha("blob", b"new"), 3)
    provider.manifest.update(base_tree=projection({"main.txt": old}), tree=projection({"main.txt": new}))
    result = await recover(provider)
    assert result["tree"] == provider.manifest["tree"] and result["provider_tree"] == provider.candidate_tree
    assert result["workflow_inheritance"]["source_tree"] == provider.source_tree


@pytest.mark.parametrize("fault", ["truncated", "wrong_hash", "prepared_tree", "prepared_marker", "wrong_parent", "source_moved"])
async def test_invalid_or_changed_proof_never_mints_workflow_token(provider, fault):
    provider.fault = fault
    with pytest.raises(OperationRefusedError):
        await recover(provider)
    assert not any(scope.get("workflows") == "write" for scope in provider.tokens.values())
    assert provider.branch is None and provider.pull is None


async def test_different_complete_workflow_tree_blocks_before_any_write(provider):
    changed = provider.tree({"ci.yml": Entry("100644", object_sha("blob", b"authored workflow"), 17)})
    github = provider.tree({"workflows": Entry("040000", changed)})
    candidate = provider.tree({"main.txt": Entry("100644", object_sha("blob", b"new"), 3), ".github": Entry("040000", github)})
    manifest = TaskChangeManifest.model_validate({**provider.manifest, "base_tree": provider.source_tree, "tree": candidate})
    token = await provider.mint(permissions={"contents": "read"})
    with pytest.raises(OperationRefusedError, match="workflow subtree"):
        async with httpx.AsyncClient(base_url="https://api.github.com", headers={"Authorization": "Bearer " + token}) as client:
            reader = SimpleNamespace(repo="org/repo", _client=client, reauthorize=provider.authorize)
            await recovery.workflow_proof(reader, {}, manifest, manifest.file_changes())
    assert len(provider.tokens) == 1 and all(method == "GET" for method, _, _ in provider.calls)


@pytest.mark.parametrize("path", [".github", ".github/workflows", ".GitHub/WORKFLOWS", ".github/workflows/ci.yml"])
async def test_authored_workflow_and_ancestor_replacements_are_forbidden(provider, path):
    provider.manifest["changes"][0]["path"] = path
    with pytest.raises((ValueError, OperationRefusedError)):
        await recover(provider)
    assert not any(scope.get("contents") == "write" for scope in provider.tokens.values())
    assert provider.calls == []


@pytest.mark.parametrize("fault", ["ref_timeout", "ref_visible_timeout"])
async def test_ref_timeout_is_not_retried_and_does_not_create_pr(provider, fault):
    provider.fault = fault
    with pytest.raises(OperationRefusedError):
        await recover(provider)
    assert len([1 for method, path, _ in provider.calls if method == "POST" and path.endswith("/git/refs")]) == 1
    assert provider.pull is None


@pytest.mark.parametrize("fault", ["commit_visible_timeout", "pr_visible_timeout"])
async def test_other_lost_mutation_responses_never_replay(provider, fault):
    provider.fault = fault
    with pytest.raises(OperationRefusedError):
        await recover(provider)
    writes = [(method, path) for method, path, _ in provider.calls if method != "GET"]
    assert len(writes) == len(set(writes))
    assert provider.commit is not None
    assert (provider.branch is None) == (fault == "commit_visible_timeout")
    assert (provider.pull is None) == (fault == "commit_visible_timeout")


async def test_revocation_after_workflow_token_mint_prevents_ref_send(provider):
    async def authorize():
        if any(scope.get("workflows") == "write" for scope in provider.tokens.values()):
            raise OperationRefusedError("Revoked after mint")

    provider.authorize.side_effect = authorize
    with pytest.raises(OperationRefusedError, match="Revoked after mint"):
        await recover(provider)
    assert len(provider.tokens) == 3
    assert not any(method == "POST" and path.endswith("/git/refs") for method, path, _ in provider.calls)
    assert provider.branch is None and provider.pull is None


async def test_native_pre_ref_failure_stops_before_capability_mint(provider):
    provider.pre_ref.side_effect = OperationRefusedError("Publication became visible")
    with pytest.raises(OperationRefusedError, match="became visible"):
        await recover(provider)
    assert provider.commit is not None and provider.branch is None
    assert len(provider.tokens) == 2


@pytest.mark.parametrize("fault", [None, "marker", "tree", "parent"])
async def test_completion_observation_binds_recovered_provider_commit(provider, monkeypatch, fault):
    receipt = await recover(provider)
    monkeypatch.setattr(publication, "installation_token", provider.mint)
    monkeypatch.setattr(publication, "authorize_source_connection", AsyncMock(return_value=123))
    if fault == "marker":
        provider.commit["message"] = "Another recovery"
    elif fault == "tree":
        provider.commit["tree"] = {"sha": "f" * 40}
    elif fault == "parent":
        provider.commit["parents"] = [{"sha": "f" * 40}]

    async def observe():
        return await publication.observe_task_change(
            db=None,
            tenant="tenant",
            task_id=TASK,
            frozen={"alias": "application", "binding": provider.binding},
            receipt=receipt,
            reauthorize=provider.authorize,
            publication_operation_id=PHASE,
        )

    if fault:
        with pytest.raises(OperationRefusedError):
            await observe()
    else:
        assert await observe() == receipt
