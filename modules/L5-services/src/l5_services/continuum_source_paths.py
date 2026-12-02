"""Bind Continuum's extracted archive namespace to the complete sealed manifest.

Continuum can report paths relative to the archive's sole top-level directory.
The stored archive is unchanged. Only that single, manifest-derived mapping is
supported; suffix matching is not evidence.
Provider patch bytes remain unchanged, including their native path namespace.
"""

import re

from l5_services.continuum_eligibility import manifest_digest
from l5_services.source_manifest import SourceIntegrityError, _safe_path


def _parents(path):
    while "/" in path:
        path = path.rsplit("/", 1)[0]
        yield path


class ContinuumSourcePaths:
    def __init__(self, run, mapping=None):
        self.run = run
        paths = [_safe_path(item["path"]) for item in run.manifest["files"]]
        self.files = set(paths)
        self.directories = {parent for path in paths for parent in _parents(path)}
        if len(paths) != len(self.files):
            raise SourceIntegrityError("duplicate Continuum manifest path")
        roots = {path.split("/", 1)[0] for path in paths}
        self.prefix = next(iter(roots)) + "/" if len(roots) == 1 and all("/" in path for path in paths) else None
        self.root = None
        if mapping is not None:
            root = mapping.get("repository_root") if isinstance(mapping, dict) else None
            if root not in {"", self.prefix}:
                raise SourceIntegrityError("Continuum path mapping outside sealed archive")
            self.root = root
            if mapping != self.mapping():
                raise SourceIntegrityError("Continuum path mapping differs from sealed source")

    def location(self, native_path):
        path = _safe_path(native_path)
        candidates = [(path, "")] if path in self.files else []
        if self.prefix and self.prefix + path in self.files:
            candidates.append((self.prefix + path, self.prefix))
        if len(candidates) != 1:
            raise SourceIntegrityError("Continuum path has no unique sealed source mapping")
        selected, root = candidates[0]
        if self.root is not None and self.root != root:
            raise SourceIntegrityError("Continuum evidence mixes source namespaces")
        self.root = root
        return selected

    def mapping(self):
        return {"schema_version": "1.0", "native_repository_name": "source",
                "repository_root": self.root or "", "manifest_sha256": manifest_digest(self.run),
                "source_ref": self.run.input["sources"][0]}

    def _new_file(self, native_path, created, created_directories):
        """Bind an explicit creation to the already established source namespace.

        An absent excluded path is not proof of an absent repository file. Keep
        creations within captured scope, and reject file/directory collisions.
        """
        path = _safe_path(native_path)
        if self.root is None:
            raise SourceIntegrityError("Continuum creation has no verified source namespace")
        selected = _safe_path(self.root + path)
        parents = tuple(_parents(selected))
        if (any(part.casefold() == ".git" for part in selected.split("/"))
                or any(selected == excluded or selected.startswith(excluded.rstrip("/") + "/")
                       for excluded in self.run.manifest.get("exclusions", []))
                or selected in self.files or selected in self.directories
                or selected in created or selected in created_directories
                or any(parent in self.files or parent in created for parent in parents)):
            raise SourceIntegrityError("Continuum creation overlaps existing or excluded source")
        created.add(selected)
        created_directories.update(parents)

    def patch(self, patch):
        """Check every declared path, including renames, without editing a diff.

        This bounded contract accepts ordinary unquoted Git text-diff paths.
        Explicit new regular files require an absent path in the established
        namespace, a /dev/null preimage and addition-only hunks. Existing-file
        edits still require exact sealed paths. Native diff bytes stay intact.
        Unknown/binary/quoted formats require review instead of path guessing.
        Hunk line counts distinguish file headers from removed source text.
        """
        if patch.get("format", "GIT_DIFF") != "GIT_DIFF" or patch.get("repositoryName", "source") != "source":
            raise SourceIntegrityError("Continuum patch repository or format unverified")
        content = patch.get("patch")
        if not isinstance(content, str) or not content:
            raise SourceIntegrityError("Continuum patch has no text")
        current = None
        old_left = new_left = 0
        created, created_directories = set(), set()
        creation = False
        headers, hunks, modes, indices = {}, [], [], []
        moved = False

        def finish():
            if current is None:
                return
            if old_left or new_left:
                raise SourceIntegrityError("Continuum patch is incomplete")
            if creation:
                if (current[0] != current[1] or modes != ["new file mode"] or moved
                        or headers != {"old": "/dev/null", "new": "b/" + current[1]}
                        or not hunks or any(old_start != 0 or old_count != 0 or new_start < 1 or new_count < 1
                                            for old_start, old_count, new_start, new_count in hunks)
                        or any(old_hash.strip("0") for old_hash in indices)):
                    raise SourceIntegrityError("Continuum creation lacks an empty regular-file preimage")
                self._new_file(current[1], created, created_directories)
            else:
                for path in current:
                    self.location(path)

        for line in content.splitlines():
            if old_left or new_left:
                if line == "\\ No newline at end of file":
                    continue
                if not line or line[0] not in " +-":
                    raise SourceIntegrityError("Continuum patch hunk is malformed")
                old_left -= line[0] in " -"
                new_left -= line[0] in " +"
                if min(old_left, new_left) < 0:
                    raise SourceIntegrityError("Continuum patch hunk is malformed")
                continue
            if line.startswith("diff --git "):
                finish()
                match = re.fullmatch(r"diff --git a/([^\s\"]+) b/([^\s\"]+)", line)
                if match is None:
                    raise SourceIntegrityError("Continuum patch path format unsupported")
                current = match.groups()
                creation, moved = False, False
                headers, hunks, modes, indices = {}, [], [], []
            elif current is None:
                raise SourceIntegrityError("Continuum patch lacks a Git file header")
            elif line.startswith(("--- ", "+++ ")):
                old = line.startswith("--- ")
                value = line[4:]
                if value != "/dev/null" and value != ("a/" if old else "b/") + current[0 if old else 1]:
                    raise SourceIntegrityError("Continuum patch file headers disagree")
                key = "old" if old else "new"
                if key in headers:
                    raise SourceIntegrityError("Continuum patch repeats a file header")
                headers[key] = value
            elif line.startswith("@@ "):
                match = re.fullmatch(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@.*", line)
                if match is None:
                    raise SourceIntegrityError("Continuum patch hunk is malformed")
                old_start, old_count, new_start, new_count = match.groups()
                old_left, new_left = (int(value) if value is not None else 1 for value in (old_count, new_count))
                hunks.append((int(old_start), old_left, int(new_start), new_left))
            elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
                kind, direction, path = line.split(" ", 2)
                if path != current[0 if direction == "from" else 1]:
                    raise SourceIntegrityError("Continuum patch rename headers disagree")
                moved = True
            elif match := re.fullmatch(r"index ([0-9a-f]+)\.\.[0-9a-f]+(?: 100(?:644|755))?", line):
                indices.append(match.group(1))
            elif match := re.fullmatch(r"(old mode|new mode|new file mode|deleted file mode) 100(?:644|755)", line):
                modes.append(match.group(1))
                creation = creation or match.group(1) == "new file mode"
            elif (re.fullmatch(r"(?:dis)?similarity index \d+%", line)
                  or line == "\\ No newline at end of file"):
                continue
            else:
                raise SourceIntegrityError("Continuum patch metadata unsupported")
        if current is None or old_left or new_left:
            raise SourceIntegrityError("Continuum patch is incomplete")
        finish()
