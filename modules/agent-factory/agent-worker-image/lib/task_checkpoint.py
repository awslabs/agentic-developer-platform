"""Restore an attached repository checkpoint under current Task write authority.

This generic input carries source bytes, never commands or validation approval.
The same bounded tree reconstruction used by detached validation applies it.
"""

import hashlib
import json
import re

from lib.codex_validation_source import apply_validation_manifest
from lib.codex_workspace import WorkspaceError


def restore_checkpoint(client, *, attempt, workspace, pointer, artifacts, tools):
    if (not isinstance(pointer, dict)
            or set(pointer) != {"schema_version", "artifact_id", "content_sha256", "pointer", "tree"}
            or pointer["schema_version"] != "1.0"
            or not isinstance(pointer["tree"], str) or not re.fullmatch(r"[a-f0-9]{40}", pointer["tree"])
            or not {"repository.write", "repository.commit"}.issubset(tools)
            or not isinstance(pointer["pointer"], str) or len(pointer["pointer"]) > 512
            or not pointer["pointer"].startswith("/")):
        raise WorkspaceError("Repository checkpoint input is invalid")
    matching = [(ref, raw) for ref, raw in artifacts if ref.get("artifact_id") == pointer["artifact_id"]]
    if len(matching) != 1:
        raise WorkspaceError("Repository checkpoint artifact is not attached")
    ref, raw = matching[0]
    if (ref.get("content_type") != "application/json" or not 0 < len(raw) <= 262144
            or ref.get("byte_length") != len(raw) or ref.get("content_sha256") != pointer["content_sha256"]
            or hashlib.sha256(raw).hexdigest() != pointer["content_sha256"]):
        raise WorkspaceError("Repository checkpoint artifact differs")
    try:
        manifest = json.loads(raw)
        for part in pointer["pointer"].split("/")[1:]:
            manifest = manifest[part.replace("~1", "/").replace("~0", "~")]
        if manifest["tree"] != pointer["tree"]:
            raise ValueError()
    except (ValueError, TypeError, KeyError):
        raise WorkspaceError("Repository checkpoint pointer differs") from None

    def authorize():
        binding = None
        for permission in ("repository.write", "repository.commit"):
            result = client.tool_authorize({"schema_version": "1.0", "attempt": attempt, "tool": permission})
            expected = {**attempt["run"], "runtime_attempt_id": attempt["runtime_attempt_id"]}
            task = result.get("task", {})
            current = task.get("repository_binding", {}).get("binding", {})
            if (result.get("schema_version") != "1.0"
                    or any(result.get("identity", {}).get(key) != value for key, value in expected.items())
                    or permission not in task.get("tool_grants", [])
                    or any(current.get(key) != value for key, value in {
                        "provider": workspace.provider, "repository": workspace.repository,
                        "repository_id": workspace.repository_id,
                    }.items())
                    or current.get("source_revision") not in {None, workspace.source_revision}
                    or binding is not None and current != binding):
                raise WorkspaceError("Repository checkpoint authority differs")
            binding = current
        return binding

    binding = authorize()
    prefixes = binding.get("path_prefixes")
    if prefixes and any(not any(change["path"] == prefix or change["path"].startswith(prefix + "/")
                                for prefix in prefixes) for change in manifest["changes"]):
        raise WorkspaceError("Repository checkpoint changes an unenrolled path")
    result = apply_validation_manifest(workspace, manifest)
    if authorize() != binding:
        raise WorkspaceError("Repository checkpoint authority changed during restoration")
    return result
