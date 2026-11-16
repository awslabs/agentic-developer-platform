"""Read a stopped Task's last committed tree from its native validation artifact."""

import hashlib
import json

from src.agentauth.task_recovery_eligibility import _read
from src.tasks.records import payload_digest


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
    last = mutations[-1]
    if last.get("tool") != "repository.commit" or last.get("operation_status") != "confirmed":
        raise ValueError("Uncommitted retained work needs reconciliation")
    if any(row["completed_at"] > last["claimed_at"] for row in mutations[:-1]):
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
    }
