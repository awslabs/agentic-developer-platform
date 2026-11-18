"""Publish only a validated Task tree to its assigned GitLab branch and MR.

Branch creation must succeed as a new ref. Native writes are sent once by the
Task journal; partial/unknown outcomes stop for read-only reconciliation.
"""

from src.agentauth.task_gitlab_connection import task_client
from src.agentauth.task_gitlab_source import branch, repository, tree
from src.agentauth.task_repository_scope import Entry, object_sha, projection, require


def marker(task_id, local_head, operation_id=None):
    text = f"ADP-Task: {task_id}\nADP-Local-Commit: {local_head}"
    return text + ("\nADP-Publication-Operation: " + operation_id if operation_id else "")


def overlay(files, changes):
    candidate = dict(files)
    for change in changes:
        if change.deleted:
            require(change.path in candidate, "Task deletes an absent GitLab file")
            del candidate[change.path]
        else:
            candidate[change.path] = Entry(change.mode, object_sha("blob", change.content or b""))
    return candidate


def assigned(pull, binding, branch_name):
    require(
        pull.get("source_branch") == branch_name and pull.get("target_branch") == binding["base_branch"] and pull.get("draft") is False,
        "Task GitLab merge request assignment changed",
    )


async def publish(*, db, tenant, task_id, frozen, manifest, title, body, reauthorize, provider_client=None, publication_operation_id=None):
    from src.agentauth.task_repository_publication import publication_url, task_publication_branch

    binding = frozen["binding"]
    name = task_publication_branch(task_id, publication_operation_id)
    require(name != binding["base_branch"] and not binding.get("path_prefixes"))
    require(not binding.get("source_revision") or manifest.source_revision == binding["source_revision"])
    require(isinstance(title, str) and title.strip() and len(title) <= 255 and isinstance(body, str) and len(body.encode()) <= 16384)
    async with task_client(db=db, tenant=tenant, binding=binding, reauthorize=reauthorize, provider_client=provider_client) as api:
        project = await repository(api, binding)
        # Validation code cannot author native CI configuration in this path.
        config = project.get("ci_config_path") or ".gitlab-ci.yml"
        require(isinstance(config, str), "GitLab CI configuration is unavailable")
        changes = manifest.file_changes()
        require(
            all(
                change.path != config and change.path.casefold() != ".gitlab-ci.yml" and not change.path.casefold().startswith(".gitlab/")
                for change in changes
            ),
            "Task cannot modify GitLab CI configuration",
        )
        require(await branch(api, binding["base_branch"]) == manifest.source_revision, "Task GitLab base moved before publication")
        require(await branch(api, name, absent=True) is None, "Task GitLab branch already exists; reconcile publication")
        require(not await api.pages("/merge_requests", params={"source_branch": name, "state": "all"}), "Task GitLab merge request already exists")
        files, _ = await tree(api, manifest.source_revision)
        require(projection(files) == manifest.base_tree, "Task GitLab source differs from validated workspace")
        expected = overlay(files, changes)
        require(projection(expected) == manifest.tree, "Task GitLab changes differ from validated tree")
        # This native create refuses an existing branch. Never reset/adopt it.
        await api.request("POST", "/repository/branches", body={"branch": name, "ref": manifest.source_revision})
        require(await branch(api, name) == manifest.source_revision, "Task GitLab branch creation differs")
        require(await branch(api, binding["base_branch"]) == manifest.source_revision, "Task GitLab base moved before commit")
        actions = []
        for change, encoded in zip(changes, manifest.changes, strict=True):
            action = {"action": "delete" if change.deleted else "update" if change.path in files else "create", "file_path": change.path}
            if change.path in files:
                # GitLab checks the most recent commit touching each changed file.
                from urllib.parse import quote

                current = await api.get("/repository/files/" + quote(change.path, safe=""), params={"ref": manifest.source_revision})
                require(current.get("blob_id") == files[change.path].sha and current.get("commit_id") == manifest.source_revision)
                action["last_commit_id"] = current["last_commit_id"]
            if not change.deleted:
                action.update(content=encoded.content_base64, encoding="base64")
            actions.append(action)
            if not change.deleted and (
                (change.path in files and files[change.path].mode != change.mode) or (change.path not in files and change.mode == "100755")
            ):
                actions.append({"action": "chmod", "file_path": change.path, "execute_filemode": change.mode == "100755"})
        message_marker = marker(task_id, manifest.local_head, publication_operation_id)
        value, _ = await api.request(
            "POST",
            "/repository/commits",
            body={"branch": name, "commit_message": title + "\n\n" + message_marker, "actions": actions, "force": False},
        )
        head = value.get("id") if isinstance(value, dict) else None
        actual, commit = await tree(api, head)
        require(
            projection(actual) == manifest.tree
            and commit.get("parent_ids") == [manifest.source_revision]
            and commit.get("message", "").rstrip("\n").endswith(message_marker),
            "Task GitLab commit differs from validated publication",
        )
        require(await branch(api, name) == head, "Task GitLab publication branch moved")
        require(await branch(api, binding["base_branch"]) == manifest.source_revision, "Task GitLab base moved before merge request")
        description = body + f"\n\n<!-- adp-task:{task_id} -->"
        created, _ = await api.request(
            "POST",
            "/merge_requests",
            body={
                "source_branch": name,
                "target_branch": binding["base_branch"],
                "title": title,
                "description": description,
                "remove_source_branch": False,
            },
        )
        pull = await api.merge_request(created.get("iid"))
        assigned(pull, binding, name)
        require(pull.get("sha") == head and pull.get("state") == "opened" and pull.get("description") == description)
        await api.authorize()
        return {
            "schema_version": "1.0",
            "task_id": task_id,
            "provider": "gitlab",
            "repository_id": binding["repository_id"],
            "source_revision": manifest.source_revision,
            "local_head": manifest.local_head,
            "tree": manifest.tree,
            "provider_head": head,
            "branch": name,
            "number": pull["iid"],
            "url": publication_url(binding, pull["iid"]),
            "state": "open",
            "draft": False,
            **({"publication_operation_id": publication_operation_id} if publication_operation_id is not None else {}),
        }


async def observe(*, db, tenant, task_id, frozen, receipt, reauthorize, provider_client=None, publication_operation_id=None):
    from src.agentauth.task_repository_publication import publication_url, task_publication_branch

    binding = frozen["binding"]
    name = task_publication_branch(task_id, publication_operation_id)
    require(
        receipt.get("task_id") == task_id
        and receipt.get("provider") == "gitlab"
        and receipt.get("repository_id") == binding["repository_id"]
        and receipt.get("branch") == name
        and receipt.get("publication_operation_id") == publication_operation_id
        and type(receipt.get("number")) is int
        and receipt["number"] > 0
        and receipt.get("url") == publication_url(binding, receipt["number"]),
        "Task GitLab publication receipt identity differs",
    )
    async with task_client(db=db, tenant=tenant, binding=binding, reauthorize=reauthorize, provider_client=provider_client) as api:
        await repository(api, binding)
        pull = await api.merge_request(receipt["number"])
        assigned(pull, binding, name)
        files, commit = await tree(api, receipt["provider_head"])
        require(
            await branch(api, name) == receipt["provider_head"]
            and pull.get("sha") == receipt["provider_head"]
            and pull.get("state") == "opened"
            and projection(files) == receipt["tree"]
            and commit.get("parent_ids") == [receipt["source_revision"]]
            and commit.get("message", "").rstrip("\n").endswith(marker(task_id, receipt["local_head"], publication_operation_id))
            and f"<!-- adp-task:{task_id} -->" in pull.get("description", ""),
            "Task GitLab publication no longer matches validated completion",
        )
        await api.authorize()
        return dict(receipt)
