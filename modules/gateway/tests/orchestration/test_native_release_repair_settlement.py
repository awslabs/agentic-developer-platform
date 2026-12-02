"""A later repair must not change the identity of an already dispatched effect."""

# ruff: noqa: F811
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from src.orchestration import operations_cancelled_release as recovery
from src.orchestration import operations_shared_release as releases
from src.orchestration.models import OrchestrationAction
from tests.orchestration.test_operations_cancelled_release import (  # noqa: F401
    DEFINITION,
    SOURCE,
    cancelled,
    engine,
    recover,
    reporting,
    session,
    session_factory,
    work,
)


@pytest.mark.parametrize("repair", ["later_merge", "later_publication", "earlier_merge", "wrong_source", "wrong_policy"])
async def test_settlement_checks_pins_when_effect_was_reserved(session, cancelled, monkeypatch, repair):
    fixture = cancelled
    contract = fixture.work.contract
    contract.node.operational_release_binding.maintenance_adoption_id = None
    contract.node.required_inputs[0].source = "deployment_workflow:tools-platform-deploy.yml"
    original = {"default_branch": "main", "source_revision": SOURCE, "definition_revision": DEFINITION}
    before = repair == "earlier_merge"
    if before:
        original["source_revision"] = "9" * 40
        fixture.action.detail = {**fixture.action.detail, "definition_revision": SOURCE}
    expected = dict(original)
    merge = SOURCE if before else "f" * 40
    if repair == "wrong_source":
        fixture.action.detail = {**fixture.action.detail, "source_revision": "8" * 40}
    merged = repair != "later_publication"
    recorded = fixture.action.created_at + timedelta(seconds=-1 if before or repair == "wrong_policy" else 1)
    session.add(
        OrchestrationAction(
            org_id=fixture.work.node.org_id,
            execution_id=fixture.execution.id,
            kind="operations_repair_merge" if merged else "operations_repair_pr",
            status="succeeded",
            attempt=1,
            operation_key="operations-repair:77:" + "e" * 40,
            receipt_ref="github/aws-e/adp/pull/77",
            created_at=recorded,
            detail={
                "pull_number": 77,
                "head": "e" * 40,
                "merge_sha": merge,
                "repository": "aws-e/adp",
                "default_branch": "main",
                "policy_hash": "0" * 64 if repair == "wrong_policy" else fixture.work.policy.policy_hash,
                "workflows": ["tools-platform-deploy.yml"],
                "repair_paths": sorted(fixture.work.policy.repair_paths),
                "before_source_revision": original["source_revision"],
                "before_definition_revision": original["definition_revision"],
                "claim_generation": fixture.execution.claim_generation,
                "run_id": fixture.report.run_id,
            },
        )
    )
    monkeypatch.setattr(releases, "recorded_operations_release", AsyncMock(return_value=original))
    monkeypatch.setattr("src.orchestration.operations_release_resolution.operational_execution_pins", AsyncMock(return_value=original))
    monkeypatch.setattr(recovery, "accepted_release_pins", releases.accepted_release_pins)
    monkeypatch.setattr("src.orchestration.recovery_control.automatic_recovery_enabled", AsyncMock(return_value=False))
    await session.flush()

    current = await releases.accepted_release_pins(
        session, node=fixture.work.node, execution=fixture.execution, contract=contract, report=fixture.report
    )
    assert current == (
        None if repair in {"later_publication", "wrong_policy"} else {**expected, "source_revision": merge, "definition_revision": merge}
    )
    result = await recover(session, fixture)
    if repair in {"wrong_source", "wrong_policy"}:
        assert result == "native_cancel_recovery_scope_changed"
        assert fixture.action.status == "prepared" and fixture.lease.state == "held"
        fixture.guard.verify_terminal_run.assert_not_awaited()
    else:
        assert result == "automatic_recovery_disabled"
        assert fixture.action.status == "failed" and fixture.lease.state == "free"
        assert fixture.action.detail["cancellation_recovery"]["runtime_acceptance"] is False
        assert fixture.action.detail["source_revision"] == SOURCE
        assert fixture.guard.verify_terminal_run.await_args.args[1]["source_revision"] == SOURCE
    assert fixture.work.node.state == "failed" and fixture.work.node.attempts == 1
    assert fixture.claim.state == "released" and fixture.execution.status == "concluded"
