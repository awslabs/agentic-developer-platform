"""Real Git object identities, exact upstream hunks and atomic append transport."""

import base64
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.agentauth import task_repository_amendment as amendment
from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.task_repository_scope import Entry, object_sha, projection, tree_sha
from src.agentauth.task_repository_source import SourceAssignment

BASE, HEAD, UPSTREAM_PARENT, UPSTREAM, DESCENDANT = (letter * 40 for letter in "abcde")
PATH = "ci/check.py"
OLD = b"upstream preface\n\n\n\n\ncontext1\ncontext2\ncontext3\nreject_all()\nend1\nend2\nend3\n"
NEW = OLD.replace(b"reject_all()", b"reject_only_changed_scope()")
ACTUAL = OLD.replace(b"upstream preface", b"frozen source preface")
EXPECTED = NEW.replace(b"upstream preface", b"frozen source preface")


class Repository:
    def __init__(self):
        self.blobs, self.trees, self.commits = {}, {}, {}
        self.files = {
            "src/fix.py": b"validated repair\n",
            PATH: ACTUAL,
            ".github/workflows/test.yml": b"trusted workflow\n",
            "other.py": b"untouched\n",
        }
        self.commit(HEAD, self.files, BASE)
        self.commit(UPSTREAM_PARENT, {**self.files, PATH: OLD}, BASE)
        self.commit(UPSTREAM, {**self.files, PATH: NEW}, UPSTREAM_PARENT)
        self.branch, self.base, self.reachable, self.writes = HEAD, BASE, True, []
        self.race, self.lose_reply = False, False
        self.closed, self.merged, self.deleted = False, False, False
        self.merge_commit = "f" * 40

    def tree(self, files):
        root = {}
        for path, content in files.items():
            entries = root
            parts = path.split("/")
            for name in parts[:-1]:
                entries = entries.setdefault(name, Entry("040000", "", children={})).children
            digest = object_sha("blob", content)
            entries[parts[-1]] = Entry("100644", digest, len(content))
            self.blobs[digest] = content

        def store(entries):
            for node in entries.values():
                if node.children is not None:
                    node.sha = store(node.children)
            digest = tree_sha(entries)
            self.trees[digest] = {
                "sha": digest,
                "truncated": False,
                "tree": [
                    {"path": name, "mode": node.mode, "sha": node.sha, "size": node.size, "type": "tree" if node.mode == "040000" else "blob"}
                    for name, node in entries.items()
                ],
            }
            return digest

        return store(root)

    def commit(self, sha, files, parent, message="retained original publication"):
        self.commits[sha] = {"sha": sha, "tree": {"sha": self.tree(files)}, "parents": [{"sha": parent}], "message": message}

    def handle(self, request):
        path = request.url.path
        if request.method == "POST":
            assert path == "/graphql"
            body = json.loads(request.content)
            selected = body["variables"]["input"]
            self.writes.append(deepcopy(selected))
            assert selected["branch"] == {"repositoryNameWithOwner": "example/app", "branchName": "repair"}
            if self.race:
                self.branch = "f" * 40
            if selected["expectedHeadOid"] != self.branch:
                return httpx.Response(200, json={"errors": [{"message": "Expected head changed"}]})
            files = {**self.files, **{item["path"]: base64.b64decode(item["contents"]) for item in selected["fileChanges"]["additions"]}}
            self.commit(DESCENDANT, files, HEAD, selected["message"]["headline"] + "\n\n" + selected["message"]["body"])
            self.branch = DESCENDANT
            if self.lose_reply:
                raise httpx.ReadTimeout("lost provider response")
            return httpx.Response(200, json={"data": {"createCommitOnBranch": {"commit": {"oid": DESCENDANT}}}})
        assert request.method == "GET"
        if path == "/repos/example/app":
            result = {"id": 123, "default_branch": "main"}
        elif path.endswith("/pulls/7"):
            result = {
                "number": 7,
                "html_url": "https://github.com/example/app/pull/7",
                "state": "closed" if self.closed else "open",
                "draft": False,
                "merged": self.merged,
                "merge_commit_sha": self.merge_commit,
                "head": {"ref": "repair", "sha": self.branch, "repo": {"id": 123}},
                "base": {"ref": "frozen", "sha": self.base, "repo": {"id": 123}},
            }
        elif "/git/ref/heads/" in path:
            if self.deleted and path.endswith("/repair"):
                return httpx.Response(404, json={"message": "Not found"})
            result = {"object": {"sha": self.branch if path.endswith("/repair") else UPSTREAM}}
        elif "/compare/" in path:
            result = {"status": "identical" if self.reachable else "diverged"}
        elif "/git/commits/" in path:
            result = self.commits[path.rsplit("/", 1)[1]]
        elif "/git/trees/" in path:
            result = self.trees[path.rsplit("/", 1)[1]]
        elif "/git/blobs/" in path:
            sha = path.rsplit("/", 1)[1]
            raw = self.blobs[sha]
            result = {"sha": sha, "size": len(raw), "encoding": "base64", "content": base64.b64encode(raw).decode()}
        else:
            raise AssertionError(path)
        return httpx.Response(200, json=result)


@pytest.fixture
async def provider():
    repository = Repository()
    async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(repository.handle)) as client:
        async with amendment.AmendmentProvider(
            token="test", client=client, reauthorize=AsyncMock(), assignment=SourceAssignment("example/app", 123, "repair", "frozen")
        ) as adapter:
            original = {
                "frozen": {"binding": {"path_prefixes": ["src"]}},
                "manifest": {
                    "source_revision": BASE,
                    "tree": projection({"src/fix.py": Entry("100644", object_sha("blob", repository.files["src/fix.py"]))}),
                },
            }
            publication = {
                "provider_head": HEAD,
                "provider_tree": repository.commits[HEAD]["tree"]["sha"],
                "tree": original["manifest"]["tree"],
                "number": 7,
                "url": "https://github.com/example/app/pull/7",
                "branch": "repair",
            }
            arguments = {
                "selection": {"expected_head": HEAD, "upstream_commit": UPSTREAM, "paths": [PATH]},
                "original_plan": original,
                "publication": publication,
                "exclusions": ["ci"],
            }
            yield SimpleNamespace(repository=repository, adapter=adapter, arguments=arguments)


def test_upstream_hunks_preserve_unrelated_frozen_content():
    assert amendment.apply_upstream(OLD, NEW, ACTUAL) == EXPECTED


@pytest.mark.parametrize("target", [ACTUAL.replace(b"context2", b"changed"), ACTUAL + ACTUAL, b"other\n", b"\xff"])
def test_missing_ambiguous_or_nontext_context_is_refused(target):
    with pytest.raises(OperationRefusedError):
        amendment.apply_upstream(OLD, NEW, target)


@pytest.mark.parametrize("path", [".github/workflows/test.yml", "../ci", "ci/../check.py", "ci//check.py", "ci\\check.py", ".ADP/grant"])
def test_protected_or_noncanonical_path_refused(path):
    with pytest.raises(ValueError):
        amendment.AmendmentSelection(expected_head=HEAD, upstream_commit=UPSTREAM, paths=[path])


async def test_provider_derives_exact_plan_and_preserves_entire_unselected_tree(provider):
    h = provider
    plan = await h.adapter.prepare(**h.arguments)
    assert h.repository.writes == []
    change = plan["correction"]["changes"][0]
    assert base64.b64decode(change["content_base64"]) == EXPECTED
    assert plan["expected_tree"] == h.repository.tree({**h.repository.files, PATH: EXPECTED})
    assert plan["scan_scope_tree"] == h.repository.tree({p: raw for p, raw in h.repository.files.items() if not p.startswith("ci/")})
    assert plan["validation_projection_tree"] == h.arguments["original_plan"]["manifest"]["tree"]
    receipt = await h.adapter.append(plan)
    assert receipt["head_revision"] == DESCENDANT and receipt["parent_revision"] == HEAD
    assert h.repository.writes[0]["expectedHeadOid"] == HEAD
    assert await h.adapter.reconcile(plan) == receipt
    assert len(h.repository.writes) == 1


@pytest.mark.parametrize("tamper", ["scan", "validation", "workflow", "unreachable", "stale", "projection", "directory"])
async def test_plan_rejects_changed_scope_or_upstream_authority(provider, tamper):
    h = provider
    if tamper == "scan":
        h.arguments["exclusions"] = ["other"]
    elif tamper == "validation":
        h.arguments["original_plan"]["frozen"]["binding"]["path_prefixes"] += ["ci"]
    elif tamper == "workflow":
        h.repository.commit(UPSTREAM, {**h.repository.files, PATH: NEW, ".github/workflows/test.yml": b"changed workflow\n"}, UPSTREAM_PARENT)
    elif tamper == "unreachable":
        h.repository.reachable = False
    elif tamper == "stale":
        h.repository.branch = "f" * 40
    elif tamper == "projection":
        h.arguments["original_plan"]["manifest"]["tree"] = "f" * 40
    elif tamper == "directory":
        h.arguments["selection"]["paths"] = ["ci"]
    with pytest.raises(OperationRefusedError):
        await h.adapter.prepare(**h.arguments)
    assert h.repository.writes == []


async def test_atomic_expected_head_rejects_race_after_preflight(provider):
    h = provider
    plan = await h.adapter.prepare(**h.arguments)
    h.repository.race = True
    with pytest.raises(OperationRefusedError):
        await h.adapter.append(plan)
    assert DESCENDANT not in h.repository.commits and h.repository.branch == "f" * 40


async def test_lost_reply_can_only_reconcile_exact_landed_commit(provider):
    h = provider
    plan = await h.adapter.prepare(**h.arguments)
    h.repository.lose_reply = True
    with pytest.raises(Exception):
        await h.adapter.append(plan)
    assert (await h.adapter.reconcile(plan))["head_revision"] == DESCENDANT
    assert len(h.repository.writes) == 1


@pytest.mark.parametrize("tamper", ["marker", "parent", "tree", "base", "next_head"])
async def test_descendant_equivalence_cannot_adopt_foreign_state(provider, tamper):
    h = provider
    plan = await h.adapter.prepare(**h.arguments)
    await h.adapter.append(plan)
    commit = h.repository.commits[DESCENDANT]
    if tamper == "marker":
        commit["message"] = "foreign amendment"
    elif tamper == "parent":
        commit["parents"] = [{"sha": BASE}]
    elif tamper == "tree":
        commit["tree"]["sha"] = h.repository.tree({**h.repository.files, PATH: EXPECTED, "src/fix.py": b"modified selected source"})
    elif tamper == "base":
        h.repository.base = "f" * 40
    else:
        h.repository.branch = "f" * 40
    with pytest.raises((OperationRefusedError, KeyError)):
        await h.adapter.reconcile(plan)
    assert len(h.repository.writes) == 1


@pytest.mark.parametrize("fault", [None, "closed_only", "merge_commit", "head", "tree"])
async def test_postmerge_observation_requires_exact_native_merge_and_immutable_d(provider, fault):
    h = provider
    plan = await h.adapter.prepare(**h.arguments)
    proof = await h.adapter.append(plan)
    h.repository.closed = h.repository.merged = h.repository.deleted = True
    h.repository.base = "f" * 40
    with pytest.raises(OperationRefusedError):
        await h.adapter.verify(plan, head=DESCENDANT)
    expected = h.repository.merge_commit
    if fault == "closed_only":
        h.repository.merged = False
    elif fault == "merge_commit":
        h.repository.merge_commit = "1" * 40
    elif fault == "head":
        h.repository.branch = "1" * 40
    elif fault == "tree":
        h.repository.commits[DESCENDANT]["tree"]["sha"] = "1" * 40
    if fault:
        with pytest.raises(OperationRefusedError):
            await h.adapter.verify(plan, head=DESCENDANT, merged_commit=expected)
    else:
        assert await h.adapter.verify(plan, head=DESCENDANT, merged_commit=expected) == proof
    assert len(h.repository.writes) == 1


async def test_verified_tree_cache_copies_projections_and_preserves_native_bounds(provider):
    h = provider
    await h.adapter.prepare(**h.arguments)
    root = h.repository.commits[HEAD]["tree"]["sha"]
    first = amendment.AmendmentTree(h.adapter, ())
    entries = await first.read_tree(root)
    entries["src"].sha = "f" * 40
    following = amendment.AmendmentTree(h.adapter, ())
    assert (await following.read_tree(root))["src"].sha != "f" * 40
    following.reads = amendment.MAX_TREE_READS
    with pytest.raises(OperationRefusedError):
        await following.read_tree(root)
    following = amendment.AmendmentTree(h.adapter, ())
    following.metadata_entries = amendment.MAX_METADATA_ENTRIES
    with pytest.raises(OperationRefusedError):
        await following.read_tree(root)


async def test_connection_revoked_during_immutable_reads_stops_before_append(provider, monkeypatch):
    h = provider
    binding = {"repository": "example/app", "repository_id": "123", "base_branch": "frozen"}
    source = AsyncMock(side_effect=[123, 123, 123, OperationRefusedError("Connection revoked")])
    monkeypatch.setattr(amendment, "authorize_source_connection", source)
    monkeypatch.setattr(amendment, "installation_token", AsyncMock(return_value="test"))
    with pytest.raises(OperationRefusedError, match="revoked"):
        async with amendment.provider(
            db=None,
            tenant="tenant",
            frozen={"binding": binding},
            publication=h.arguments["publication"],
            reauthorize=AsyncMock(),
            write=True,
            provider_client=h.adapter._client,
        ) as active:
            plan = await active.prepare(**h.arguments)
            await active.append(plan)
    assert h.repository.writes == []
    assert source.await_count == 4
