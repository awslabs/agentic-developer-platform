"""A derived allocation spends only within its real, current parent decision.

Domain tests own atomic sibling reservations and strategy validation. These tests
exercise the shared admission gate, including independent parent revalidation;
they do not substitute an agent decision for a human approval.
"""

from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta

import pytest

from harness_jobs.approval import (
    APPROVAL_PERMISSION,
    NON_PERMISSIVE_RESULTS,
    ApprovalBinding,
    ApprovalRecord,
    ApprovalResult,
    ApproverStatus,
    DerivedApprovalRecord,
    SpendEnvelope,
    evaluate_approval,
)
from harness_jobs.identity import ContractViolation, OperationRequest, ResolvedPrincipal

NOW = datetime(2026, 11, 25, 12, tzinfo=UTC)
REQUESTER = "user:requester"
HUMAN = "user:approver"
ACTOR = ResolvedPrincipal(
    "example-org", "example-workspace", REQUESTER, frozenset({"workspace:provision"})
)
STRATEGY = OperationRequest(
    "provision", "strategy-request", {"capacity_strategy": "four-serving-nodes"}
)
CHILD = OperationRequest(
    "provision", "child-request", {"provider": "aws", "node_count": "1"}
)
SHARE = SpendEnvelope(1, 600, 1_000_000)


def parent(**changes):
    original = ApprovalRecord(
        approval_id="human-strategy-approval",
        binding=ApprovalBinding.for_request(ACTOR, STRATEGY),
        envelope=SpendEnvelope(4, 1800, 8_000_000),
        result=ApprovalResult.ALLOWED_ONCE,
        approvers=frozenset({HUMAN}),
        decided_by=HUMAN,
        decided_at=NOW - timedelta(minutes=1),
        expires_at=NOW + timedelta(minutes=30),
    )
    return replace(original, **changes)


def derived(**changes):
    original = DerivedApprovalRecord(
        approval_id="derived-allocation-1",
        binding=ApprovalBinding.for_request(ACTOR, CHILD),
        envelope=SHARE,
        parent=parent(),
        parent_request=STRATEGY,
        expires_at=NOW + timedelta(minutes=10),
        derived_by="issue-run:original",
    )
    return replace(original, **changes)


def status(subject=HUMAN, **changes):
    return replace(
        ApproverStatus(subject, True, frozenset({APPROVAL_PERMISSION}), False),
        **changes,
    )


def evaluate(record, **changes):
    arguments = {
        "principal": ACTOR,
        "request": CHILD,
        "requested_envelope": SHARE,
        "approver_statuses": {HUMAN: status()},
        "now": NOW,
    }
    arguments.update(changes)
    return evaluate_approval(record, **arguments)


def test_current_parent_permits_exact_child_and_preserves_real_human_provenance():
    record = derived()
    before = parent()
    assert evaluate(record).permitted
    assert record.parent == before
    assert record.parent.decided_by == HUMAN
    assert record.decided_by == "strategy-delegation:" + record.approval_id
    assert record.decided_by not in record.parent.approvers
    assert record.approval_id != record.parent.approval_id
    assert not isinstance(record, ApprovalRecord)
    assert evaluate(record, requested_envelope=SpendEnvelope(1, 300, 1)).permitted


@pytest.mark.parametrize("field", ["approval_id", "parent", "envelope", "derived_by"])
def test_derived_authorization_cannot_be_changed_in_place(field):
    record = derived()
    with pytest.raises(FrozenInstanceError):
        setattr(record, field, None)
    with pytest.raises(FrozenInstanceError):
        record.parent.decided_by = REQUESTER


@pytest.mark.parametrize(
    "result", sorted(NON_PERMISSIVE_RESULTS, key=lambda x: x.value)
)
def test_child_cannot_turn_a_nonpermissive_parent_into_approval(result):
    assert not evaluate(derived(parent=parent(result=result))).permitted


def test_parent_revocation_and_expiry_are_rechecked_after_child_derivation():
    record = derived()
    assert evaluate(record).permitted
    assert not evaluate(replace(record, parent=parent(revoked=True))).permitted
    expired = parent(expires_at=NOW)
    assert not evaluate(replace(record, parent=expired)).permitted


@pytest.mark.parametrize(
    "statuses",
    [
        {},
        {HUMAN: status(revoked=True)},
        {HUMAN: status(is_member=False)},
        {HUMAN: status(permissions=frozenset({"workspace:provision"}))},
    ],
)
def test_derived_grant_requires_current_real_parent_approver_authority(statuses):
    assert not evaluate(derived(), approver_statuses=statuses).permitted


def test_all_policy_selected_parent_approvers_are_rechecked():
    record = derived(parent=parent(approvers=frozenset({HUMAN, "user:second"})))
    assert not evaluate(record).permitted
    assert evaluate(
        record,
        approver_statuses={HUMAN: status(), "user:second": status("user:second")},
    ).permitted


def test_child_does_not_disable_parent_separation_of_duties():
    self_approved = parent(approvers=frozenset({REQUESTER}), decided_by=REQUESTER)
    record = derived(parent=self_approved)
    statuses = {REQUESTER: status(REQUESTER)}
    assert not record.requires_distinct_approver
    assert not evaluate(record, approver_statuses=statuses).permitted
    streamlined = replace(self_approved, requires_distinct_approver=False)
    assert evaluate(
        replace(record, parent=streamlined), approver_statuses=statuses
    ).permitted


@pytest.mark.parametrize(
    "actor",
    [
        replace(ACTOR, org_id="other-org"),
        replace(ACTOR, workspace_id="other-workspace"),
        replace(ACTOR, subject="user:other"),
    ],
)
def test_child_cannot_cross_parent_organization_workspace_or_requester(actor):
    # Even a child binding rewritten to match the caller cannot move its parent.
    record = derived(binding=ApprovalBinding.for_request(actor, CHILD))
    assert not evaluate(record, principal=actor).permitted


def test_exact_child_and_parent_request_digests_are_both_required():
    altered = replace(CHILD, parameters={"provider": "nebius", "node_count": "1"})
    assert not evaluate(derived(), request=altered).permitted
    assert not evaluate(
        derived(parent_request=replace(STRATEGY, idempotency_key="other-strategy"))
    ).permitted


@pytest.mark.parametrize(
    "field", ["max_resource_units", "max_runtime_seconds", "max_cost_micros"]
)
def test_each_child_envelope_dimension_is_bounded_by_parent(field):
    ceiling = getattr(parent().envelope, field)
    record = derived(envelope=replace(SHARE, **{field: ceiling + 1}))
    assert not evaluate(record).permitted


@pytest.mark.parametrize(
    "field", ["max_resource_units", "max_runtime_seconds", "max_cost_micros"]
)
def test_request_cannot_exceed_child_share_even_if_parent_has_headroom(field):
    requested = replace(SHARE, **{field: getattr(SHARE, field) + 1})
    assert parent().envelope.covers(requested)
    assert not evaluate(derived(), requested_envelope=requested).permitted


def test_child_expiry_boundary_and_parent_deadline_are_enforced():
    record = derived()
    assert not evaluate(record, now=record.expires_at).permitted
    assert not evaluate(
        replace(record, expires_at=record.parent.expires_at + timedelta(seconds=1))
    ).permitted
    assert evaluate(replace(record, expires_at=record.parent.expires_at)).permitted


@pytest.mark.parametrize(
    "changes",
    [
        {"parent": None},
        {"parent": {"result": "allowed-once"}},
        {"parent_request": {}},
        {"binding": {}},
        {"envelope": {}},
        {"approval_id": ""},
        {"approval_id": "human-strategy-approval"},
        {"derived_by": ""},
        {"expires_at": NOW.replace(tzinfo=None)},
    ],
)
def test_malformed_or_fabricated_parent_authorization_is_rejected(changes):
    with pytest.raises(ContractViolation):
        derived(**changes)


def test_derived_child_cannot_be_used_as_another_human_parent():
    with pytest.raises(ContractViolation):
        derived(parent=derived())
