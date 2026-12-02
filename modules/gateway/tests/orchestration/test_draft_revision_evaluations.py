"""Machine contracts can be replanned before acceptance without starting work."""

import copy

import pytest

from src.orchestration import draft_revision as revision
from src.orchestration.models import OrchestrationFlow
from src.orchestration.proposal import LoopProposal
from src.orchestration.repository_evaluation_contract import harness_digest
from tests.orchestration import test_draft_revision as draft_tests
from tests.orchestration import test_registration as reg

session = reg.session
registrar = reg.registrar
operator = draft_tests.operator
draft = draft_tests.draft
autonomy_default_unset = reg.autonomy_default_unset
provider_repository_identity = reg.provider_repository_identity


def machine_request(draft):
    request = draft_tests.request_for(draft)
    raw = request.proposal.model_dump(mode="json")
    raw["proposed_execution_policy"] = {
        "org_id": reg.ORG_A,
        "repository_ids": ["aws-e/adp"],
        "allowed_actions": ["develop", "evaluate"],
        "evaluation_acceptance": {reg.address("eval-w1"): "machine"},
        "expires_at": "2999-01-01T00:00:00Z",
        "limits": {"max_wall_clock_seconds": 600, "max_spend_usd": "5", "max_attempts_per_node": 1, "max_concurrent_actions": 1},
    }
    evaluation = next(n for n in raw["nodes"] if n["address"] == reg.address("eval-w1"))
    evaluation["evaluation"] = {
        "schema_version": 1,
        "acceptance_mode": "machine",
        "evidence_schema": "repository-evaluation/v1",
        "runner": {"adapter": "engine-repository-evidence-v1", "repository": "aws-e/adp", "repository_id": 42, "harness_sha256": harness_digest()},
        "predecessors": [
            {"address": reg.address(name), "required_checks": [{"name": "check", "app_id": 15368}]} for name in ("story-a", "story-new")
        ],
    }
    return request.model_copy(update={"proposal": LoopProposal.model_validate(raw)})


@pytest.mark.parametrize("paused", [False, True])
async def test_machine_graph_and_contract_revisions_remain_inert(session, draft, operator, paused):
    from src.orchestration.dispatch_pass import run_dispatch_pass
    from src.orchestration.tick import run_tick

    flow = await session.get(OrchestrationFlow, draft[0].flow_id)
    flow.execution_paused = paused
    gate_id = (await reg.nodes_by_ref(session))["accept"].id
    request = machine_request(draft)
    first, _ = await draft_tests.save(session, draft, operator, request)
    await session.commit()
    # Split another story in an already machine-bearing draft and rebind the
    # evidence predecessors in the same revision, as a real backlog split needs.
    raw = request.proposal.model_dump(mode="json")
    extra = {**raw["nodes"][0], "address": reg.address("story-split"), "issue_ref": "4530"}
    raw["nodes"].insert(0, extra)
    raw["edges"].append({"from_address": extra["address"], "to_address": reg.address("eval-w1")})
    spec = next(n["evaluation"] for n in raw["nodes"] if n["address"] == reg.address("eval-w1"))
    spec["predecessors"].append({"address": extra["address"], "required_checks": [{"name": "check", "app_id": 15368}]})
    request = request.model_copy(
        update={"proposal": LoopProposal.model_validate(raw), "expected_plan_version": 2, "expected_plan_hash": first["plan_hash"]}
    )
    result, write = await draft_tests.save(session, draft, operator, request)
    await session.commit()
    replay = await revision.save_draft_revision(session, flow.id, write, operator)
    assert replay["already_revised"] and result["plan_version"] == 3
    assert result["plan_hash"] != first["plan_hash"]
    assert result["execution_authorized"] is False and result["execution_paused"] is paused
    assert result["proposal"]["execution_policy"] is None
    assert result["proposal"]["proposed_execution_policy"] == first["proposal"]["proposed_execution_policy"]
    stored = next(n for n in result["proposal"]["nodes"] if n["address"] == reg.address("eval-w1"))
    assert stored["evaluation"] == spec
    plans, decisions = await draft_tests.records(session, flow.id)
    assert len(plans) == len(decisions) == 3
    assert all(d.kind == "plan_drafted" for d in decisions)
    for _ in range(2):
        await run_tick(session)
        report = await run_dispatch_pass(session, reg.dispatch_config())
        assert report.dispatched == 0 and report.pending == []
    nodes = await reg.nodes_by_ref(session)
    assert nodes["accept"].id == gate_id and nodes["accept"].state == "awaiting_gate"
    assert all(n.attempts == 0 for n in nodes.values())
    assert flow.execution_paused is paused


@pytest.mark.parametrize(
    "mutation,rule",
    [
        ("predecessor", "evaluation_predecessor_mismatch"),
        ("harness", "evaluation_harness_mismatch"),
        ("repository", "evaluation_repository_not_permitted"),
    ],
)
async def test_machine_revision_still_validates_evidence(session, draft, operator, mutation, rule):
    request = machine_request(draft)
    raw = request.proposal.model_dump(mode="json")
    spec = next(n["evaluation"] for n in raw["nodes"] if n["address"] == reg.address("eval-w1"))
    if mutation == "predecessor":
        spec["predecessors"].pop()
    elif mutation == "harness":
        spec["runner"].update(harness_policy="exact", harness_sha256="0" * 64)
    else:
        spec["runner"]["repository"] = "other/repository"
    request = request.model_copy(update={"proposal": LoopProposal.model_validate(raw)})
    with pytest.raises(revision.ProposalRejectedError) as error:
        await revision.preview_draft_revision(session, draft[0].flow_id, request, operator)
    assert rule in {v.rule for v in error.value.violations}
    assert len((await draft_tests.records(session, draft[0].flow_id))[0]) == 1


async def test_changed_machine_contract_requires_a_new_preview(session, draft, operator):
    request = machine_request(draft)
    preview = await revision.preview_draft_revision(session, draft[0].flow_id, request, operator)
    changed = copy.deepcopy(request)
    spec = next(n.evaluation for n in changed.proposal.nodes if n.evaluation)
    spec["predecessors"][0]["required_checks"][0]["name"] = "different-check"
    with pytest.raises(revision.DraftRevisionConflictError, match="reviewed preview"):
        await revision.save_draft_revision(
            session,
            draft[0].flow_id,
            revision.SaveDraftRevisionRequest(**changed.model_dump(), expected_proposal_hash=preview["proposal_hash"]),
            operator,
        )
    assert len((await draft_tests.records(session, draft[0].flow_id))[0]) == 1
