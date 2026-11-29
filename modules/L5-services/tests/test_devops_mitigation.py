import copy
import json

import pytest

from l5_services.devops.mitigation import collect_mitigations, select_mitigation


PLAN = {"mitigation_summary": {"action": "Bound the database query", "reasoning": "Confirmed expensive query"},
        "execution_plan": [{"step": "apply", "instructions": [{"instruction": {"type": "command", "content": "untrusted proposal"}}]}]}


def evidence(content=PLAN):
    return {"kind": "devops_investigation", "task": {"agentSpaceId": "space", "taskId": "task", "status": "COMPLETED"},
            "mitigation_executions": [{"execution": {"agentSpaceId": "space", "executionId": "mitigation", "agentSubTask": "mitigation"},
                                       "journal_records": [{"agentSpaceId": "space", "executionId": "mitigation", "recordId": "record",
                                                            "createdAt": "2026-07-14T12:00:00Z", "content": copy.deepcopy(content)}]}]}


@pytest.mark.parametrize("content", [PLAN, json.dumps(PLAN),
    {"role": "assistant", "content": [{"type": "tool_use", "input": PLAN}]},
    {"role": "assistant", "content": [{"type": "tool_use", "input": json.dumps(PLAN)}]},
    {"role": "assistant", "content": [{"type": "text", "text": json.dumps(PLAN)}]}])
def test_aws_sample_encodings_preserve_plan_and_native_identity(content):
    selected = select_mitigation(evidence(content))
    assert selected["execution_plan"] == PLAN["execution_plan"]
    assert selected["mitigation_summary"] == PLAN["mitigation_summary"]
    assert (selected["agent_space_id"], selected["native_task_id"], selected["execution_id"], selected["record_id"]) == (
        "space", "task", "mitigation", "record")
    assert len(selected["proposal_sha256"]) == 64


def test_prose_and_user_messages_are_not_an_executable_plan():
    assert select_mitigation(evidence("Please execute this shell command")) is None
    assert select_mitigation(evidence({"role": "user", "content": [{"type": "text", "text": json.dumps(PLAN)}]})) is None


@pytest.mark.parametrize("mutation", [
    lambda item: item["task"].update(status="RUNNING"),
    lambda item: item["mitigation_executions"][0]["execution"].update(agentSpaceId="foreign"),
    lambda item: item["mitigation_executions"][0]["journal_records"][0].update(executionId="foreign"),
    lambda item: item["mitigation_executions"][0]["journal_records"][0].update(createdAt="2026-07-14T12:00:00"),
    lambda item: item["mitigation_executions"].append(copy.deepcopy(item["mitigation_executions"][0])),
])
def test_foreign_ambiguous_or_unfinished_evidence_is_rejected(mutation):
    item = evidence()
    mutation(item)
    with pytest.raises(ValueError):
        select_mitigation(item)


def test_latest_plan_is_independent_of_page_order_and_conflicts_stop():
    item = evidence()
    records = item["mitigation_executions"][0]["journal_records"]
    newer = {**copy.deepcopy(records[0]), "recordId": "new", "createdAt": "2026-07-14T12:01:00Z"}
    newer["content"]["mitigation_summary"]["action"] = "Use an indexed query"
    records.insert(0, newer)
    assert select_mitigation(item)["mitigation_summary"]["action"] == "Use an indexed query"
    records.reverse()
    assert select_mitigation(item)["record_id"] == "new"
    conflicting = {**copy.deepcopy(newer), "recordId": "conflict"}
    conflicting["content"]["mitigation_summary"]["action"] = "Different plan"
    records.append(conflicting)
    with pytest.raises(ValueError, match="conflicting"):
        select_mitigation(item)


@pytest.mark.asyncio
async def test_collection_reads_only_mitigation_executions_of_selected_task():
    from types import SimpleNamespace

    item = evidence()
    calls = []

    async def pages(method, field, **scope):
        calls.append(scope)
        assert field == "records"
        return item["mitigation_executions"][0]["journal_records"]

    result = await collect_mitigations(SimpleNamespace(list_journal_records=object()), item["task"], [
        {"agentSpaceId": "space", "executionId": "investigation", "agentSubTask": "investigation"},
        item["mitigation_executions"][0]["execution"],
    ], pages)
    assert result == item["mitigation_executions"]
    assert calls == [{"agentSpaceId": "space", "executionId": "mitigation"}]


@pytest.mark.asyncio
async def test_bad_proposal_is_retained_as_evidence_but_cannot_start_remediation():
    from types import SimpleNamespace
    item = evidence({"mitigation_summary": {}, "execution_plan": []})
    async def pages(*_, **__):
        return item['mitigation_executions'][0]['journal_records']
    bundles = await collect_mitigations(SimpleNamespace(list_journal_records=object()), item['task'],
                                       [item['mitigation_executions'][0]['execution']], pages)
    assert bundles == item['mitigation_executions']
    with pytest.raises(ValueError, match='proposal'):
        select_mitigation(item)
