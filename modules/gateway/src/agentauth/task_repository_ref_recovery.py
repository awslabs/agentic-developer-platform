"""One separately journaled recovery after a definitive ref-create refusal.

The earlier immutable Git objects may exist. Verify and reuse the exact tree,
create a distinctly marked commit, then create the same fixed branch once.
Workflow capability is confined to that ref call after immutable subtree proof.
"""

import re

from src.agentauth.github_operation_service import installation_token
from src.agentauth.github_provider import PublishedCommit
from src.agentauth.task_repository_policy import validate_frozen_repository
from src.agentauth.task_repository_publication import SHA, TaskChangeManifest, TaskGitHubPublication, task_publication_branch
from src.agentauth.task_repository_scope import ScopedTree, projection, read_json, require, selected, tree_sha
from src.agentauth.task_repository_source import authorize_source_connection


async def workflow_proof(provider, binding, manifest, changes):
    """Authenticate both full Git trees; compare the complete workflow subtree."""
    require(all(c.path.casefold() not in {".github", ".github/workflows"} for c in changes), "Workflow ancestors cannot be authored")
    reader = ScopedTree(provider, binding.get("path_prefixes", []))
    if binding.get("path_prefixes"):
        snapshot = await reader.load(manifest.source_revision)
        require(projection(snapshot.files) == manifest.base_tree, "Retained source projection differs")
        projected, candidate_tree = snapshot.overlay(changes)
        require(projected == manifest.tree, "Retained candidate projection differs")
        source_tree, source_root = tree_sha(snapshot.root), snapshot.root
    else:
        commit = await read_json(provider, f"/repos/{provider.repo}/git/commits/{manifest.source_revision}")
        require(commit.get("sha") == manifest.source_revision and commit.get("tree", {}).get("sha") == manifest.base_tree)
        source_tree, candidate_tree = manifest.base_tree, manifest.tree
        source_root = await reader.read_tree(source_tree)
    candidate_root = await reader.read_tree(candidate_tree)

    async def workflows(root):
        github = root.get(".github")
        if github is None:
            return None
        require(github.mode == "040000", "Workflow ancestor must be a directory")
        entries = await reader.read_tree(github.sha)
        entry = entries.get("workflows")
        if entry is None:
            return None
        require(entry.mode == "040000", "Workflow source must be a directory")
        # The authenticated tree hash binds every descendant path, mode/content.
        return entry.sha

    before, after = await workflows(source_root), await workflows(candidate_root)
    require(before == after, "Retained publication changes the workflow subtree")
    return {
        "schema": "task-publication-workflow-inheritance/v1",
        "repository_id": manifest.repository_id,
        "source_revision": manifest.source_revision,
        "source_tree": source_tree,
        "candidate_tree": candidate_tree,
        "workflow_tree": before,
    }


async def recover_ref(
    *, db, tenant, task_id, frozen, manifest, title, body, reauthorize, pre_ref, publication_operation_id, recovery_operation_id, provider_client=None
):
    validate_frozen_repository(frozen)
    task_publication_branch(task_id, recovery_operation_id)  # Validate identity, never select this branch.
    binding = frozen["binding"]
    proposal = TaskChangeManifest.model_validate(manifest)
    changes = proposal.file_changes()
    require(
        binding["provider"] == "github"
        and all(getattr(proposal, k) == binding[k] for k in ("provider", "repository", "repository_id", "source_revision"))
    )
    require(not binding.get("path_prefixes") or all(selected(c.path, binding["path_prefixes"]) for c in changes))

    async def authorize():
        await reauthorize()
        return await authorize_source_connection(db=db, tenant=tenant, binding=binding)

    async def token(permissions):
        installation = await authorize()
        return await installation_token(org_id=tenant, installation_id=installation, repository=binding["repository"], permissions=permissions)

    common = dict(
        binding=binding,
        task_id=task_id,
        manifest=proposal,
        reauthorize=authorize,
        client=provider_client,
        publication_operation_id=publication_operation_id,
    )
    read_token = await token({"contents": "read", "pull_requests": "read", "metadata": "read"})
    async with TaskGitHubPublication(token=read_token, **common) as reader:
        proof = await workflow_proof(reader, binding, proposal, changes)
    write_token = await token({"contents": "write", "pull_requests": "write", "metadata": "read"})

    class Recovery(TaskGitHubPublication):
        async def _prepare_tree(self, proposed):
            require(proposed == changes, "Recovery changes differ from authenticated tree proof")
            # These exact immutable objects were hashed and their scoped overlay
            # verified above. Current branch/owner/native evidence is never cached.
            self.provider_tree, self.provider_base_tree = proof["candidate_tree"], proof["source_tree"]

        async def publish_commit(self, *, changes, message, expected_head, reauthorize):
            require(expected_head is None, "Ref recovery cannot update a branch")
            state = await self.read_repository()
            require(state["branch_head"] is None and state["pull_request"] is None and state["default_branch_head"] == proposal.source_revision)
            require(self.provider_tree == proof["candidate_tree"] and self.provider_base_tree == proof["source_tree"])
            # Do not repeat the earlier blob/tree writes or guess their commit SHA.
            recovery_message = f"ADP-Publication-Ref-Recovery: {recovery_operation_id}\n\n" + message
            commit = await self._call(
                "POST",
                f"/repos/{self.repo}/git/commits",
                expect=(201,),
                json={
                    "message": recovery_message,
                    "tree": proof["candidate_tree"],
                    "parents": [proposal.source_revision],
                },
            )
            require(re.fullmatch(SHA, str(commit.get("sha", ""))))
            state = await self.read_repository()
            require(state["branch_head"] is None and state["pull_request"] is None and state["default_branch_head"] == proposal.source_revision)
            prepared = await self._call("GET", f"/repos/{self.repo}/git/commits/{commit['sha']}")
            require(
                prepared.get("sha") == commit["sha"]
                and prepared.get("tree", {}).get("sha") == proof["candidate_tree"]
                and [parent.get("sha") for parent in prepared.get("parents", [])] == [proposal.source_revision]
                and prepared.get("message") == recovery_message,
                "Prepared recovery commit differs from authenticated immutable tree proof",
            )
            # The service refreshes complete all-state PR/branch absence and
            # retained native checks immediately before this visible effect.
            await pre_ref()
            await reauthorize()
            # No token leaves the gateway; the broader capability is used only
            # for this assigned ref. It does not establish the historical cause.
            ref_token = await token({"contents": "write", "workflows": "write", "metadata": "read"})
            async with TaskGitHubPublication(token=ref_token, **common) as ref:
                await ref._update_ref(commit["sha"], expected_old=proposal.source_revision, create=True)
            return PublishedCommit(sha=commit["sha"], branch=self.assignment.branch, parent_sha=proposal.source_revision)

    async with Recovery(token=write_token, **common) as provider:
        result = await provider.publish(title=title, body=body, changes=changes)
    return {**result, "ref_recovery_operation_id": recovery_operation_id, "workflow_inheritance": proof}
