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


def creation(path="python/tests/new_test.py"):
    return (f"diff --git a/{path} b/{path}\n"
            "new file mode 100644\nindex 0000000..123abcd\n"
            f"--- /dev/null\n+++ b/{path}\n"
            "@@ -0,0 +1,2 @@\n+assert safe()\n+assert regression()\n")


@pytest.mark.parametrize("stripped", [False, True])
def test_patch_can_add_regression_test_without_changing_native_bytes(stripped):
    source = run(["libs/python/main.py"])
    resolver = ContinuumSourcePaths(source)
    prefix = "" if stripped else "libs/"
    proposal = patch(prefix + "python/main.py")
    proposal["patch"] += creation(prefix + "python/tests/new_test.py")
    original = deepcopy(proposal)
    resolver.patch(proposal)
    assert proposal == original
    assert resolver.mapping()["repository_root"] == ("libs/" if stripped else "")
    # Retained mapping supports the same checks during repair preparation.
    ContinuumSourcePaths(source, resolver.mapping()).patch(proposal)
    assert source.manifest["files"] == [{"path": "libs/python/main.py", "source_ref": source.input["sources"][0]}]


@pytest.mark.parametrize("change", [
    "unmarked", "existing", "directory", "file_parent", "traversal", "absolute", "git_metadata",
    "old_header", "new_header", "different_paths", "old_lines", "old_index", "mode", "mixed_mode",
    "rename", "duplicate", "duplicate_header", "incomplete", "excluded",
])
def test_creations_require_absence_scope_and_empty_preimage(change):
    source = run(["libs/python/main.py"])
    resolver = ContinuumSourcePaths(source)
    resolver.location("python/main.py")
    contents = creation()
    destinations = {"existing": "python/main.py", "directory": "python", "file_parent": "python/main.py/child",
                    "traversal": "../outside.py", "absolute": "/outside.py", "git_metadata": ".git/config"}
    if change in destinations:
        contents = creation(destinations[change])
    elif change == "unmarked":
        contents = contents.replace("new file mode 100644\n", "")
    elif change == "old_header":
        contents = contents.replace("--- /dev/null", "--- a/python/tests/new_test.py")
    elif change == "new_header":
        contents = contents.replace("+++ b/python/tests/new_test.py", "+++ /dev/null")
    elif change == "different_paths":
        contents = contents.replace("diff --git a/python/tests/new_test.py", "diff --git a/python/main.py")
    elif change == "old_lines":
        contents = contents.replace("@@ -0,0 +1,2 @@", "@@ -1,1 +1,2 @@\n-previous()")
    elif change == "old_index":
        contents = contents.replace("0000000..", "abc1234..")
    elif change == "mode":
        contents = contents.replace("100644", "120000")
    elif change == "mixed_mode":
        contents = contents.replace("new file mode 100644", "new file mode 100644\nold mode 100755")
    elif change == "rename":
        contents = contents.replace("--- /dev/null", "rename from python/tests/new_test.py\n--- /dev/null")
    elif change == "duplicate":
        contents += contents
    elif change == "duplicate_header":
        contents = contents.replace("--- /dev/null", "--- /dev/null\n--- /dev/null")
    elif change == "incomplete":
        contents = contents.replace("+assert regression()\n", "")
    elif change == "excluded":
        source.manifest["exclusions"] = ["libs/python/tests"]
    with pytest.raises(SourceIntegrityError):
        resolver.patch({"patch": contents})


def test_creation_alone_cannot_guess_a_namespace_or_prove_a_finding_location():
    resolver = ContinuumSourcePaths(run(["libs/python/main.py"]))
    with pytest.raises(SourceIntegrityError, match="verified source namespace"):
        resolver.patch({"patch": creation()})
    resolver.location("python/main.py")
    resolver.patch({"patch": creation()})
    with pytest.raises(SourceIntegrityError, match="sealed source mapping"):
        resolver.location("python/tests/new_test.py")


@pytest.mark.parametrize("reverse", [False, True])
def test_new_files_cannot_collide_with_each_others_directories(reverse):
    resolver = ContinuumSourcePaths(run(["libs/python/main.py"]))
    resolver.location("python/main.py")
    parts = [creation("python/new"), creation("python/new/child.py")]
    with pytest.raises(SourceIntegrityError, match="overlaps"):
        resolver.patch({"patch": "".join(reversed(parts) if reverse else parts)})
