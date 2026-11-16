"""Prove Task workflow inheritance and confine reference-creation credentials."""

from src.agentauth.github_provider import GitHubProvider, ProviderRequestError
from src.agentauth.task_repository_scope import ScopedTree, projection, read_json, require, tree_sha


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


async def create_ref_with_token(provider, *, token, sha, parent):
    """Use the supplied token for one exact ref POST, never shared client state.

    The caller has authenticated the immutable trees and prepared commit and
    refreshed branch absence. The per-request transport prevents this broader
    capability from reaching reads, Git-object writes, PRs, or another ref.
    There is no retry or fallback after a refusal or uncertain response.
    """
    path = f"/repos/{provider.repo}/git/refs"
    body = {"ref": "refs/heads/" + provider.assignment.branch, "sha": sha}

    class ReferenceClient:
        async def request(self, method, requested_path, *, json):
            require(method == "POST" and requested_path == path and json == body, "Reference credential operation differs")
            await provider.reauthorize()
            return await provider._client.request(
                method, requested_path, json=json, headers={"Authorization": "Bearer " + token}, follow_redirects=False
            )

    reference = GitHubProvider(token=token, assignment=provider.assignment, client=ReferenceClient())
    try:
        await reference._update_ref(sha, expected_old=parent, create=True)
    except ProviderRequestError as error:
        error.publication_stage = "ref_create"
        raise
