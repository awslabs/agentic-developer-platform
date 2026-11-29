"""Append one freshly validated CI correction to a protected existing publication.

The Task publication journal owns the only send. Unknown replies remain unknown;
this adapter never creates a branch/MR, retries a mutation, or merges anything.
"""

import base64
from urllib.parse import quote

from src.agentauth.task_publication_target import publication_branch, validate_target
from src.agentauth.task_repository_amendment import AmendmentTree
from src.agentauth.task_repository_amendment import provider as github_provider
from src.agentauth.task_repository_policy import repository_digest
from src.agentauth.task_repository_scope import object_sha, projection, require, tree_sha


class RepairTree(AmendmentTree):
    async def expand(self, entries, parent=""):
        if not parent and not self.prefixes:
            self.prefixes = tuple(entries)
        await super().expand(entries, parent)


def bound(task_id, frozen, target):
    target = validate_target(target)
    require(target["repository_sha256"] == repository_digest(frozen))
    original = target["publication"]
    require(original["provider"] == frozen["binding"]["provider"] and original["repository_id"] == frozen["binding"]["repository_id"])
    require(original["branch"] == publication_branch(task_id, target))
    return target, original


def marker(task_id, manifest, target):
    from src.tasks.records import payload_digest

    return f"ADP-Task: {task_id}\nADP-Local-Commit: {manifest.local_head}\nADP-CI-Repair: {payload_digest(target)}"


def changed_paths(previous, following):
    paths = sorted(
        path
        for path in set(previous) | set(following)
        if ((previous[path].sha, previous[path].mode) if path in previous else None)
        != ((following[path].sha, following[path].mode) if path in following else None)
    )
    require(0 < len(paths) <= 100, "CI correction must have a bounded changed tree")
    for path in paths:
        require(
            all(mapping[path].mode == "100644" for mapping in (previous, following) if path in mapping),
            "CI correction supports regular text files only",
        )
        require(
            path.casefold() != ".gitlab-ci.yml" and not path.casefold().startswith((".gitlab/", ".github/workflows/")),
            "CI correction cannot change provider workflows",
        )
    return paths


def receipt(task_id, manifest, target, head, *, provider_tree=None):
    original = target["publication"]
    return {
        "schema_version": "1.0",
        "task_id": task_id,
        "provider": manifest.provider,
        "repository_id": manifest.repository_id,
        "source_revision": manifest.source_revision,
        "local_head": manifest.local_head,
        "tree": manifest.tree,
        "provider_head": head,
        "branch": original["branch"],
        "number": original["number"],
        "url": original["url"],
        "state": "open",
        "draft": False,
        "repair_target": target,
        **({"provider_tree": provider_tree} if provider_tree else {}),
    }


async def publish(*, db, tenant, task_id, frozen, manifest, title, reauthorize, target, provider_client=None):
    from src.agentauth.task_repository_publication import observe_task_change

    target, original = bound(task_id, frozen, target)
    binding = frozen["binding"]
    require(manifest.source_revision == original["source_revision"])
    # The parent is still open at exactly the protected original head and tree.
    await observe_task_change(
        db=db,
        tenant=tenant,
        task_id=target["source_task_id"],
        frozen=frozen,
        receipt=original,
        reauthorize=reauthorize,
        provider_client=provider_client,
    )
    if binding["provider"] == "gitlab":
        return await publish_gitlab(
            db=db,
            tenant=tenant,
            task_id=task_id,
            frozen=frozen,
            manifest=manifest,
            title=title,
            reauthorize=reauthorize,
            target=target,
            provider_client=provider_client,
        )
    async with github_provider(
        db=db, tenant=tenant, frozen=frozen, publication=original, reauthorize=reauthorize, write=True, provider_client=provider_client
    ) as api:
        state = await api.read_repository()
        require(
            state["branch_head"] == original["provider_head"] and state["default_branch_head"] == manifest.source_revision,
            "CI correction source or target moved",
        )
        prefixes = binding.get("path_prefixes", [])
        base = await RepairTree(api, prefixes).load(manifest.source_revision)
        require(projection(base.files) == manifest.base_tree)
        expected_projection, expected_tree = base.overlay(manifest.file_changes())
        require(expected_projection == manifest.tree)
        previous = await RepairTree(api, prefixes).load(original["provider_head"])
        require(projection(previous.files) == original["tree"])
        from src.agentauth.task_gitlab_publication import overlay

        following = overlay(base.files, manifest.file_changes())
        paths = changed_paths(previous.files, following)
        supplied = {change.path: change for change in manifest.file_changes()}
        additions, deletions = [], []
        size = 0
        for path in paths:
            if path not in following:
                deletions.append({"path": path})
                continue
            raw = supplied[path].content if path in supplied else await api.blob(base.files[path])
            require(object_sha("blob", raw) == following[path].sha)
            size += len(raw)
            additions.append({"path": path, "contents": base64.b64encode(raw).decode()})
        require(size <= 192 * 1024)
        response = await api._call(
            "POST",
            "/graphql",
            json={
                "query": "mutation($input:CreateCommitOnBranchInput!) { createCommitOnBranch(input:$input) { commit { oid } } }",
                "variables": {
                    "input": {
                        "branch": {"repositoryNameWithOwner": binding["repository"], "branchName": original["branch"]},
                        "expectedHeadOid": original["provider_head"],
                        "message": {"headline": title, "body": marker(task_id, manifest, target)},
                        "fileChanges": {"additions": additions, "deletions": deletions},
                    }
                },
            },
        )
        head = (((response.get("data") or {}).get("createCommitOnBranch") or {}).get("commit") or {}).get("oid")
        require(not response.get("errors") and isinstance(head, str))
        result = receipt(task_id, manifest, target, head, provider_tree=expected_tree if prefixes else None)
    return await observe(
        db=db, tenant=tenant, task_id=task_id, frozen=frozen, receipt=result, reauthorize=reauthorize, provider_client=provider_client
    )


async def publish_gitlab(*, db, tenant, task_id, frozen, manifest, title, reauthorize, target, provider_client=None):
    from src.agentauth.task_gitlab_connection import task_client
    from src.agentauth.task_gitlab_publication import assigned, overlay
    from src.agentauth.task_gitlab_source import branch, repository, tree

    binding, original = frozen["binding"], target["publication"]
    async with task_client(db=db, tenant=tenant, binding=binding, reauthorize=reauthorize, provider_client=provider_client) as api:
        project = await repository(api, binding)
        require(await branch(api, binding["base_branch"]) == manifest.source_revision)
        base, _ = await tree(api, manifest.source_revision)
        require(projection(base) == manifest.base_tree)
        following = overlay(base, manifest.file_changes())
        require(projection(following) == manifest.tree)
        previous, _ = await tree(api, original["provider_head"])
        require(projection(previous) == original["tree"])
        paths = changed_paths(previous, following)
        require((project.get("ci_config_path") or ".gitlab-ci.yml") not in paths)
        supplied = {change.path: change for change in manifest.file_changes()}
        actions, size = [], 0
        for path in paths:
            action = {"action": "delete" if path not in following else "update" if path in previous else "create", "file_path": path}
            if path in previous:
                current = await api.get("/repository/files/" + quote(path, safe=""), params={"ref": original["provider_head"]})
                require(current.get("blob_id") == previous[path].sha and current.get("commit_id") == original["provider_head"])
                action["last_commit_id"] = current["last_commit_id"]
            if path in following:
                if path in supplied:
                    raw = supplied[path].content
                else:
                    initial = await api.get("/repository/files/" + quote(path, safe=""), params={"ref": manifest.source_revision})
                    require(initial.get("blob_id") == following[path].sha and initial.get("encoding") == "base64")
                    raw = base64.b64decode(initial["content"], validate=True)
                require(object_sha("blob", raw) == following[path].sha)
                size += len(raw)
                action.update(content=base64.b64encode(raw).decode(), encoding="base64")
            actions.append(action)
        require(size <= 192 * 1024)
        pull = await api.merge_request(original["number"])
        assigned(pull, binding, original["branch"])
        require(
            pull["sha"] == original["provider_head"]
            and pull["state"] == "opened"
            and await branch(api, original["branch"]) == original["provider_head"]
        )
        # GitLab checks each touched file's native last_commit_id. A concurrent
        # unrelated append is detected by the exact parent/tree readback below;
        # that uncertain effect is never retried or represented as validated.
        value, _ = await api.request(
            "POST",
            "/repository/commits",
            body={
                "branch": original["branch"],
                "commit_message": title + "\n\n" + marker(task_id, manifest, target),
                "actions": actions,
                "force": False,
            },
        )
        result = receipt(task_id, manifest, target, value.get("id"))
    return await observe(
        db=db, tenant=tenant, task_id=task_id, frozen=frozen, receipt=result, reauthorize=reauthorize, provider_client=provider_client
    )


async def observe(*, db, tenant, task_id, frozen, receipt, reauthorize, provider_client=None):
    from types import SimpleNamespace

    from src.agentauth.task_repository_publication import publication_url

    target, original = bound(task_id, frozen, receipt["repair_target"])
    binding = frozen["binding"]
    require(
        receipt["task_id"] == task_id
        and receipt["provider"] == binding["provider"]
        and receipt["repository_id"] == binding["repository_id"]
        and receipt["source_revision"] == original["source_revision"]
        and receipt["number"] == original["number"]
        and receipt["branch"] == original["branch"]
        and receipt["url"] == publication_url(binding, original["number"])
    )
    expected_marker = marker(task_id, SimpleNamespace(local_head=receipt["local_head"]), target)
    head = receipt["provider_head"]
    if binding["provider"] == "gitlab":
        from src.agentauth.task_gitlab_connection import task_client
        from src.agentauth.task_gitlab_publication import assigned
        from src.agentauth.task_gitlab_source import branch, repository, tree

        async with task_client(db=db, tenant=tenant, binding=binding, reauthorize=reauthorize, provider_client=provider_client) as api:
            await repository(api, binding)
            files, commit = await tree(api, head)
            pull = await api.merge_request(original["number"])
            assigned(pull, binding, original["branch"])
            require(
                projection(files) == receipt["tree"]
                and commit.get("parent_ids") == [original["provider_head"]]
                and commit.get("message", "").rstrip("\n").endswith(expected_marker)
                and pull["sha"] == head
                and pull["state"] == "opened"
                and await branch(api, original["branch"]) == head
                and f"<!-- adp-task:{target['source_task_id']} -->" in pull.get("description", "")
            )
            await api.authorize()
    else:
        async with github_provider(
            db=db, tenant=tenant, frozen=frozen, publication=original, reauthorize=reauthorize, provider_client=provider_client
        ) as api:
            pull = await api._call("GET", f"/repos/{binding['repository']}/pulls/{original['number']}")
            api._require_assigned_pull_request(pull)
            current = await RepairTree(api, binding.get("path_prefixes", [])).load(head)
            commit = await api._call("GET", f"/repos/{binding['repository']}/git/commits/{head}")
            state = await api.read_repository()
            require(
                pull.get("head", {}).get("sha") == head
                and pull.get("state") == "open"
                and pull.get("draft") is False
                and state["branch_head"] == head
                and projection(current.files) == receipt["tree"]
                and tree_sha(current.root) == receipt.get("provider_tree", receipt["tree"])
                and [p.get("sha") for p in commit.get("parents", [])] == [original["provider_head"]]
                and commit.get("message", "").rstrip("\n").endswith(expected_marker)
            )
            await reauthorize()
    return dict(receipt)
