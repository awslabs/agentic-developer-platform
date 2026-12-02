"""Retained source reconstruction matches Git without executing repository code."""

import hashlib
import io
import subprocess
import tarfile
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.agentauth.task_retained_source import source_files, tree
from src.tasks.records import payload_digest


def test_tree_matches_native_git_with_modes_nested_paths_and_ordering(tmp_path):
    files = {
        "dir/a": ("100644", b"a\n"),
        "dir.extra": ("100644", b"x"),
        "script": ("100755", b"echo ok\n"),
        ".gitignore": ("100644", b"ignored\n"),
        "ignored": ("100644", b"force retained\n"),
    }
    for path, (mode, content) in files.items():
        dest = tmp_path / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
        dest.chmod(int(mode, 8))
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "--all", "--force"], cwd=tmp_path, check=True)
    expected = subprocess.check_output(["git", "write-tree"], cwd=tmp_path, text=True).strip()
    assert tree(files) == expected


@pytest.mark.parametrize("fault", ["traversal", "git", "symlink", "hardlink", "duplicate", "roots", "parent"])
def test_native_archive_metadata_never_widens_source_scope(fault):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        name = {"traversal": "root/../outside", "git": "root/.GIT/config"}.get(fault, "root/file")
        entry = tarfile.TarInfo(name)
        if fault in {"symlink", "hardlink"}:
            entry.type = tarfile.SYMTYPE if fault == "symlink" else tarfile.LNKTYPE
            entry.linkname = "outside"
        archive.addfile(entry, io.BytesIO())
        if fault in {"duplicate", "roots", "parent"}:
            second = tarfile.TarInfo({"duplicate": name, "roots": "other/file", "parent": name + "/child"}[fault])
            archive.addfile(second, io.BytesIO())
    raw = output.getvalue()
    digest = hashlib.sha256(raw).hexdigest()
    source = {
        "binding": {},
        "archive_sha256": digest,
        "byte_length": len(raw),
        "chunk_bytes": 512 * 1024,
        "chunk_sha256": [digest],
        "object_key": "tasks/sources/" + payload_digest({}) + "/" + digest,
    }
    reader = SimpleNamespace(bucket="fixture", s3=SimpleNamespace(get_object=Mock(return_value={"Body": io.BytesIO(raw)})))
    with pytest.raises(ValueError):
        source_files(reader, source)
