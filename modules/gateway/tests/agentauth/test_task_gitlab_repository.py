"""GitLab uses the same Task boundaries: pinned source, validated tree, native CI."""

import base64
import gzip
import io
import json
import tarfile
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.agentauth import task_gitlab_connection as connections
from src.agentauth import task_repository_publication as publication
from src.agentauth import task_repository_source as source
from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.task_gitlab_source import checked_archive
from src.agentauth.task_repository_policy import freeze_repository
from src.agentauth.task_repository_scope import Entry, object_sha, projection

TASK = "tsk_12345678-1234-4234-8234-123456789abc"
BASE, HEAD, LOCAL = "a" * 40, "b" * 40, "c" * 40
INSTANCE, REPO = "https://gitlab.example.test/gitlab", "tenant/product/app"
BINDING = {
    "provider": "gitlab",
    "provider_instance": INSTANCE,
    "connection_id": "gitlab:" + "d" * 64 + ":8",
    "repository_id": "8",
    "repository": REPO,
    "base_branch": "main",
    "source_revision": BASE,
}
FROZEN = {"alias": "application", "binding": BINDING}
OLD, NEW = b"const old = true;\n", b"const validated = true;\n"


def entries(data):
    return {"app.js": Entry("100644", object_sha("blob", data))}


def archive(data, *, path="source/app.js", kind=tarfile.REGTYPE, mode=0o644):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        info = tarfile.TarInfo(path)
        info.mode, info.size, info.type = mode, len(data), kind
        tar.addfile(info, io.BytesIO(data))
    return gzip.compress(out.getvalue(), mtime=0)


@pytest.fixture
async def remote(monkeypatch):
    reg = SimpleNamespace(instance=INSTANCE, project_id=8, repo=REPO, model_dump=lambda **_: {})
    resolve = AsyncMock(return_value=reg)
    monkeypatch.setattr(connections, "resolve_connection", resolve)
    monkeypatch.setattr(connections, "project_credential", lambda _: {"token": "private-fixture"})
    state = SimpleNamespace(
        requests=[], heads={"main": BASE}, mr=None, moves=False, wrong_tree=False, archive=archive(OLD), resolve=resolve, authorize=AsyncMock()
    )
    project = {"id": 8, "path_with_namespace": REPO, "archived": False, "ci_config_path": None}

    def handle(request):
        state.requests.append(request)
        assert request.headers["private-token"] == "private-fixture"
        path = request.url.path.removeprefix("/gitlab/api/v4/projects/8")
        if request.method == "GET":
            if path == "/":
                result = project
            elif path.startswith("/repository/branches/"):
                name = path.removeprefix("/repository/branches/")
                if name not in state.heads:
                    return httpx.Response(404)
                result = {"name": name, "commit": {"id": state.heads[name]}}
            elif path == "/repository/tree":
                content = NEW if request.url.params["ref"] == HEAD and not state.wrong_tree else OLD
                result = [{"path": "app.js", "id": object_sha("blob", content), "mode": "100644", "type": "blob"}]
            elif path.startswith("/repository/commits/"):
                revision = path.rsplit("/", 1)[1]
                result = {"id": revision, "parent_ids": [BASE] if revision == HEAD else [], "message": getattr(state, "message", "original")}
            elif path == "/repository/archive.tar.gz":
                return httpx.Response(200, content=state.archive)
            elif path == "/repository/files/app.js":
                result = {"blob_id": object_sha("blob", OLD), "commit_id": BASE, "last_commit_id": BASE}
            elif path == "/merge_requests":
                result = [state.mr] if state.mr else []
            elif path == "/merge_requests/1":
                result = state.mr
            else:
                raise AssertionError(path)
        elif request.method == "POST":
            body = json.loads(request.content)
            if path == "/repository/branches":
                assert body["branch"] not in state.heads
                state.heads[body["branch"]] = body["ref"]
                if state.moves:
                    state.heads["main"] = "e" * 40
                result = {"name": body["branch"], "commit": {"id": body["ref"]}}
            elif path == "/repository/commits":
                assert body["force"] is False
                assert body["actions"] == [
                    {
                        "action": "update",
                        "file_path": "app.js",
                        "last_commit_id": BASE,
                        "encoding": "base64",
                        "content": base64.b64encode(NEW).decode(),
                    }
                ]
                state.heads[body["branch"]], state.message = HEAD, body["commit_message"]
                result = {"id": HEAD}
            elif path == "/merge_requests":
                state.mr = {
                    "id": 101,
                    "iid": 1,
                    "project_id": 8,
                    "source_project_id": 8,
                    "target_project_id": 8,
                    "sha": HEAD,
                    "state": "opened",
                    "draft": False,
                    "source_branch": body["source_branch"],
                    "target_branch": body["target_branch"],
                    "description": body["description"],
                    "web_url": f"{INSTANCE}/{REPO}/-/merge_requests/1",
                }
                result = state.mr
            else:
                raise AssertionError(path)
        else:
            raise AssertionError(request.method)
        return httpx.Response(200 if request.method == "GET" else 201, json=result, headers={"X-Next-Page": ""})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        state.client = client
        yield state


async def fetch(remote, **kwargs):
    return await source.fetch_task_source(
        db=None, tenant="tenant", frozen=FROZEN, reauthorize=remote.authorize, provider_client=remote.client, **kwargs
    )


def manifest():
    return {
        "schema_version": "1.0",
        "provider": "gitlab",
        "repository_id": "8",
        "repository": REPO,
        "source_revision": BASE,
        "local_head": LOCAL,
        "base_tree": projection(entries(OLD)),
        "tree": projection(entries(NEW)),
        "changes": [{"path": "app.js", "mode": "100644", "deleted": False, "content_base64": base64.b64encode(NEW).decode()}],
    }


async def publish(remote, value=None):
    return await publication.publish_task_change(
        db=None,
        tenant="tenant",
        task_id=TASK,
        frozen=FROZEN,
        manifest=value or manifest(),
        title="Validate imported state",
        body="One validated fix",
        reauthorize=remote.authorize,
        provider_client=remote.client,
    )


async def test_source_is_pinned_before_bytes_and_contains_only_verified_regular_files(remote):
    selected = AsyncMock()
    result = await fetch(remote, on_selected=selected)
    selected.assert_awaited_once_with(BASE)
    assert result.commit_sha == BASE
    with tarfile.open(fileobj=io.BytesIO(result.content), mode="r:gz") as tar:
        assert tar.getnames() == ["source/app.js"]
        assert tar.extractfile("source/app.js").read() == OLD
    assert all(request.method == "GET" for request in remote.requests)


async def test_moved_base_refuses_before_source_transfer(remote):
    remote.heads["main"] = HEAD
    with pytest.raises(OperationRefusedError, match="enrolled revision"):
        await fetch(remote)
    assert not any("archive" in request.url.path for request in remote.requests)


@pytest.mark.parametrize(
    "content",
    [archive(NEW), archive(OLD, path="source/../escape"), archive(OLD, kind=tarfile.SYMTYPE)],
    ids=["changed-blob", "path-traversal", "symlink"],
)
def test_archive_rejects_changed_blob_traversal_and_links(content):
    with pytest.raises(OperationRefusedError):
        checked_archive(content, entries(OLD))


@pytest.mark.parametrize("git_mode,archive_mode", [("100644", 0o664), ("100755", 0o775)])
def test_native_archive_permissions_are_normalized_to_verified_git_mode(git_mode, archive_mode):
    files = {"app.js": Entry(git_mode, object_sha("blob", OLD))}
    result = checked_archive(archive(OLD, mode=archive_mode), files)
    with tarfile.open(fileobj=io.BytesIO(result), mode="r:gz") as tar:
        assert tar.getmember("source/app.js").mode == int(git_mode, 8) & 0o777
        assert tar.extractfile("source/app.js").read() == OLD


@pytest.mark.parametrize("git_mode,archive_mode", [("100644", 0o775), ("100755", 0o664), ("100644", 0o4664)])
def test_archive_cannot_change_git_executable_flag_or_add_special_bits(git_mode, archive_mode):
    with pytest.raises(OperationRefusedError):
        checked_archive(archive(OLD, mode=archive_mode), {"app.js": Entry(git_mode, object_sha("blob", OLD))})


async def test_publish_and_observe_map_validated_tree_to_native_merge_request(remote):
    result = await publish(remote)
    assert result["provider_head"] == HEAD and result["local_head"] == LOCAL
    assert result["url"] == f"{INSTANCE}/{REPO}/-/merge_requests/1"
    before = len([r for r in remote.requests if r.method != "GET"])
    assert (
        await publication.observe_task_change(
            db=None, tenant="tenant", task_id=TASK, frozen=FROZEN, receipt=result, reauthorize=remote.authorize, provider_client=remote.client
        )
        == result
    )
    assert len([r for r in remote.requests if r.method != "GET"]) == before == 3


async def test_existing_task_branch_is_never_adopted_or_overwritten(remote):
    remote.heads[publication.task_publication_branch(TASK)] = BASE
    with pytest.raises(OperationRefusedError, match="already exists"):
        await publish(remote)
    assert all(r.method == "GET" for r in remote.requests)


async def test_invalid_validated_tree_never_creates_a_branch(remote):
    value = manifest()
    value["tree"] = BASE
    with pytest.raises(OperationRefusedError, match="validated tree"):
        await publish(remote, value)
    assert all(r.method == "GET" for r in remote.requests)


@pytest.mark.parametrize("change", ["moves", "wrong_tree"])
async def test_base_race_or_remote_tree_mismatch_never_opens_mr(remote, change):
    setattr(remote, change, True)
    with pytest.raises(OperationRefusedError):
        await publish(remote)
    assert remote.mr is None


async def test_revocation_before_transfer_stops_without_exposing_credentials(remote):
    remote.authorize.side_effect = OperationRefusedError("revoked")
    with pytest.raises(OperationRefusedError, match="revoked"):
        await fetch(remote)
    assert remote.requests == []


def test_gitlab_policy_requires_registered_instance_and_preserves_full_snapshot_pin():
    assert freeze_repository({"repository_binding": "application"}, {"repositories": {"application": BINDING}}) == FROZEN
    for changes in (
        {"provider_instance": "http://untrusted"},
        {"connection_id": "arbitrary"},
        {"provider_instance": None},
        {"path_prefixes": ["app.js"]},
    ):
        with pytest.raises(ValueError):
            freeze_repository({"repository_binding": "application"}, {"repositories": {"application": {**BINDING, **changes}}})


async def test_cross_tenant_or_unregistered_repository_cannot_resolve(monkeypatch):
    registration = SimpleNamespace(source="gitlab", tenant_id="other", instance=INSTANCE, project_id=8, repo=REPO, personas={"agent-codex-developer"})
    monkeypatch.setattr(connections, "root_bindings", lambda: [registration])
    with pytest.raises(OperationRefusedError, match="not registered"):
        await connections.resolve_connection(None, "tenant", BINDING)


@pytest.mark.parametrize(
    "actor", [None, SimpleNamespace(account_type="service", org_id="tenant"), SimpleNamespace(account_type="human", org_id="other")]
)
async def test_merge_never_uses_an_unverified_owner(actor):
    with pytest.raises(OperationRefusedError, match="human owner"):
        async with connections.merge_client(db=None, tenant="tenant", binding=BINDING, actor=actor, reauthorize=AsyncMock()):
            pytest.fail("Unverified owner received a provider client")


async def test_merge_uses_owner_oauth_and_revokes_without_exposing_bot_credentials(monkeypatch):
    from src.gitlab import managed_source

    actor = SimpleNamespace(account_type="human", org_id="tenant")
    registration = SimpleNamespace(instance=INSTANCE, project_id=8, repo=REPO, product_id="product", adp_project_id="project")
    connection = SimpleNamespace(instance_url=INSTANCE)
    resolve = AsyncMock(return_value=connection)
    monkeypatch.setattr(connections, "resolve_connection", AsyncMock(return_value=registration))
    monkeypatch.setattr(managed_source, "resolve", resolve)
    monkeypatch.setattr(managed_source, "validate_repository", lambda *args: None)
    bot = AsyncMock(side_effect=AssertionError("Merge must not mint a bot credential"))
    monkeypatch.setattr(connections, "project_credential", bot)
    revoked = []

    def handle(request):
        assert request.headers["Authorization"] == "Bearer owner-fixture"
        assert "private-token" not in request.headers
        return httpx.Response(200, json={"id": 8, "path_with_namespace": REPO})

    @asynccontextmanager
    async def oauth(current):
        assert current is connection
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                yield client, {"Authorization": "Bearer owner-fixture"}
        finally:
            revoked.append(True)

    monkeypatch.setattr(managed_source, "native_oauth", oauth)
    async with connections.merge_client(db=None, tenant="tenant", binding=BINDING, actor=actor, reauthorize=AsyncMock()) as api:
        assert (await api.get("/"))["id"] == 8
    assert revoked == [True]
    bot.assert_not_called()
