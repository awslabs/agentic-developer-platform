"""Retain a stopped Task's confirmed tree without granting validation approval."""

import base64
import hashlib
import json
import re
from copy import deepcopy
from datetime import datetime

import rfc8785

from src.agentauth.task_recovery_eligibility import _read
from src.tasks.records import payload_digest


def _replay_writes(manifest, tail):
    """Reconstruct only bounded native writes against complete retained bytes."""
    if len(tail) > 8:
        raise ValueError("Uncommitted edit inventory exceeds its bound")
    files = {
        item["path"]: base64.b64decode(item["content_base64"], validate=True)
        for item in manifest["changes"]
        if item.get("deleted") is False and item.get("mode") == "100644"
    }
    edits = []
    for row in tail:
        binding = {key: row[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
        arguments = json.loads(row["arguments_json"])
        if (
            row["tool"] != "repository.write"
            or row.get("operation_status") != "confirmed"
            or row.get("is_error") is not False
            or payload_digest(binding) != row["request_digest"]
            or len(row["arguments_json"].encode()) > 32768
            or not isinstance(arguments, dict)
            or set(arguments) not in ({"path", "content", "expected_sha256"}, {"path", "content", "expected_sha256", "old_text"})
            or rfc8785.dumps(arguments).decode() != row["arguments_json"]
        ):
            raise ValueError("Uncommitted edit is not an exact confirmed native write")
        before = files.get(arguments["path"])
        content = arguments["content"]
        file_bound = 256 * 1024 if arguments.get("old_text") is not None else 32768
        if (
            before is None
            or len(before) > file_bound
            or not isinstance(content, str)
            or len(content.encode()) > 32768
            or hashlib.sha256(before).hexdigest() != arguments["expected_sha256"]
        ):
            raise ValueError("Uncommitted edit has no matching retained source bytes")
        old = arguments.get("old_text")
        if old is not None:
            if not isinstance(old, str) or not old or len(old.encode()) > 8192 or before.decode().count(old) != 1:
                raise ValueError("Uncommitted replacement is ambiguous")
            content = before.decode().replace(old, content, 1)
        after = content.encode()
        result = json.loads(row["content"])["result"]
        if len(after) > file_bound or result != {"status": "completed", "path": arguments["path"], "sha256": hashlib.sha256(after).hexdigest()}:
            raise ValueError("Uncommitted edit result differs from the confirmed bytes")
        files[arguments["path"]] = after
        edits.append({"call_id": row["call_id"], "operation_sha256": payload_digest(row), "arguments": arguments, "result": result})
    evidence = {"schema_version": "1.0", "applied_to_checkpoint": False, "requires_review": True, "edits": edits}
    if len(rfc8785.dumps(evidence)) > 98304:
        raise ValueError("Uncommitted edit evidence exceeds its bound")
    return files, evidence


def uncommitted_work(manifest, tail):
    """Keep later edits as review evidence, without altering the committed tree."""
    return _replay_writes(manifest, tail)[1] if tail else None


def _manifest(manifest, binding):
    """Check the complete host manifest shape before using any ancestor bytes."""
    fields = {"schema_version", "provider", "repository", "repository_id", "source_revision", "local_head", "base_tree", "tree", "changes"}
    if (
        not isinstance(manifest, dict)
        or set(manifest) != fields
        or manifest["schema_version"] != "1.0"
        or len(rfc8785.dumps(manifest)) > 262144
        or any(manifest[key] != binding[key] for key in ("provider", "repository", "repository_id", "source_revision"))
        or any(not isinstance(manifest[key], str) or not re.fullmatch(r"[a-f0-9]{40}", manifest[key]) for key in ("local_head", "base_tree", "tree"))
        or not isinstance(manifest["changes"], list)
        or len(manifest["changes"]) > 100
    ):
        raise ValueError("Retained ancestor manifest differs from its source")
    paths, total = set(), 0
    for item in manifest["changes"]:
        if (
            not isinstance(item, dict)
            or set(item) != {"path", "mode", "deleted", "content_base64"}
            or item["mode"] not in {"100644", "100755"}
            or type(item["deleted"]) is not bool
        ):
            raise ValueError("Retained ancestor change is incomplete")
        path = item["path"]
        if (
            not isinstance(path, str)
            or path in paths
            or len(path) > 4096
            or len(path.split("/")) > 32
            or any(part in {"", ".", ".."} or part.casefold() == ".git" for part in path.split("/"))
            or re.search(r"[\x00-\x1f\x7f\\:]", path)
        ):
            raise ValueError("Retained ancestor path is ambiguous")
        paths.add(path)
        prefixes = binding.get("path_prefixes")
        if prefixes and not any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes):
            raise ValueError("Retained ancestor path is outside its repository binding")
        if item["deleted"]:
            if item["content_base64"] is not None:
                raise ValueError("Retained deleted file contains bytes")
        else:
            total += len(base64.b64decode(item["content_base64"], validate=True))
        if total > 192 * 1024:
            raise ValueError("Retained ancestor bytes exceed their bound")


def _native_result(row):
    binding = {key: row[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
    arguments = json.loads(row["arguments_json"])
    if (
        row.get("operation_status") != "confirmed"
        or row.get("is_error") is not False
        or row.get("request_digest") != payload_digest(binding)
        or rfc8785.dumps(arguments).decode() != row["arguments_json"]
    ):
        raise ValueError("Retained operation lacks its exact confirmed request")
    return arguments, json.loads(row["content"])["result"]


def _times(row):
    values = []
    for key in ("claimed_at", "completed_at"):
        value = row.get(key)
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{6})?Z", value):
            raise ValueError("Retained operation time is invalid")
        values.append(datetime.fromisoformat(value))
    if values[0] >= values[1]:
        raise ValueError("Retained operation order is ambiguous")
    return values


def _repository_result(result, binding):
    if (
        not isinstance(result, dict)
        or set(result) != {"status", "clean", "localHead", "tree", "provider", "repository", "sourceRevision"}
        or result["status"] != "completed"
        or result["clean"] is not True
        or any(
            result[key] != binding[field]
            for key, field in (("provider", "provider"), ("repository", "repository"), ("sourceRevision", "source_revision"))
        )
        or any(not isinstance(result[key], str) or not re.fullmatch(r"[a-f0-9]{40}", result[key]) for key in ("localHead", "tree"))
    ):
        raise ValueError("Retained repository receipt differs from its source")


def _input_ancestor(state, artifacts):
    task, grant = state["task"], state["grant"]
    request, admitted, reference = task.get("input_payload", {}), grant.get("input", {}), task.get("input_reference", {})
    digest = payload_digest(request)
    if (
        any(
            value != digest
            for value in (task.get("request_digest"), grant.get("request_digest"), admitted.get("input_digest"), reference.get("input_digest"))
        )
        or reference.get("record_type") != "TASK"
        or any(
            request.get(key, default) != admitted.get(key, default)
            for key, default in (("inputs", {}), ("instructions", ""), ("acceptance_criteria", []))
        )
        or request.get("inputs", {}).get("repository_binding") != grant["repository_binding"]["alias"]
    ):
        raise ValueError("Retained checkpoint input differs from its protected grant")
    pointer = admitted.get("inputs", {}).get("repository_checkpoint")
    if (
        not isinstance(pointer, dict)
        or set(pointer) != {"schema_version", "artifact_id", "content_sha256", "pointer", "tree"}
        or pointer["schema_version"] != "1.0"
        or not isinstance(pointer["pointer"], str)
        or not pointer["pointer"].startswith("/")
        or len(pointer["pointer"]) > 512
        or re.search(r"~(?![01])", pointer["pointer"])
    ):
        raise ValueError("Retained checkpoint input pointer is invalid")
    refs = admitted.get("artifacts", [])
    identifiers = [ref["artifact_id"] for ref in refs]
    expected_refs = [{key: ref[key] for key in ("artifact_id", "version", "content_sha256")} for ref in refs]
    if (
        len(identifiers) != len(set(identifiers))
        or sorted(identifiers) != sorted(request.get("artifact_ids", []))
        or sorted(identifiers) != sorted(task.get("artifact_ids", []))
        or reference.get("artifact_refs") != expected_refs
    ):
        raise ValueError("Retained checkpoint artifact attachment differs")
    matches = [ref for ref in refs if ref["artifact_id"] == pointer["artifact_id"]]
    if len(matches) != 1 or matches[0].get("content_type") != "application/json" or matches[0]["content_sha256"] != pointer["content_sha256"]:
        raise ValueError("Retained checkpoint artifact is not admitted")
    record = artifacts.load_artifact(artifact_id=pointer["artifact_id"])
    if (
        record is None
        or record.task_id != task["task_id"]
        or record.tenant_id != state["identity"]["tenant"]
        or record.owner_principal_id != state["identity"]["canonical_principal"]
        or record.artifact_id != pointer["artifact_id"]
        or record.version != matches[0]["version"]
        or record.content_type != "application/json"
        or record.content_sha256 != pointer["content_sha256"]
        or not 0 < record.content_length <= 262144
    ):
        raise ValueError("Owned retained input artifact is unavailable")
    raw = artifacts.read_artifact(record=record)
    if len(raw) != record.content_length or hashlib.sha256(raw).hexdigest() != record.content_sha256:
        raise ValueError("Retained input artifact bytes differ")
    ancestor = json.loads(raw)
    parts = pointer["pointer"].split("/")[1:]
    for part in parts[:-1]:
        ancestor = ancestor[part.replace("~1", "/").replace("~0", "~")]
    manifest = ancestor[parts[-1].replace("~1", "/").replace("~0", "~")]
    _manifest(manifest, grant["repository_binding"]["binding"])
    if manifest["tree"] != pointer["tree"]:
        raise ValueError("Retained input tree differs from its admitted pointer")
    return manifest, ancestor.get("validation", []), pointer, record


def _derived_checkpoint(state, artifacts, mutations, position):
    """Continue restored bytes only when every repository effect is accounted for.

    This is a derived manifest, not the ancestor artifact. Its tree is checked
    independently by the host before restoration; historical checks grant no
    approval for this commit or for a successor's new edits.
    """
    binding = state["grant"]["repository_binding"]["binding"]
    safe_tools = {
        "repository.state",
        "repository.read",
        "repository.list",
        "repository.write",
        "repository.commit",
        "task_artifacts.list",
        "task_artifacts.read",
        "task_board.read",
        "task_board.update",
        "validation.run",
    }
    if any(row.get("tool") not in safe_tools for row in state["operations"] if row["arrived_at"].startswith("TOOL#")):
        raise ValueError("Retained checkpoint has an unrecognized repository effect")
    source_binding = {"identity": state["identity"], "repository_binding": state["grant"]["repository_binding"]}
    sources = [row for row in state["operations"] if row["arrived_at"].startswith("SOURCE#")]
    if (
        len(sources) != 1
        or sources[0].get("record_type") != "TASK_SOURCE"
        or sources[0].get("schema_version") != "1.0"
        or sources[0].get("binding") != source_binding
        or sources[0]["arrived_at"] != "SOURCE#" + payload_digest(source_binding)
        or sources[0].get("commit") != binding["source_revision"]
    ):
        raise ValueError("Retained checkpoint lacks its bound native source receipt")
    writes = [row for row in mutations[:position] if row["tool"] == "repository.write"]
    source_inventory = None
    inputs = state["grant"].get("input", {}).get("inputs", {})
    if "repository_checkpoint" in inputs:
        manifest, history, pointer, record = _input_ancestor(state, artifacts)
        ancestor = pointer | {"byte_length": record.content_length, "manifest_sha256": payload_digest(manifest)}
    else:
        from src.agentauth.task_retained_source import source_manifest

        if "repository_checkpoint" in state["task"].get("input_payload", {}).get("inputs", {}):
            raise ValueError("Retained checkpoint input differs from protected grant")
        manifest, source_inventory = source_manifest(state, artifacts, sources[0], writes)
        _manifest(manifest, binding)
        history = []
        ancestor = {
            "kind": "retained_source_archive",
            "source_sha256": payload_digest(sources[0]),
            "archive_sha256": sources[0]["archive_sha256"],
            "base_tree": manifest["base_tree"],
        }
    ordered = sorted(mutations, key=lambda row: _times(row)[0])
    if ordered != mutations or any(_times(previous)[1] > _times(current)[0] for previous, current in zip(ordered, ordered[1:])):
        raise ValueError("Retained write and commit ordering is ambiguous")
    witnesses = []
    for row in state["operations"]:
        if row.get("tool") == "repository.state" and _times(row)[1] <= _times(ordered[0])[0]:
            arguments, result = _native_result(row)
            _repository_result(result, binding)
            if arguments != {} or result["tree"] != manifest["tree"]:
                raise ValueError("Retained restored-tree witness differs")
            witnesses.append(row)
    if not witnesses:
        raise ValueError("Retained input has no confirmed restored-tree witness")
    commits = []
    for row in mutations[: position + 1]:
        if row["tool"] != "repository.commit":
            continue
        arguments, result = _native_result(row)
        _repository_result(result, binding)
        if (
            not isinstance(arguments, dict)
            or set(arguments) != {"message"}
            or not isinstance(arguments["message"], str)
            or not arguments["message"].strip()
            or len(arguments["message"]) > 2000
            or "\x00" in arguments["message"]
        ):
            raise ValueError("Retained commit request is invalid")
        commits.append({"call_id": row["call_id"], "operation_sha256": payload_digest(row), "result": result})
    writes = [row for row in mutations[:position] if row["tool"] == "repository.write"]
    if not writes or len(commits) > 8:
        raise ValueError("Retained committed writes exceed their bound or are absent")
    files, evidence = _replay_writes(manifest, writes)
    derived = deepcopy(manifest)
    derived.update(local_head=commits[-1]["result"]["localHead"], tree=commits[-1]["result"]["tree"])
    touched = {edit["arguments"]["path"] for edit in evidence["edits"]}
    for item in derived["changes"]:
        if item["path"] in touched:
            item["content_base64"] = base64.b64encode(files[item["path"]]).decode()
    _manifest(derived, binding)
    if source_inventory is not None:
        from src.agentauth.task_retained_source import tree

        for path in touched:
            source_inventory[path] = (source_inventory[path][0], files[path])
        if tree(source_inventory) != derived["tree"]:
            raise ValueError("Reconstructed source and confirmed writes differ from committed tree")
    if not isinstance(history, list) or len(history) > 128 or any(not isinstance(row, dict) for row in history):
        raise ValueError("Retained validation history is invalid")
    witness = max(witnesses, key=lambda row: _times(row)[1])
    return {
        "manifest": derived,
        "requires_fresh_validation": True,
        "validation": [row | {"historical": True} for row in history],
        "provenance": {
            "kind": "confirmed_native_writes",
            "ancestor": ancestor,
            "restored_state": {
                "call_id": witness["call_id"],
                "operation_sha256": payload_digest(witness),
                "result": json.loads(witness["content"])["result"],
            },
            "commits": commits,
            "edits": evidence["edits"],
            "manifest_sha256": payload_digest(derived),
        },
    }


def _confirmed_write_refusal(row):
    """Recognize host refusals raised before an existing file is truncated.

    A rejected result alone is insufficient: output serialization can fail after
    a write. Keep unknown outcomes and all commits in the mutation inventory.
    These exact reasons correspond to the pre-write guards in CodexWorkspace.
    """
    if row.get("tool") != "repository.write":
        return False
    try:
        result = json.loads(row["content"])["result"]
    except (ValueError, KeyError, TypeError):
        return False
    if not isinstance(result, dict) or result.get("status") != "rejected":
        return False
    arguments, result = _native_result(row)
    return (
        set(arguments) in ({"path", "content", "expected_sha256"}, {"path", "content", "expected_sha256", "old_text"})
        and len(row["arguments_json"].encode()) <= 32768
        and isinstance(arguments["path"], str)
        and isinstance(arguments["content"], str)
        and len(arguments["content"].encode()) <= 32768
        and isinstance(arguments["expected_sha256"], str)
        and re.fullmatch(r"[a-f0-9]{64}", arguments["expected_sha256"]) is not None
        and ("old_text" not in arguments or isinstance(arguments["old_text"], str) and 0 < len(arguments["old_text"].encode()) <= 8192)
        and isinstance(result, dict)
        and set(result) == {"status", "reason"}
        and result["status"] == "rejected"
        and result["reason"]
        in {
            "Workspace edit requires a regular file with one link",
            "Workspace file exceeds edit bound",
            "Workspace edit is stale",
            "Workspace replacement must match exactly once",
            "Workspace replacement result exceeds bound",
        }
    )


def retained_checkpoint(repository, artifacts, *, task_id, tenant, principal, validation_table, proof):
    state = _read(repository, task_id, tenant, principal, validation_table)
    if "allowed" in state:
        raise ValueError("Stopped checkpoint eligibility changed")
    if (
        proof["identity"] != state["identity"]
        or proof["task_version"] != state["task"]["version"]
        or proof["operation_inventory_sha256"] != payload_digest(state["operations"])
        or proof["validation_inventory_sha256"] != payload_digest({"meta": state["validation"], "jobs": state["jobs"]})
    ):
        raise ValueError("Stopped checkpoint inventory changed")
    mutations = [
        row for row in state["operations"] if row.get("tool") in {"repository.write", "repository.commit"} and not _confirmed_write_refusal(row)
    ]
    if not mutations:
        return None
    mutations.sort(key=lambda row: (row["completed_at"], row["arrived_at"]))
    commits = [row for row in mutations if row.get("tool") == "repository.commit"]
    if not commits:
        raise ValueError("Retained work has no committed checkpoint")
    last = commits[-1]
    position = mutations.index(last)
    if last.get("operation_status") != "confirmed":
        raise ValueError("Retained commit is not confirmed")
    if any(row["completed_at"] > last["claimed_at"] for row in mutations[:position]) or any(
        previous["completed_at"] > current["claimed_at"] for previous, current in zip(mutations[position:], mutations[position + 1 :])
    ):
        raise ValueError("Retained mutation ordering is ambiguous")
    committed = json.loads(last["content"])["result"]
    if committed.get("status") != "completed" or committed.get("clean") is not True:
        raise ValueError("Last commit is not confirmed clean")
    jobs = [
        row
        for row in state["jobs"]
        if row.get("phase") == "completed"
        and row.get("result", {}).get("commit") == committed["localHead"]
        and row.get("result", {}).get("tree") == committed["tree"]
    ]
    references = {payload_digest(row["request"] | {"check": None}) for row in jobs}
    if not jobs:
        checkpoint = _derived_checkpoint(state, artifacts, mutations, position)
    else:
        if len(references) != 1:
            raise ValueError("Retained committed tree has no singular validation manifest")
        request = jobs[0]["request"]
        record = artifacts.load_artifact(artifact_id=request["artifact_id"])
        if (
            record is None
            or record.task_id != task_id
            or record.tenant_id != tenant
            or record.owner_principal_id != principal
            or record.content_type != "application/json"
            or record.content_sha256 != request["content_sha256"]
            or record.content_length != request["byte_length"]
            or not 0 < record.content_length <= 262144
        ):
            raise ValueError("Owned retained checkpoint artifact is unavailable")
        raw = artifacts.read_artifact(record=record)
        if len(raw) != record.content_length or hashlib.sha256(raw).hexdigest() != record.content_sha256:
            raise ValueError("Retained checkpoint bytes differ")
        manifest = json.loads(raw)
        binding = state["grant"]["repository_binding"]["binding"]
        if (
            manifest.get("local_head") != committed["localHead"]
            or manifest.get("tree") != committed["tree"]
            or any(manifest.get(key) != binding[key] for key in ("provider", "repository", "repository_id", "source_revision"))
        ):
            raise ValueError("Retained checkpoint repository differs")
        checkpoint = {
            "artifact_id": record.artifact_id,
            "content_sha256": record.content_sha256,
            "manifest": manifest,
            "validation": [{"check": row["request"]["check"], "result": row["result"]} for row in jobs],
        }
    tail = uncommitted_work(checkpoint["manifest"], mutations[position + 1 :])
    # Re-read after object access. This is evidence; new admission still checks
    # current owner, source, tool, budget and execution policy independently.
    final = _read(repository, task_id, tenant, principal, validation_table)
    if payload_digest(final) != payload_digest(state):
        raise ValueError("Retained checkpoint changed during read")
    return {
        "schema_version": "1.0",
        "predecessor_task_id": task_id,
        "recovery_proof_sha256": payload_digest(proof),
        "board": state["task"].get("task_board"),
        **checkpoint,
        **({"uncommitted_work": tail} if tail is not None else {}),
    }
