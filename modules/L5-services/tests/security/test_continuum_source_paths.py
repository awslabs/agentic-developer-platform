"""Observed S3 archive-root layout keeps exact source and patch lineage."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from l5_services.continuum_source_paths import ContinuumSourcePaths
from l5_services.source_manifest import SourceIntegrityError


def run(paths):
    source = {"record_type": "repository_commit", "record_revision": "a" * 40}
    return SimpleNamespace(input={"sources": [source]}, manifest={"sources": [source],
        "files": [{"path": path, "source_ref": source} for path in paths]})


def patch(path="python/main.py", *, destination=None):
    return {"repositoryName": "source", "format": "GIT_DIFF", "patch": (
        f"diff --git a/{path} b/{destination or path}\n"
        f"--- a/{path}\n+++ b/{destination or path}\n"
        "@@ -1 +1 @@\n-unsafe = True\n+unsafe = False\n")}


def test_exact_single_root_mapping_preserves_native_patch_bytes():
    source = run(["libs/python/main.py", "libs/python/test.py"])
    resolver = ContinuumSourcePaths(source)
    assert resolver.location("python/main.py") == "libs/python/main.py"
    proposal = patch()
    before = deepcopy(proposal)
    resolver.patch(proposal)
    mapping = resolver.mapping()
    assert mapping["repository_root"] == "libs/"
    assert mapping["source_ref"]["record_revision"] == "a" * 40
    assert len(mapping["manifest_sha256"]) == 64
    assert proposal == before
    assert ContinuumSourcePaths(source, mapping).location("python/test.py") == "libs/python/test.py"


@pytest.mark.parametrize("paths,native", [
    (["libs/python/main.py", "README.md"], "python/main.py"),
    (["libs/python/main.py", "other/python/test.py"], "python/main.py"),
    (["libs/python/main.py"], "main.py"),
    (["libs/python/main.py"], "wrapper/python/main.py"),
    (["libs/python/main.py"], "python/../python/main.py"),
    (["libs/python/main.py"], "/python/main.py"),
    (["libs/python/main.py"], "python\\main.py"),
    (["libs/python/main.py", "libs/libs/python/main.py"], "libs/python/main.py"),
])
def test_no_suffix_traversal_foreign_root_or_ambiguous_fallback(paths, native):
    with pytest.raises(SourceIntegrityError):
        ContinuumSourcePaths(run(paths)).location(native)


def test_mixed_finding_and_patch_namespaces_are_rejected():
    resolver = ContinuumSourcePaths(run(["libs/python/main.py"]))
    resolver.location("python/main.py")
    with pytest.raises(SourceIntegrityError):
        resolver.patch(patch("libs/python/main.py"))


@pytest.mark.parametrize("change", ["rename", "headers", "repository", "traversal", "symlink", "binary", "incomplete"])
def test_patch_cannot_escape_manifest_or_hide_other_path(change):
    resolver = ContinuumSourcePaths(run(["libs/python/main.py"]))
    proposal = patch()
    if change == "rename":
        proposal = patch(destination="outside.py")
    elif change == "headers":
        proposal["patch"] = proposal["patch"].replace("+++ b/python/main.py", "+++ b/outside.py")
    elif change == "repository":
        proposal["repositoryName"] = "different"
    elif change == "traversal":
        proposal = patch("../python/main.py")
    elif change == "symlink":
        proposal["patch"] = proposal["patch"].replace("--- a/", "new mode 120000\n--- a/")
    elif change == "binary":
        proposal["patch"] += "GIT binary patch\n"
    else:
        proposal["patch"] = proposal["patch"].replace("@@ -1 +1 @@", "@@ -1,2 +1,2 @@")
    with pytest.raises(SourceIntegrityError):
        resolver.patch(proposal)


def test_hunk_content_is_not_mistaken_for_file_header():
    resolver = ContinuumSourcePaths(run(["libs/python/main.py"]))
    proposal = patch()
    proposal["patch"] = proposal["patch"].replace("-unsafe = True", "--- a/not-a-header.py")
    resolver.patch(proposal)
    assert resolver.mapping()["repository_root"] == "libs/"


@pytest.mark.parametrize("changed", ["revision", "manifest", "root", "extra"])
def test_mapping_is_bound_to_complete_source_revision(changed):
    source = run(["libs/python/main.py"])
    resolver = ContinuumSourcePaths(source)
    resolver.location("python/main.py")
    mapping = deepcopy(resolver.mapping())
    if changed == "revision":
        mapping["source_ref"]["record_revision"] = "b" * 40
    elif changed == "manifest":
        source.manifest["files"].append({"path": "libs/python/test.py"})
    elif changed == "root":
        mapping["repository_root"] = "elsewhere/"
    else:
        mapping["shell"] = "untrusted"
    with pytest.raises(SourceIntegrityError):
        ContinuumSourcePaths(source, mapping)
