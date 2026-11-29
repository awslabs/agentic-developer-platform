"""CI correction appends once to the original PR/MR using complete Git trees."""

import base64
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.agentauth import task_gitlab_connection as connections
from src.agentauth import task_repository_amendment as amendment
from src.agentauth import task_repository_publication as publication
from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.github_provider import ProviderUnavailableError
from src.agentauth.task_repository_policy import repository_digest
from src.agentauth.task_repository_scope import Entry, object_sha, projection
from tests.agentauth.test_task_repository_amendment import Repository

PARENT = "tsk_12345678-1234-4234-8234-123456789abc"
CHILD = "tsk_12345678-1234-4234-8234-123456789abd"
BASE, OLD, NEW, LOCAL = (c * 40 for c in "abcd")
BRANCH = publication.task_publication_branch(PARENT)
INITIAL = {"app.py": b"unsafe\n", "test.py": b"old test\n"}
REPAIRED = {"app.py": b"safe\n", "test.py": b"broken fixture\n"}
CORRECTED = {**REPAIRED, "test.py": b"correct fixture\n"}


def entries(files):
    return {p: Entry("100644", object_sha("blob", raw), len(raw)) for p, raw in files.items()}


@pytest.fixture(params=["github", "gitlab"])
async def remote(request, monkeypatch):
    provider = request.param
    binding = {
        "provider": provider,
        "connection_id": "installation:1",
        "repository_id": "8",
        "repository": "example/app",
        "base_branch": "main",
        "source_revision": BASE,
    }
    if provider == "gitlab":
        binding.update(provider_instance="https://gitlab.example.test/gitlab", connection_id="gitlab:" + "f" * 64 + ":8")
    if provider == "github":
        binding.pop("source_revision")
    frozen = {"alias": "app", "binding": binding}
    original = {
        "schema_version": "1.0",
        "task_id": PARENT,
        "provider": provider,
        "repository_id": "8",
        "source_revision": BASE,
        "local_head": "e" * 40,
        "tree": projection(entries(REPAIRED)),
        "provider_head": OLD,
        "branch": BRANCH,
        "number": 1,
        "url": publication.publication_url(binding, 1),
        "state": "open",
        "draft": False,
    }
    target = {
        "schema": "task-ci-repair-target/v1",
        "source_task_id": PARENT,
        "attempt_id": PARENT.removeprefix("tsk_"),
        "result_id": "result",
        "artifact_id": "patch",
        "publication": original,
        "source_completion_sha256": "1" * 64,
        "repository_sha256": repository_digest(frozen),
    }
    manifest = {
        "schema_version": "1.0",
        "provider": provider,
        "repository_id": "8",
        "repository": "example/app",
        "source_revision": BASE,
        "local_head": LOCAL,
        "base_tree": projection(entries(INITIAL)),
        "tree": projection(entries(CORRECTED)),
        "changes": [{"path": p, "mode": "100644", "deleted": False, "content_base64": base64.b64encode(b).decode()} for p, b in CORRECTED.items()],
    }
    state = SimpleNamespace(
        provider=provider,
        head=OLD,
        base=BASE,
        closed=False,
        writes=[],
        requests=[],
        race=False,
        lose_reply=False,
        wrong_parent=False,
        final=deepcopy(CORRECTED),
        frozen=frozen,
        target=target,
        manifest=manifest,
        authorize=AsyncMock(),
    )
    repo = Repository()
    repo.commit(BASE, INITIAL, "0" * 40)
    repo.commit(OLD, REPAIRED, BASE, f"ADP-Task: {PARENT}\nADP-Local-Commit: {'e' * 40}")

    def pull():
        if provider == "github":
            return {
                "number": 1,
                "html_url": original["url"],
                "state": "closed" if state.closed else "open",
                "draft": False,
                "head": {"ref": BRANCH, "sha": state.head, "repo": {"id": 8}},
                "base": {"ref": "main"},
                "body": f"<!-- adp-task:{PARENT} -->",
            }
        return {
            "id": 101,
            "iid": 1,
            "project_id": 8,
            "source_project_id": 8,
            "target_project_id": 8,
            "sha": state.head,
            "state": "closed" if state.closed else "opened",
            "draft": False,
            "source_branch": BRANCH,
            "target_branch": "main",
            "web_url": original["url"],
            "description": f"<!-- adp-task:{PARENT} -->",
        }

    def handle(req):
        state.requests.append(req)
        path = req.url.path.removeprefix("/gitlab/api/v4/projects/8")
        if req.method == "POST":
            body = json.loads(req.content)
            state.writes.append((path, body))
            if provider == "github":
                assert path == "/graphql"
                data = body["variables"]["input"]
                assert data["branch"] == {"repositoryNameWithOwner": "example/app", "branchName": BRANCH}
                assert data["expectedHeadOid"] == OLD
                assert data["fileChanges"] == {
                    "additions": [{"path": "test.py", "contents": base64.b64encode(CORRECTED["test.py"]).decode()}],
                    "deletions": [],
                }
                if state.race:
                    return httpx.Response(200, json={"errors": [{"message": "head changed"}]})
                message = data["message"]["headline"] + "\n\n" + data["message"]["body"]
            else:
                assert path == "/repository/commits" and body["branch"] == BRANCH and body["force"] is False
                assert body["actions"] == [
                    {
                        "action": "update",
                        "file_path": "test.py",
                        "last_commit_id": OLD,
                        "encoding": "base64",
                        "content": base64.b64encode(CORRECTED["test.py"]).decode(),
                    }
                ]
                message = body["commit_message"]
            repo.commit(NEW, state.final, "f" * 40 if state.race or state.wrong_parent else OLD, message)
            state.head = NEW
            if state.lose_reply:
                raise httpx.ReadTimeout("lost append reply")
            return httpx.Response(
                200 if provider == "github" else 201,
                json={"data": {"createCommitOnBranch": {"commit": {"oid": NEW}}}} if provider == "github" else {"id": NEW},
            )
        assert req.method == "GET", (req.method, path)
        if path in {"/repos/example/app", "/"}:
            result = {"id": 8, "path_with_namespace": "example/app", "archived": False, "ci_config_path": None}
        elif path in {"/repos/example/app/pulls/1", "/merge_requests/1"}:
            result = pull()
        elif path in {"/repos/example/app/pulls", "/merge_requests"}:
            result = [pull()]
        elif "/git/ref/heads/" in path or "/repository/branches/" in path:
            sha = state.base if path.endswith("/main") else state.head
            result = {"object": {"sha": sha}} if provider == "github" else {"name": path.rsplit("/", 1)[1], "commit": {"id": sha}}
        elif "/git/commits/" in path or "/repository/commits/" in path:
            value = repo.commits[path.rsplit("/", 1)[1]]
            result = (
                value
                if provider == "github"
                else {"id": value["sha"], "parent_ids": [p["sha"] for p in value["parents"]], "message": value["message"]}
            )
        elif "/git/trees/" in path:
            result = repo.trees[path.rsplit("/", 1)[1]]
        elif path == "/repository/tree":
            value = repo.commits[req.url.params["ref"]]
            result = [{"path": v["path"], "id": v["sha"], "mode": v["mode"], "type": v["type"]} for v in repo.trees[value["tree"]["sha"]]["tree"]]
        elif path.startswith("/repository/files/"):
            name, ref = path.removeprefix("/repository/files/"), req.url.params["ref"]
            value = next(v for v in repo.trees[repo.commits[ref]["tree"]["sha"]]["tree"] if v["path"] == name)
            result = {
                "blob_id": value["sha"],
                "commit_id": ref,
                "last_commit_id": ref,
                "encoding": "base64",
                "content": base64.b64encode(repo.blobs[value["sha"]]).decode(),
            }
        else:
            raise AssertionError(path)
        return httpx.Response(200, json=result, headers={"X-Next-Page": ""})

    for module in (publication, amendment):
        monkeypatch.setattr(module, "installation_token", AsyncMock(return_value="test-only"))
        monkeypatch.setattr(module, "authorize_source_connection", AsyncMock(return_value=1))
    monkeypatch.setattr(
        connections,
        "resolve_connection",
        AsyncMock(
            return_value=SimpleNamespace(instance=binding.get("provider_instance"), project_id=8, repo="example/app", model_dump=lambda **_: {})
        ),
    )
    monkeypatch.setattr(connections, "project_credential", lambda _: {"token": "test-only"})
    async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(handle)) as client:
        state.client = client
        yield state


async def publish(remote):
    return await publication.publish_task_change(
        db=None,
        tenant="tenant",
        task_id=CHILD,
        frozen=remote.frozen,
        manifest=remote.manifest,
        title="Correct fixture",
        body="Retain fixes",
        reauthorize=remote.authorize,
        repair_target=remote.target,
        provider_client=remote.client,
    )


async def test_append_keeps_same_mr_and_validated_tree(remote):
    result = await publish(remote)
    assert result["branch"] == BRANCH and result["number"] == 1 and result["task_id"] == CHILD
    assert result["provider_head"] == NEW and result["tree"] == projection(entries(CORRECTED))
    assert result["repair_target"] == remote.target and len(remote.writes) == 1
    assert (
        await publication.observe_task_change(
            db=None, tenant="tenant", task_id=CHILD, frozen=remote.frozen, receipt=result, reauthorize=remote.authorize, provider_client=remote.client
        )
        == result
    )
    assert len(remote.writes) == 1


@pytest.mark.parametrize("fault", ["head", "base", "closed", "tree", "authority", "workflow", "mode"])
async def test_bad_state_stops_before_append(remote, fault):
    if fault in {"head", "base"}:
        setattr(remote, fault, "f" * 40)
    elif fault == "closed":
        remote.closed = True
    elif fault == "tree":
        remote.manifest["tree"] = "f" * 40
    elif fault == "authority":
        remote.target["repository_sha256"] = "f" * 64
    elif fault == "mode":
        remote.manifest["changes"][0]["mode"] = "100755"
    else:
        remote.manifest["changes"].append({"path": ".gitlab-ci.yml", "mode": "100644", "deleted": False, "content_base64": "YQ=="})
    with pytest.raises((OperationRefusedError, ValueError, KeyError)):
        await publish(remote)
    assert remote.writes == []


@pytest.mark.parametrize("fault", ["race", "lose_reply", "wrong_parent", "wrong_tree"])
async def test_uncertain_append_never_certifies_or_replays(remote, fault):
    if fault == "wrong_tree":
        remote.final["app.py"] = b"unexpected\n"
    else:
        setattr(remote, fault, True)
    with pytest.raises((OperationRefusedError, ProviderUnavailableError)):
        await publish(remote)
    assert len(remote.writes) == 1
    if remote.head == NEW:
        with pytest.raises(OperationRefusedError):
            await publish(remote)
        assert len(remote.writes) == 1


def repaired_publication(frozen, original_task, published):
    """Confirmed destination for CI/merge regressions on a successor Task."""
    original = {
        "task_id": original_task,
        "branch": publication.task_publication_branch(original_task),
        "provider": frozen["binding"]["provider"],
        "repository_id": frozen["binding"]["repository_id"],
        "number": published["number"],
        "url": published["url"],
        "state": "open",
        "draft": False,
        "source_revision": BASE,
        "provider_head": OLD,
        "local_head": LOCAL,
        "tree": "f" * 40,
    }
    return {
        **published,
        "branch": original["branch"],
        "repair_target": {
            "schema": "task-ci-repair-target/v1",
            "source_task_id": original_task,
            "attempt_id": CHILD.removeprefix("tsk_"),
            "result_id": "result",
            "artifact_id": "patch",
            "publication": original,
            "source_completion_sha256": "1" * 64,
            "repository_sha256": repository_digest(frozen),
        },
    }
