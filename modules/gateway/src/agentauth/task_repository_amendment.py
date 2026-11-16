"""Append a trusted upstream correction without changing retained validation inputs.

The owner selects exact paths and an immutable upstream commit. The provider
derives all bytes; callers cannot supply content or equivalence assertions.
Only existing regular text files outside both the scan and validation scopes
qualify. GitHub's expectedHeadOid makes the single append an atomic CAS.
"""

import base64
import difflib
import hashlib
import re
from contextlib import asynccontextmanager
from copy import deepcopy
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.agentauth.github_operation_service import installation_token
from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.github_provider import FileChange, GitHubProvider
from src.agentauth.task_repository_scope import (
    MAX_METADATA_ENTRIES,
    MAX_TREE_READS,
    ScopedTree,
    object_sha,
    projection,
    read_json,
    selected,
    tree_sha,
)
from src.agentauth.task_repository_source import SourceAssignment, authorize_source_connection
from src.tasks.records import payload_digest

SHA = r"^[a-f0-9]{40}$"


class AmendmentSelection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expected_head: str = Field(pattern=SHA)
    upstream_commit: str = Field(pattern=SHA)
    paths: list[str] = Field(min_length=1, max_length=10)

    @field_validator("paths")
    @classmethod
    def paths_scope(cls, paths):
        if len(set(paths)) != len(paths) or any(
            len(path) > 512
            or not re.fullmatch(r"[A-Za-z0-9_.\-/]+", path)
            or any(part in {"", ".", ".."} or part.casefold() in {".git", ".github", ".adp"} for part in path.split("/"))
            for path in paths
        ):
            raise ValueError("Amendment requires exact ordinary repository paths")
        return sorted(paths)


def require(value, reason="Publication amendment evidence differs"):
    if not value:
        raise OperationRefusedError(reason)


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def apply_upstream(before, after, target):
    """Apply uniquely matching complete upstream hunks, without fuzz or rebasing."""
    require(before != after and max(map(len, (before, after, target))) <= 192 * 1024)
    try:
        old, new, actual = [raw.decode("utf-8").splitlines(keepends=True) for raw in (before, after, target)]
    except UnicodeError:
        raise OperationRefusedError("Upstream correction is not bounded text") from None
    require(not any(b"\0" in raw for raw in (before, after, target)))
    edits = []
    for group in difflib.SequenceMatcher(a=old, b=new, autojunk=False).get_grouped_opcodes(3):
        first, last = group[0], group[-1]
        previous, following = old[first[1] : last[2]], new[first[3] : last[4]]
        require(bool(previous), "Correction lacks immutable context")
        positions = [index for index in range(len(actual) - len(previous) + 1) if actual[index : index + len(previous)] == previous]
        require(len(positions) == 1, "Upstream correction context is absent or ambiguous")
        offset = positions[0]
        require(not edits or offset >= edits[-1][1], "Upstream correction contexts overlap")
        edits.append((offset, offset + len(previous), following))
    require(bool(edits))
    result = list(actual)
    for start, end, replacement in reversed(edits):
        result[start:end] = replacement
    return "".join(result).encode("utf-8")


class AmendmentTree(ScopedTree):
    """Reuse cryptographically verified immutable trees within one provider call.

    Each traversal retains the native metadata bounds. Copies prevent prefix
    expansion in one projection from changing another projection's evidence.
    Authority and all mutable provider responses are always read afresh.
    """

    async def read_tree(self, digest):
        cached = self.provider.verified_trees.get(digest)
        if cached is None:
            entries = await super().read_tree(digest)
            self.provider.verified_trees[digest] = deepcopy(entries)
            return entries
        self.reads += 1
        self.metadata_entries += len(cached)
        require(self.reads <= MAX_TREE_READS and self.metadata_entries <= MAX_METADATA_ENTRIES, "Scoped repository metadata exceeds its bound")
        return deepcopy(cached)


class AmendmentProvider(GitHubProvider):
    def __init__(self, *, reauthorize, **kwargs):
        super().__init__(**kwargs)
        self.reauthorize = reauthorize
        self.verified_trees, self.verified_blobs = {}, {}

    async def _call(self, method, path, **kwargs):
        await self.reauthorize()
        return await super()._call(method, path, **kwargs)

    async def blob(self, entry):
        require(entry.mode == "100644" and type(entry.size) is int and 0 <= entry.size <= 192 * 1024)
        if entry.sha in self.verified_blobs:
            raw = self.verified_blobs[entry.sha]
            require(len(raw) == entry.size)
            return raw
        value = await read_json(self, f"/repos/{self.repo}/git/blobs/{entry.sha}")
        require(value.get("sha") == entry.sha and value.get("encoding") == "base64" and value.get("size") == entry.size)
        try:
            raw = base64.b64decode("".join(value["content"].split()), validate=True)
        except (ValueError, KeyError, TypeError):
            raise OperationRefusedError("Correction blob is malformed") from None
        require(len(raw) == entry.size and object_sha("blob", raw) == entry.sha)
        self.verified_blobs[entry.sha] = raw
        return raw

    async def masked_tree(self, entries, exclusions, parent="", reader=None):
        result = {}
        reader = reader or AmendmentTree(self, ())
        for name, entry in entries.items():
            path = parent + name
            if selected(path, exclusions):
                continue
            copy = deepcopy(entry)
            if entry.mode == "040000" and any(prefix.startswith(path + "/") for prefix in exclusions):
                children = entry.children if entry.children is not None else await reader.read_tree(entry.sha)
                copy.children = await self.masked_tree(children, exclusions, path + "/", reader)
                if not copy.children:
                    continue
            result[name] = copy
        return result

    async def identity(self, publication, *, expected_head, merged_commit=None):
        repository = await self._call("GET", f"/repos/{self.repo}")
        require(repository.get("id") == self.assignment.repository_id and isinstance(repository.get("default_branch"), str))
        pull = await self._call("GET", f"/repos/{self.repo}/pulls/{publication['number']}")
        self._require_assigned_pull_request(pull)
        require(
            pull.get("number") == publication["number"]
            and pull.get("html_url") == publication["url"]
            and pull.get("draft") is False
            and pull.get("head", {}).get("sha") == expected_head,
            "Publication amendment PR head or identity changed",
        )
        if merged_commit is not None:
            require(
                pull.get("state") == "closed" and pull.get("merged") is True and pull.get("merge_commit_sha") == merged_commit,
                "Native amended merge receipt differs",
            )
            return repository, pull
        require(pull.get("state") == "open" and pull.get("merged") is not True, "Publication amendment PR is not open")
        ref = await self._call("GET", f"/repos/{self.repo}/git/ref/heads/{quote(self.assignment.branch, safe='')}")
        require(ref.get("object", {}).get("sha") == expected_head, "Publication amendment branch moved")
        return repository, pull

    async def prepare(self, *, selection, original_plan, publication, exclusions):
        head, upstream = selection["expected_head"], selection["upstream_commit"]
        paths = selection["paths"]
        binding, manifest = original_plan["frozen"]["binding"], original_plan["manifest"]
        prefixes = binding.get("path_prefixes")
        require(bool(prefixes) and isinstance(exclusions, list) and all(isinstance(p, str) and p for p in exclusions))
        require(
            all(not selected(path, prefixes) and selected(path, [p.rstrip("/") for p in exclusions]) for path in paths),
            "Correction intersects the retained validation or scan scope",
        )
        require(head == publication["provider_head"])
        repository, pull = await self.identity(publication, expected_head=head)
        default = repository["default_branch"]
        ref = await self._call("GET", f"/repos/{self.repo}/git/ref/heads/{quote(default, safe='')}")
        default_head = ref.get("object", {}).get("sha")
        require(isinstance(default_head, str) and re.fullmatch(SHA, default_head))
        comparison = await self._call("GET", f"/repos/{self.repo}/compare/{default_head}...{upstream}")
        require(comparison.get("status") in {"behind", "identical"}, "Correction is not in current default-branch history")
        upstream_commit = await self._call("GET", f"/repos/{self.repo}/git/commits/{upstream}")
        parents = upstream_commit.get("parents", [])
        require(upstream_commit.get("sha") == upstream and len(parents) == 1)
        upstream_parent = parents[0].get("sha")
        require(isinstance(upstream_parent, str) and re.fullmatch(SHA, upstream_parent))
        source = await AmendmentTree(self, paths).load(head)
        before = await AmendmentTree(self, paths).load(upstream_parent)
        after = await AmendmentTree(self, paths).load(upstream)
        require(set(source.files) == set(before.files) == set(after.files) == set(paths), "Correction paths must be exact existing files")
        records, applied, upstream_changes = [], [], []
        for path in paths:
            old, new, actual = [await self.blob(tree.files[path]) for tree in (before, after, source)]
            result = apply_upstream(old, new, actual)
            applied.append(FileChange(path=path, mode="100644", content=result))
            upstream_changes.append(FileChange(path=path, mode="100644", content=new))
            records.append(
                {
                    "path": path,
                    "mode": "100644",
                    "before_sha256": sha256(actual),
                    "after_sha256": sha256(result),
                    "upstream_before_sha256": sha256(old),
                    "upstream_after_sha256": sha256(new),
                    "content_base64": base64.b64encode(result).decode(),
                }
            )
        require(before.overlay(upstream_changes)[1] == tree_sha(after.root), "Upstream commit contains unselected changes")
        require(sum(len(change.content) for change in applied) <= 192 * 1024)
        original = await self._call("GET", f"/repos/{self.repo}/git/commits/{head}")
        require(
            original.get("tree", {}).get("sha") == publication.get("provider_tree", publication["tree"])
            and [p.get("sha") for p in original.get("parents", [])] == [manifest["source_revision"]]
        )
        validation = await AmendmentTree(self, prefixes).load(head)
        require(projection(validation.files) == manifest["tree"], "Original validated projection changed")
        excluded = [p.rstrip("/") for p in exclusions]
        scan_tree = tree_sha(await self.masked_tree(source.root, excluded))
        expected_tree = source.overlay(applied)[1]
        correction = {"upstream_commit": upstream, "upstream_parent": upstream_parent, "changes": records}
        return {
            "schema": "task-publication-amendment-plan/v1",
            "selection": selection,
            "original_publication": publication,
            "original_plan_sha256": payload_digest(original_plan),
            "original_tree": tree_sha(source.root),
            "expected_tree": expected_tree,
            "validation_projection_tree": manifest["tree"],
            "scan_scope_tree": scan_tree,
            "exclusions": exclusions,
            "base_ref": pull["base"]["ref"],
            "base_revision": pull["base"]["sha"],
            "upstream_default_branch": default,
            "correction": correction,
            "correction_sha256": payload_digest(correction),
        }

    async def verify(self, plan, *, head, merged_commit=None):
        _, pull = await self.identity(plan["original_publication"], expected_head=head, merged_commit=merged_commit)
        # A native merge proof binds the pre-effect base. After merge, the PR's
        # base ref can advance and the head ref can be deleted; D stays immutable.
        require(
            pull["base"]["ref"] == plan["base_ref"] and (merged_commit is not None or pull["base"]["sha"] == plan["base_revision"]),
            "Frozen PR base moved",
        )
        commit = await self._call("GET", f"/repos/{self.repo}/git/commits/{head}")
        require(
            commit.get("sha") == head
            and commit.get("tree", {}).get("sha") == plan["expected_tree"]
            and [p.get("sha") for p in commit.get("parents", [])] == [plan["selection"]["expected_head"]]
            and commit.get("message", "").endswith(self.marker(plan)),
            "Amended commit differs from its exact plan",
        )
        return {
            "head_revision": head,
            "tree": plan["expected_tree"],
            "parent_revision": plan["selection"]["expected_head"],
            "plan_sha256": payload_digest(plan),
            "correction_sha256": plan["correction_sha256"],
            "validation_projection_tree": plan["validation_projection_tree"],
            "scan_scope_tree": plan["scan_scope_tree"],
        }

    @staticmethod
    def marker(plan):
        return "ADP-Publication-Amendment: " + payload_digest(plan)

    async def append(self, plan):
        # This mutation both creates one commit and atomically advances the ref.
        # REST update-ref(force=false) alone does not compare an expected old OID.
        _, pull = await self.identity(plan["original_publication"], expected_head=plan["selection"]["expected_head"])
        require(pull["base"]["sha"] == plan["base_revision"] and pull["base"]["ref"] == plan["base_ref"])
        response = await self._call(
            "POST",
            "/graphql",
            json={
                "query": "mutation($input:CreateCommitOnBranchInput!) { createCommitOnBranch(input:$input) { commit { oid } } }",
                "variables": {
                    "input": {
                        "branch": {"repositoryNameWithOwner": self.repo, "branchName": self.assignment.branch},
                        "expectedHeadOid": plan["selection"]["expected_head"],
                        "message": {"headline": "Apply reviewed CI correction", "body": self.marker(plan)},
                        "fileChanges": {
                            "additions": [{"path": item["path"], "contents": item["content_base64"]} for item in plan["correction"]["changes"]]
                        },
                    }
                },
            },
        )
        node = ((response.get("data") or {}).get("createCommitOnBranch") or {}).get("commit") or {}
        head = node.get("oid")
        require(not response.get("errors") and isinstance(head, str) and re.fullmatch(SHA, head), "Amendment append outcome unconfirmed")
        return await self.verify(plan, head=head)

    async def reconcile(self, plan):
        ref = await self._call("GET", f"/repos/{self.repo}/git/ref/heads/{quote(self.assignment.branch, safe='')}")
        head = ref.get("object", {}).get("sha")
        require(isinstance(head, str) and re.fullmatch(SHA, head))
        # Even an unchanged ref does not authorize another append after timeout.
        return await self.verify(plan, head=head)


@asynccontextmanager
async def provider(*, db, tenant, frozen, publication, reauthorize, write=False, provider_client=None):
    binding = frozen["binding"]

    async def authority():
        await reauthorize()
        return await authorize_source_connection(db=db, tenant=tenant, binding=binding)

    installation = await authority()
    token = await installation_token(
        org_id=tenant,
        installation_id=installation,
        repository=binding["repository"],
        permissions={"contents": "write" if write else "read", "pull_requests": "read", "metadata": "read"},
    )
    assignment = SourceAssignment(binding["repository"], int(binding["repository_id"]), publication["branch"], binding["base_branch"])
    async with AmendmentProvider(token=token, assignment=assignment, reauthorize=authority, client=provider_client) as client:
        yield client
