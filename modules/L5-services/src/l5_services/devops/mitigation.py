"""Read AWS mitigation proposals as evidence, never as execution authority.

The AWS incident-remediation sample documents three journal encodings: a direct
JSON document, an assistant tool input, and an assistant JSON text block. Keep
their native identities and reject ambiguous plans instead of choosing the first
page or treating prose containing shell commands as trusted instructions.
"""

import json
from datetime import datetime
from hashlib import sha256


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def document(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            return None
    return value if isinstance(value, dict) else None


def proposals(content):
    value = document(content)
    if value is None:
        return []
    candidates = [value]
    if value.get("role") == "assistant":
        items = value.get("content", [])
        if not isinstance(items, list) or len(items) > 100:
            raise ValueError("invalid mitigation content blocks")
        for item in items:
            if not isinstance(item, dict):
                raise ValueError("invalid mitigation content block")
            if item.get("type") == "tool_use":
                candidates.append(document(item.get("input")))
            elif item.get("type") == "text":
                candidates.append(document(item.get("text")))
    found = []
    for candidate in candidates:
        if not candidate or not {"mitigation_summary", "execution_plan"} <= candidate.keys():
            continue
        summary, plan = candidate["mitigation_summary"], candidate["execution_plan"]
        if (not isinstance(summary, dict) or not summary
                or not isinstance(plan, list) or not 1 <= len(plan) <= 100
                or any(not isinstance(step, dict) or not step for step in plan)):
            raise ValueError("invalid native mitigation proposal")
        proposal = {"mitigation_summary": summary, "execution_plan": plan}
        if len(canonical(proposal)) > 262144:
            raise ValueError("native mitigation proposal exceeds bound")
        found.append(proposal)
    return found


def journal_records(collected):
    """Validate native identities without interpreting the provider's prose."""
    task = collected.get("task") or {}
    if collected.get("kind") != "devops_investigation" or task.get("status") != "COMPLETED":
        raise ValueError("completed investigation required")
    space, task_id = task.get("agentSpaceId"), task.get("taskId")
    if not space or not task_id:
        raise ValueError("native mitigation identity missing")
    bundles = collected.get("mitigation_executions", [])
    if not isinstance(bundles, list) or len(bundles) > 10:
        raise ValueError("native mitigation execution bound exceeded")
    executions, records = set(), set()
    for bundle in bundles:
        execution = bundle.get("execution") or {}
        execution_id = execution.get("executionId")
        if (not isinstance(execution_id, str) or not execution_id or execution_id in executions
                or execution.get("agentSpaceId") != space or execution.get("agentSubTask") != "mitigation"):
            raise ValueError("foreign or duplicate mitigation execution")
        executions.add(execution_id)
        journal = bundle.get("journal_records")
        if not isinstance(journal, list) or len(journal) > 1000:
            raise ValueError("invalid mitigation journal")
        for record in journal:
            key = (execution_id, record.get("recordId"))
            if (record.get("agentSpaceId") != space or record.get("executionId") != execution_id
                    or not isinstance(key[1], str) or not key[1] or key in records):
                raise ValueError("foreign or duplicate mitigation journal record")
            records.add(key)
            yield execution_id, key[1], record


def select_mitigation(collected):
    """Select a unique latest proposal from the accepted task's sealed evidence."""
    candidates = []
    for execution_id, record_id, record in journal_records(collected):
        for proposal in proposals(record.get("content")):
            when = record.get("createdAt")
            if isinstance(when, str):
                when = datetime.fromisoformat(when.replace("Z", "+00:00"))
            if not isinstance(when, datetime) or when.tzinfo is None:
                raise ValueError("native mitigation timestamp requires a timezone")
            candidates.append((when, execution_id, record_id, proposal))
    if not candidates:
        return None
    latest = max(item[0] for item in candidates)
    final = [item for item in candidates if item[0] == latest]
    if len({canonical(item[3]) for item in final}) != 1:
        raise ValueError("conflicting native mitigation proposals")
    when, execution_id, record_id, proposal = sorted(final, key=lambda item: (item[1], item[2]))[0]
    return {
        "agent_space_id": collected["task"]["agentSpaceId"], "native_task_id": collected["task"]["taskId"],
        "execution_id": execution_id, "record_id": record_id,
        "observed_at": when.isoformat(), "proposal_sha256": sha256(canonical(proposal)).hexdigest(),
        **proposal,
    }


async def collect_mitigations(client, task, executions, pages):
    selected = [item for item in executions if item.get("agentSubTask") == "mitigation"]
    if len(selected) > 10:
        raise ValueError("native mitigation execution bound exceeded")
    bundles = []
    for execution in selected:
        records = await pages(client.list_journal_records, "records", agentSpaceId=task["agentSpaceId"],
                              executionId=execution["executionId"])
        bundles.append({"execution": execution, "journal_records": records})
    # Malformed or conflicting proposals must stop remediation, not discard a
    # successful investigation. Foreign identities still reject collection.
    list(journal_records({"kind": "devops_investigation", "task": task, "mitigation_executions": bundles}))
    return bundles
