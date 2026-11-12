"""Bind Continuum's extracted archive namespace to the complete sealed manifest.

Continuum can report paths relative to the archive's sole top-level directory.
The stored archive is unchanged. Only that single, manifest-derived mapping is
supported; suffix matching is not evidence.
Provider patch bytes remain unchanged, including their native path namespace.
"""

import re

from l5_services.continuum_eligibility import manifest_digest
from l5_services.source_manifest import SourceIntegrityError, _safe_path


class ContinuumSourcePaths:
    def __init__(self, run, mapping=None):
        self.run = run
        paths = [_safe_path(item["path"]) for item in run.manifest["files"]]
        self.files = set(paths)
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

    def patch(self, patch):
        """Check every declared path, including renames, without editing a diff.

        This bounded contract accepts ordinary unquoted Git text-diff paths.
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
                match = re.fullmatch(r"diff --git a/([^\s\"]+) b/([^\s\"]+)", line)
                if match is None:
                    raise SourceIntegrityError("Continuum patch path format unsupported")
                current = match.groups()
                for path in current:
                    self.location(path)
            elif current is None:
                raise SourceIntegrityError("Continuum patch lacks a Git file header")
            elif line.startswith(("--- ", "+++ ")):
                old = line.startswith("--- ")
                value = line[4:]
                if value != "/dev/null" and value != ("a/" if old else "b/") + current[0 if old else 1]:
                    raise SourceIntegrityError("Continuum patch file headers disagree")
            elif line.startswith("@@ "):
                match = re.fullmatch(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@.*", line)
                if match is None:
                    raise SourceIntegrityError("Continuum patch hunk is malformed")
                old_left, new_left = (int(value) if value is not None else 1 for value in match.groups())
            elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
                kind, direction, path = line.split(" ", 2)
                if path != current[0 if direction == "from" else 1]:
                    raise SourceIntegrityError("Continuum patch rename headers disagree")
                self.location(path)
            elif (re.fullmatch(r"index [0-9a-f]+\.\.[0-9a-f]+(?: 100(?:644|755))?", line)
                  or re.fullmatch(r"(?:old mode|new mode|new file mode|deleted file mode) 100(?:644|755)", line)
                  or re.fullmatch(r"(?:dis)?similarity index \d+%", line)
                  or line == "\\ No newline at end of file"):
                continue
            else:
                raise SourceIntegrityError("Continuum patch metadata unsupported")
        if current is None or old_left or new_left:
            raise SourceIntegrityError("Continuum patch is incomplete")
