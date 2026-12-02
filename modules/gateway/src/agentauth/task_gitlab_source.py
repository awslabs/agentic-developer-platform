"""Bounded, immutable GitLab snapshots with Git blob/tree verification."""

import gzip
import hashlib
import io
import re
import tarfile
from urllib.parse import quote

from src.agentauth.github_provider import ArchiveSlice, ProviderUnavailableError
from src.agentauth.task_gitlab_connection import task_client
from src.agentauth.task_repository_scope import Entry, object_sha, projection, require

SHA = re.compile(r"[a-f0-9]{40}")
MAX_FILES = 1000
MAX_BYTES = 16 * 1024 * 1024
MAX_ARCHIVE = 32 * 1024 * 1024


def safe_path(path):
    return (
        isinstance(path, str)
        and 0 < len(path) <= 4096
        and len(path.split("/")) <= 32
        and not re.search(r"[\\\x00-\x1f\x7f:\ud800-\udfff]", path)
        and all(part not in {"", ".", ".."} and part.casefold() != ".git" for part in path.split("/"))
    )


async def repository(api, binding):
    value = await api.get("/")
    require(
        isinstance(value, dict)
        and value.get("id") == int(binding["repository_id"])
        and value.get("path_with_namespace") == binding["repository"]
        and value.get("archived") is False,
        "Task GitLab repository identity changed",
    )
    return value


async def branch(api, name, *, absent=False):
    value = await api.get("/repository/branches/" + quote(name, safe=""), absent=absent)
    if value is None and absent:
        return None
    require(isinstance(value, dict) and value.get("name") == name)
    head = (value.get("commit") or {}).get("id")
    require(isinstance(head, str) and SHA.fullmatch(head))
    return head


async def tree(api, revision):
    require(isinstance(revision, str) and SHA.fullmatch(revision))
    commit = await api.get("/repository/commits/" + revision)
    require(isinstance(commit, dict) and commit.get("id") == revision)
    rows = await api.pages("/repository/tree", params={"ref": revision, "recursive": "true"})
    require(len(rows) <= 2 * MAX_FILES, "Task GitLab tree exceeds its entry bound")
    files, directories, seen = {}, {}, set()
    for row in rows:
        require(isinstance(row, dict))
        path, mode, digest = row.get("path"), row.get("mode"), row.get("id")
        require(safe_path(path) and path not in seen and isinstance(digest, str) and SHA.fullmatch(digest))
        seen.add(path)
        if mode == "040000" and row.get("type") == "tree":
            directories[path] = digest
        else:
            require(mode in {"100644", "100755"} and row.get("type") == "blob", "Task GitLab source contains a link or submodule")
            files[path] = Entry(mode, digest)
    require(0 < len(files) <= MAX_FILES, "Task GitLab source exceeds its file bound")
    for path, digest in directories.items():
        nested = {name[len(path) + 1 :]: entry for name, entry in files.items() if name.startswith(path + "/")}
        require(nested and projection(nested) == digest, "Task GitLab directory listing is incomplete")
    required_dirs = {"/".join(path.split("/")[:i]) for path in files for i in range(1, len(path.split("/")))}
    require(required_dirs == set(directories), "Task GitLab directory metadata is incomplete")
    return files, commit


def checked_archive(content, files):
    """Discard provider archive metadata and produce one verified regular-file tar."""
    require(len(content) <= MAX_ARCHIVE)
    seen, total, root = set(), 0, None
    output = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(content), mode="r|gz") as incoming, tarfile.open(fileobj=output, mode="w") as outgoing:
        for count, item in enumerate(incoming):
            require(count <= 3 * MAX_FILES, "Task GitLab archive exceeds its entry bound")
            name = item.name.rstrip("/")
            require(safe_path(name))
            parts = name.split("/", 1)
            root = root or parts[0]
            require(parts[0] == root)
            if item.isdir():
                require(len(parts) == 1 or any(path.startswith(parts[1] + "/") for path in files))
                continue
            require(item.isfile() and len(parts) == 2 and parts[1] in files and parts[1] not in seen)
            path, entry = parts[1], files[parts[1]]
            # Git tracks the executable flag, while git archive applies tar.umask
            # to read/write bits (normally 0664/0775). The verified Git tree owns
            # the staged mode; archive metadata cannot add executable/special bits.
            require(0 <= item.size <= MAX_BYTES - total and item.mode & ~0o777 == 0 and item.mode & 0o111 == int(entry.mode, 8) & 0o111)
            reader = incoming.extractfile(item)
            data = reader.read(item.size + 1)
            require(len(data) == item.size and object_sha("blob", data) == entry.sha, "Task GitLab archive differs from pinned tree")
            total += len(data)
            seen.add(path)
            info = tarfile.TarInfo("source/" + path)
            info.mode, info.size = int(entry.mode, 8) & 0o777, len(data)
            outgoing.addfile(info, io.BytesIO(data))
    require(seen == set(files), "Task GitLab archive omits tracked files")
    return gzip.compress(output.getvalue(), mtime=0)


async def fetch(*, db, tenant, frozen, reauthorize, provider_client=None, selected_commit=None, on_selected=None):
    binding = frozen["binding"]
    require(not binding.get("path_prefixes"), "GitLab Task source requires a complete snapshot")
    async with task_client(db=db, tenant=tenant, binding=binding, reauthorize=reauthorize, provider_client=provider_client) as api:
        await repository(api, binding)
        head = await branch(api, binding["base_branch"])
        require(not binding.get("source_revision") or head == binding["source_revision"], "Task GitLab branch moved from its enrolled revision")
        require(selected_commit is None or head == selected_commit, "Task GitLab branch moved from its selected commit")
        await api.authorize()
        if on_selected is not None:
            await on_selected(head)
        files, _ = await tree(api, head)
        await api.authorize()
        async with api.client.stream(
            "GET",
            api.root + "/repository/archive.tar.gz",
            params={"sha": head},
            headers={"PRIVATE-TOKEN": api.credential["token"]},
            timeout=120,
            follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise ProviderUnavailableError("Task GitLab archive unavailable")
            content = bytearray()
            async for chunk in response.aiter_bytes():
                content.extend(chunk)
                require(len(content) <= MAX_ARCHIVE, "Task GitLab archive exceeds transfer bound")
        try:
            archive = checked_archive(bytes(content), files)
        except (tarfile.TarError, EOFError, ValueError):
            require(False, "Task GitLab source archive is malformed")
        await api.authorize()
        return ArchiveSlice(commit_sha=head, total_bytes=len(archive), digest=hashlib.sha256(archive).hexdigest(), content=archive)
