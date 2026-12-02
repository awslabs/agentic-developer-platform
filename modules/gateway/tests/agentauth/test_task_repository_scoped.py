"""Real Git objects verify scoped archive, detached tree and provider overlay."""

import base64
import json
import os
import subprocess
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.admin.installations import resolver
from src.agentauth import task_repository_publication as publication
from src.agentauth import task_repository_scope as scoped
from src.agentauth import task_repository_source as source
from src.agentauth.task_repository_policy import freeze_repository
from tests.agentauth.test_task_repository_policy import BINDING

TASK = "tsk_11111111-1111-4111-8111-111111111111"


class GitProvider:
    def __init__(self, root):
        self.root = root
        root.mkdir()
        self.calls, self.branch, self.pull, self.fault = [], None, None, None
        self.branch_name = publication.task_publication_branch(TASK)
        self.git("init", "--initial-branch=main")
        for name, content in {
            "pkg/app/code.py": b"unsafe = True\n",
            "pkg/app/empty": b"",
            "pkg/application/other": b"sibling\n",
            "untouched/large": b"unselected\n",
            ".github/workflows/build.yml": b"preserved\n",
        }.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        (root / "untouched/link").symlink_to("large")
        self.commit()

    def git(self, *args, content=None, index=None):
        env = dict(os.environ)
        if index:
            env["GIT_INDEX_FILE"] = str(index)
        return subprocess.check_output(
            ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args],
            cwd=self.root,
            env=env,
            input=content,
            stderr=subprocess.DEVNULL,
        )

    def commit(self):
        self.git("add", "--all")
        self.git("commit", "-m", "Source")
        self.revision = self.git("rev-parse", "HEAD").decode().strip()
        self.default_head = self.revision
        self.binding = {**BINDING, "source_revision": self.revision, "path_prefixes": ["pkg/app"]}

    def tree(self, digest):
        items = []
        for raw in self.git("ls-tree", "-z", digest).split(b"\0"):
            if not raw:
                continue
            metadata, name = raw.split(b"\t")
            mode, kind, sha = metadata.decode().split()
            item = {"path": name.decode(), "mode": mode, "type": kind, "sha": sha}
            if kind == "blob":
                item["size"] = int(self.git("cat-file", "-s", sha))
            items.append(item)
        return {"sha": digest, "tree": items, "truncated": False}

    def commit_value(self, sha):
        raw = self.git("cat-file", "commit", sha).decode()
        headers, message = raw.split("\n\n", 1)
        lines = headers.splitlines()
        return {
            "sha": sha,
            "tree": {"sha": lines[0].split()[1]},
            "parents": [{"sha": line.split()[1]} for line in lines if line.startswith("parent ")],
            "message": message.rstrip("\n"),
        }

    def handle(self, request):
        method, path = request.method, request.url.path.removeprefix("/repos/org/repo")
        data = json.loads(request.content) if request.content else None
        self.calls.append((method, path))
        status = 200
        if path == "":
            result = {"id": 456, "full_name": "org/repo"}
        elif path == "/git/ref/heads/main":
            result = {"object": {"sha": self.default_head}}
        elif path == "/git/ref/heads/" + self.branch_name:
            status, result = (200, {"object": {"sha": self.branch}}) if self.branch else (404, {})
        elif path.startswith("/compare/"):
            assert path == "/compare/" + self.revision + "..." + self.revision
            result = {"status": "identical"}
        elif path.startswith("/git/trees/"):
            assert method == "GET"
            result = self.tree(path.rsplit("/", 1)[1])
        elif path.startswith("/git/blobs/"):
            assert method == "GET"
            sha = path.rsplit("/", 1)[1]
            raw = self.git("cat-file", "blob", sha)
            result = {"sha": sha, "encoding": "base64", "size": len(raw), "content": base64.b64encode(raw).decode()}
        elif path.startswith("/git/commits/"):
            assert method == "GET"
            result = self.commit_value(path.rsplit("/", 1)[1])
        elif path == "/git/blobs" and method == "POST":
            raw = base64.b64decode(data["content"], validate=True)
            status, result = 201, {"sha": self.git("hash-object", "-w", "--stdin", content=raw).decode().strip()}
        elif path == "/git/trees" and method == "POST":
            index = self.root / "provider-index"
            self.git("read-tree", data["base_tree"], index=index)
            records = b"".join(
                f"{item['mode'] if item['sha'] else '0'} {item['sha'] or '0' * 40}\t{item['path']}\0".encode() for item in data["tree"]
            )
            self.git("update-index", "-z", "--index-info", content=records, index=index)
            status, result = 201, {"sha": self.git("write-tree", index=index).decode().strip()}
        elif path == "/git/commits" and method == "POST":
            sha = self.git("commit-tree", data["tree"], "-p", data["parents"][0], content=data["message"].encode()).decode().strip()
            status, result = 201, self.commit_value(sha)
        elif path == "/git/refs" and method == "POST":
            assert self.branch is None and data["ref"] == "refs/heads/" + self.branch_name
            self.branch = data["sha"]
            status, result = 201, {"ref": data["ref"], "object": {"sha": self.branch}}
        elif path == "/pulls" and method == "GET":
            result = [self.pull] if self.pull else []
        elif path == "/pulls" and method == "POST":
            assert data["head"] == self.branch_name and data["base"] == "main"
            self.pull = {
                "number": 7,
                "html_url": "https://github.com/org/repo/pull/7",
                "state": "open",
                "draft": False,
                "head": {"sha": self.branch, "ref": self.branch_name, "repo": {"id": 456}},
                "base": {"ref": "main"},
                "title": data["title"],
                "body": data["body"],
            }
            status, result = 201, self.pull
        elif path == "/pulls/7" and method in {"GET", "PATCH"}:
            if data:
                self.pull.update(data)
            result = self.pull
        else:
            raise AssertionError((method, path))
        if self.fault:
            result = self.fault(method, path, deepcopy(result))
        return httpx.Response(status, json=result)


@pytest.fixture
def provider(tmp_path, monkeypatch):
    value = GitProvider(tmp_path / "upstream")
    value.authorize, value.token = AsyncMock(), AsyncMock(return_value="gateway-only")
    monkeypatch.setattr(
        resolver, "resolve_installation_owner", AsyncMock(return_value=(SimpleNamespace(tenant_id="tenant"), resolver.OwnerState.RESOLVED))
    )
    monkeypatch.setattr(source, "installation_token", value.token)
    monkeypatch.setattr(publication, "installation_token", value.token)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[4] / "modules/agent-factory/agent-worker-image"))
    return value


async def fetch(provider):
    async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(provider.handle)) as client:
        return await source.fetch_task_source(
            db=None, tenant="tenant", frozen={"alias": "app", "binding": provider.binding}, reauthorize=provider.authorize, provider_client=client
        )


def workspace(provider, archive, root):
    from lib.codex_workspace import CodexWorkspace

    value = CodexWorkspace(root, provider="github", repository="org/repo", repository_id="456", source_revision=provider.revision)
    value.materialize(archive.content, archive_sha256=archive.digest)
    return value


async def publish(provider, manifest):
    async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(provider.handle)) as client:
        return await publication.publish_task_change(
            db=None,
            tenant="tenant",
            task_id=TASK,
            frozen={"alias": "app", "binding": provider.binding},
            manifest=manifest,
            title="Repair scoped source",
            body="Detached checks passed",
            reauthorize=provider.authorize,
            provider_client=client,
        )


@pytest.mark.asyncio
async def test_scoped_source_validation_and_publication_preserve_unselected_tree(provider, tmp_path):
    from lib.codex_validation_source import apply_validation_manifest

    archive = await fetch(provider)
    assert archive.commit_sha == provider.revision and archive == await fetch(provider)
    assert not any("tarball" in path for _, path in provider.calls)
    blob_reads = [path for _, path in provider.calls if path.startswith("/git/blobs/")]
    assert len(blob_reads) == 4  # Two explicitly selected files, fetched twice.
    work = workspace(provider, archive, tmp_path / "workspace")
    assert sorted(path for path in work.list_files()["paths"]) == ["pkg/app/code.py", "pkg/app/empty"]
    (work.root / "pkg/app/code.py").write_text("unsafe = False\n")
    (work.root / "pkg/app/empty").unlink()
    (work.root / "pkg/app/new.py").write_text("assert not unsafe\n")
    state = work.commit("Fix and check")
    manifest = work.export_changes(expected_head=state["localHead"])
    validation = workspace(provider, archive, tmp_path / "validation")
    assert apply_validation_manifest(validation, manifest)["tree"] == manifest["tree"]
    receipt = await publish(provider, manifest)
    assert receipt["source_revision"] == provider.revision
    assert receipt["tree"] == manifest["tree"] and receipt["provider_tree"] != manifest["tree"]
    assert receipt["local_head"] != receipt["provider_head"]
    for path in ("untouched/large", "pkg/application/other", ".github/workflows/build.yml"):
        assert provider.git("show", receipt["provider_head"] + ":" + path) == provider.git("show", provider.revision + ":" + path)
    assert provider.git("rev-parse", receipt["provider_head"] + ":untouched") == provider.git("rev-parse", provider.revision + ":untouched")
    assert provider.git("diff-tree", "--no-commit-id", "--name-only", "-r", provider.revision, receipt["provider_head"]).decode().splitlines() == [
        "pkg/app/code.py",
        "pkg/app/empty",
        "pkg/app/new.py",
    ]
    async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(provider.handle)) as client:
        observed = await publication.observe_task_change(
            db=None,
            tenant="tenant",
            task_id=TASK,
            frozen={"alias": "app", "binding": provider.binding},
            receipt=receipt,
            reauthorize=provider.authorize,
            provider_client=client,
        )
    assert observed == receipt


@pytest.mark.parametrize("paths", [["../app"], ["pkg/app/"], ["pkg/.GIT"], ["pkg/app", "pkg/app/code.py"], ["pkg/app", "pkg/app"], ["pkg\\app"]])
def test_policy_rejects_ambiguous_or_escaping_paths(paths):
    with pytest.raises(ValueError):
        freeze_repository({"repository_binding": "app"}, {"repositories": {"app": {**BINDING, "source_revision": "a" * 40, "path_prefixes": paths}}})


@pytest.mark.parametrize("extra", [{"source_revision": "a" * 40}, {"path_prefixes": ["pkg/app"]}])
def test_policy_requires_explicit_paths_and_pin_together(extra):
    with pytest.raises(ValueError):
        freeze_repository({"repository_binding": "app"}, {"repositories": {"app": {**BINDING, **extra}}})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "prefix_boundary",
        "truncated",
        "omitted",
        "blob",
        "link",
        "moved",
        "file_limit",
        "metadata_limit",
        "tree_reads",
        "metadata_entries",
        "source_bytes",
        "file_bytes",
        "archive_bytes",
        "malformed_entry",
        "malformed_mode",
    ],
)
async def test_source_failure_never_returns_a_partial_archive(provider, monkeypatch, fault):
    if fault in {"missing", "prefix_boundary"}:
        provider.binding["path_prefixes"] = ["missing" if fault == "missing" else "pkg/ap"]
    elif fault == "link":
        (provider.root / "pkg/app/link").symlink_to("code.py")
        provider.commit()
    elif fault == "moved":
        provider.default_head = "f" * 40
    elif fault == "file_limit":
        monkeypatch.setattr(scoped, "MAX_SELECTED_FILES", 1)
    elif fault == "metadata_limit":
        monkeypatch.setattr(scoped, "MAX_METADATA_BYTES", 10)
    elif fault in {"tree_reads", "metadata_entries", "source_bytes", "file_bytes", "archive_bytes"}:
        limit = {
            "tree_reads": "MAX_TREE_READS",
            "metadata_entries": "MAX_METADATA_ENTRIES",
            "source_bytes": "MAX_SELECTED_BYTES",
            "file_bytes": "MAX_SELECTED_BLOB_BYTES",
            "archive_bytes": "MAX_SCOPED_ARCHIVE_BYTES",
        }[fault]
        monkeypatch.setattr(scoped, limit, 1)
    else:

        def alter(method, path, value):
            if path.startswith("/git/trees/") and fault in {"truncated", "omitted"}:
                if fault == "truncated":
                    value["truncated"] = True
                else:
                    value["tree"].pop()
            if path.startswith("/git/blobs/") and fault == "blob":
                value["content"] = base64.b64encode(b"wrong").decode()
            if path.startswith("/git/trees/") and fault == "malformed_entry":
                value["tree"][0] = []
            if path.startswith("/git/trees/") and fault == "malformed_mode":
                value["tree"][0]["mode"] = []
            return value

        provider.fault = alter
    with pytest.raises(scoped.OperationRefusedError):
        await fetch(provider)
    assert all(method == "GET" for method, _ in provider.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["outside", "source_pin", "base_tree", "final_tree", "moved", "provider_tree"])
async def test_invalid_scoped_change_cannot_publish_commit_or_ref(provider, tmp_path, fault):
    work = workspace(provider, await fetch(provider), tmp_path / "workspace")
    (work.root / "pkg/app/code.py").write_text("fixed\n")
    manifest = work.export_changes(expected_head=work.commit("Fix")["localHead"])
    provider.calls.clear()
    provider.token.reset_mock()
    if fault == "outside":
        manifest["changes"][0]["path"] = "pkg/application/other"
    elif fault == "source_pin":
        manifest["source_revision"] = "f" * 40
    elif fault in {"base_tree", "final_tree"}:
        manifest["base_tree" if fault == "base_tree" else "tree"] = "f" * 40
    elif fault == "moved":
        provider.default_head = "f" * 40
    else:
        provider.fault = lambda method, path, value: {"sha": "f" * 40} if method == "POST" and path == "/git/trees" else value
    with pytest.raises(scoped.OperationRefusedError):
        await publish(provider, manifest)
    assert provider.branch is None and provider.pull is None
    assert ("POST", "/git/commits") not in provider.calls
    if fault in {"outside", "source_pin"}:
        provider.token.assert_not_awaited()


@pytest.mark.asyncio
async def test_scoped_publication_retry_rechecks_pinned_base(provider, tmp_path):
    work = workspace(provider, await fetch(provider), tmp_path / "workspace")
    (work.root / "pkg/app/code.py").write_text("fixed\n")
    manifest = work.export_changes(expected_head=work.commit("Fix")["localHead"])
    receipt = await publish(provider, manifest)
    provider.default_head = "f" * 40
    provider.calls.clear()
    with pytest.raises(scoped.OperationRefusedError, match="branch moved"):
        await publish(provider, manifest)
    assert provider.branch == receipt["provider_head"]
    assert all(method == "GET" for method, _ in provider.calls)
