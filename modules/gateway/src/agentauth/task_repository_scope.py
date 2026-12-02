"""Explicit bounded Git source projections and verified full-tree overlays.

Unselected trees remain opaque immutable Git objects. Every selected tree is
enumerated completely; no truncation, link, or size limit silently drops files.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import re
import tarfile
from copy import deepcopy
from dataclasses import dataclass

import httpx

from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.github_provider import ArchiveSlice, ProviderUnavailableError

MAX_METADATA_BYTES = 1024 * 1024
MAX_TREE_READS = 256
MAX_METADATA_ENTRIES = 20000
MAX_SELECTED_FILES = 1000
MAX_SELECTED_BYTES = 16 * 1024 * 1024
MAX_SELECTED_BLOB_BYTES = 1024 * 1024
MAX_SCOPED_ARCHIVE_BYTES = 32 * 1024 * 1024
SHA = re.compile(r"^[a-f0-9]{40}$")


def require(value, message="Scoped repository metadata differs from its immutable source"):
    if not value:
        raise OperationRefusedError(message)


def object_sha(kind, content):
    return hashlib.sha1(kind.encode() + b" " + str(len(content)).encode() + b"\0" + content, usedforsecurity=False).hexdigest()


def selected(path, prefixes):
    return any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes)


@dataclass
class Entry:
    mode: str
    sha: str
    size: int | None = None
    children: dict | None = None


def tree_sha(entries):
    raw = bytearray()
    for name, entry in sorted(entries.items(), key=lambda item: (item[0] + ("/" if item[1].mode == "040000" else "")).encode()):
        digest = tree_sha(entry.children) if entry.children is not None else entry.sha
        raw.extend(f"{entry.mode.lstrip('0')} {name}".encode() + b"\0" + bytes.fromhex(digest))
    return object_sha("tree", bytes(raw))


def projection(files):
    root = {}
    for path, entry in files.items():
        current = root
        parts = path.split("/")
        for name in parts[:-1]:
            node = current.setdefault(name, Entry("040000", "", children={}))
            require(node.children is not None, "Selected source paths conflict")
            current = node.children
        require(parts[-1] not in current, "Selected source paths conflict")
        current[parts[-1]] = entry
    return tree_sha(root)


async def read_json(provider, path, maximum=None):
    """Read one fixed-provider response with a streaming allocation bound."""
    maximum = MAX_METADATA_BYTES if maximum is None else maximum
    await provider.reauthorize()
    try:
        async with provider._client.stream("GET", path, timeout=30) as response:
            if response.status_code >= 500 or response.status_code == 429:
                raise ProviderUnavailableError("Scoped repository read unavailable")
            require(response.status_code == 200, "Scoped repository read was refused")
            content = bytearray()
            async for chunk in response.aiter_bytes():
                content.extend(chunk)
                require(len(content) <= maximum, "Scoped repository response exceeds its bound")
    except httpx.TransportError:
        raise ProviderUnavailableError("Scoped repository read unavailable") from None
    try:
        value = json.loads(content)
    except (ValueError, UnicodeError):
        raise OperationRefusedError("Scoped repository response is malformed") from None
    require(isinstance(value, dict))
    await provider.reauthorize()
    return value


class ScopedTree:
    def __init__(self, provider, prefixes):
        self.provider, self.prefixes = provider, tuple(prefixes)
        self.reads, self.files, self.root, self.byte_length = 0, {}, {}, 0
        self.metadata_entries = 0

    async def read_tree(self, digest):
        self.reads += 1
        require(self.reads <= MAX_TREE_READS, "Selected directory enumeration exceeds its bound")
        value = await read_json(self.provider, f"/repos/{self.provider.repo}/git/trees/{digest}")
        require(value.get("sha") == digest and value.get("truncated") is False and isinstance(value.get("tree"), list))
        self.metadata_entries += len(value["tree"])
        require(self.metadata_entries <= MAX_METADATA_ENTRIES, "Scoped repository metadata exceeds its entry bound")
        entries = {}
        for item in value["tree"]:
            require(isinstance(item, dict))
            name, mode, sha = item.get("path"), item.get("mode"), item.get("sha")
            require(
                isinstance(name, str)
                and name not in {"", ".", ".."}
                and name.casefold() != ".git"
                and not re.search(r"[/\\\x00-\x1f\x7f:\ud800-\udfff]", name)
                and len(name.encode()) <= 4096
                and name not in entries
                and isinstance(sha, str)
                and SHA.fullmatch(sha)
            )
            require(
                isinstance(mode, str)
                and isinstance(item.get("type"), str)
                and (mode, item.get("type")) in {("040000", "tree"), ("100644", "blob"), ("100755", "blob"), ("120000", "blob"), ("160000", "commit")}
            )
            entries[name] = Entry(mode, sha, item.get("size"))
        require(tree_sha(entries) == digest, "Provider tree bytes do not match the selected Git object")
        return entries

    async def expand(self, entries, parent=""):
        for name, entry in entries.items():
            path = parent + name
            included = selected(path, self.prefixes)
            ancestor = any(prefix.startswith(path + "/") for prefix in self.prefixes)
            if not included and not ancestor:
                continue
            require(len(path) <= 4096 and len(path.split("/")) <= 31, "Selected source path exceeds workspace bounds")
            if entry.mode == "040000":
                entry.children = await self.read_tree(entry.sha)
                await self.expand(entry.children, path + "/")
            else:
                require(included and entry.mode in {"100644", "100755"}, "Selected source includes a link, submodule, or missing path")
                require(type(entry.size) is int and 0 <= entry.size <= MAX_SELECTED_BLOB_BYTES, "Selected source file exceeds its bound")
                self.byte_length += entry.size
                self.files[path] = entry
                require(
                    len(self.files) <= MAX_SELECTED_FILES and self.byte_length <= MAX_SELECTED_BYTES, "Selected source exceeds its file or byte bound"
                )

    async def load(self, revision):
        commit = await read_json(self.provider, f"/repos/{self.provider.repo}/git/commits/{revision}")
        require(isinstance(commit.get("tree"), dict))
        digest = commit.get("tree", {}).get("sha")
        require(commit.get("sha") == revision and isinstance(digest, str) and SHA.fullmatch(digest))
        self.root = await self.read_tree(digest)
        await self.expand(self.root)
        require(
            all(any(path == prefix or path.startswith(prefix + "/") for path in self.files) for prefix in self.prefixes),
            "An enrolled source path is missing or empty",
        )
        require(tree_sha(self.root) == digest)
        return self

    async def archive(self, revision):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w", format=tarfile.PAX_FORMAT) as archive:
            for path, entry in sorted(self.files.items()):
                blob = await read_json(self.provider, f"/repos/{self.provider.repo}/git/blobs/{entry.sha}", 2 * MAX_SELECTED_BLOB_BYTES)
                require(blob.get("sha") == entry.sha and blob.get("encoding") == "base64" and blob.get("size") == entry.size)
                require(isinstance(blob.get("content"), str))
                try:
                    raw = base64.b64decode("".join(blob["content"].split()), validate=True)
                except (KeyError, TypeError, ValueError):
                    raise OperationRefusedError("Selected blob content is malformed") from None
                require(len(raw) == entry.size and object_sha("blob", raw) == entry.sha, "Selected blob content differs from its Git object")
                info = tarfile.TarInfo("source/" + path)
                info.size, info.mode = len(raw), int(entry.mode, 8) & 0o777
                archive.addfile(info, io.BytesIO(raw))
        content = gzip.compress(stream.getvalue(), mtime=0)
        require(len(content) <= MAX_SCOPED_ARCHIVE_BYTES, "Selected source archive exceeds transfer bound")
        await self.provider.reauthorize()
        return ArchiveSlice(commit_sha=revision, total_bytes=len(content), digest=hashlib.sha256(content).hexdigest(), content=content)

    def overlay(self, changes):
        root, files = deepcopy(self.root), dict(self.files)
        for change in changes:
            require(selected(change.path, self.prefixes), "Publication changes an unenrolled path")
            current, ancestors = root, []
            parts = change.path.split("/")
            for name in parts[:-1]:
                if name not in current:
                    require(not change.deleted, "Publication deletes an absent file")
                    current[name] = Entry("040000", "", children={})
                entry = current[name]
                require(entry.mode == "040000" and entry.children is not None, "Publication path conflicts with source tree")
                ancestors.append((current, name))
                current = entry.children
            name = parts[-1]
            if change.deleted:
                require(name in current and current[name].mode in {"100644", "100755"}, "Publication deletes an absent or unsupported file")
                del current[name]
                files.pop(change.path)
                for parent, directory in reversed(ancestors):
                    if parent[directory].children:
                        break
                    del parent[directory]
            else:
                require(name not in current or current[name].mode in {"100644", "100755"}, "Publication replaces a directory or unsupported file")
                raw = change.content or b""
                entry = Entry(change.mode, object_sha("blob", raw), len(raw))
                current[name] = files[change.path] = entry
        require(
            len(files) <= MAX_SELECTED_FILES and sum(entry.size for entry in files.values()) <= MAX_SELECTED_BYTES,
            "Publication exceeds selected source bounds",
        )
        return projection(files), tree_sha(root)
