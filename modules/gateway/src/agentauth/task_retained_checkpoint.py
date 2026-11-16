"""Read a stopped Task's last committed tree from its native validation artifact."""

import base64
import hashlib
import json

import rfc8785

from src.agentauth.task_recovery_eligibility import _read
from src.tasks.records import payload_digest


def uncommitted_work(manifest, tail):
    """Retain confirmed edits as review evidence; never alter the committed tree.

    Only files whose complete prior bytes are in the owned validation manifest
    can be reconciled here. Unknown effects, missing source, stale hashes and
    ambiguous replacements still require separate recovery.
    """
    if not tail:
        return None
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
        if (
            before is None
            or len(before) > 32768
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
        if len(after) > 32768 or result != {"status": "completed", "path": arguments["path"], "sha256": hashlib.sha256(after).hexdigest()}:
            raise ValueError("Uncommitted edit result differs from the confirmed bytes")
        files[arguments["path"]] = after
        edits.append({"call_id": row["call_id"], "operation_sha256": payload_digest(row), "arguments": arguments, "result": result})
    evidence = {"schema_version": "1.0", "applied_to_checkpoint": False, "requires_review": True, "edits": edits}
    if len(rfc8785.dumps(evidence)) > 98304:
        raise ValueError("Uncommitted edit evidence exceeds its bound")
    return evidence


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
    mutations = [row for row in state["operations"] if row.get("tool") in {"repository.write", "repository.commit"}]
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
    if not jobs or len(references) != 1:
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
    tail = uncommitted_work(manifest, mutations[position + 1 :])
    # Re-read after object access. This is evidence; new admission still checks
    # current owner, source, tool, budget and execution policy independently.
    final = _read(repository, task_id, tenant, principal, validation_table)
    if payload_digest(final) != payload_digest(state):
        raise ValueError("Retained checkpoint changed during read")
    return {
        "schema_version": "1.0",
        "predecessor_task_id": task_id,
        "recovery_proof_sha256": payload_digest(proof),
        "artifact_id": record.artifact_id,
        "content_sha256": record.content_sha256,
        "manifest": manifest,
        "board": state["task"].get("task_board"),
        "validation": [{"check": row["request"]["check"], "result": row["result"]} for row in jobs],
        **({"uncommitted_work": tail} if tail is not None else {}),
    }
