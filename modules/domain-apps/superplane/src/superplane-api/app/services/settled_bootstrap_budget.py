"""Recognize an unchanged reservation confirmed by an expired, unused review."""

from app.models.operation_reauthorization import OperationReauthorization

CONFIRMATION_REASON = "Fresh settled bootstrap decision "


async def confirmed_by_expired_decision(session, budget, review, now):
    """The caller first verifies current closure and original budget limits.

    A confirmed reservation is not itself renewal authority. Its exact previous
    decision must have expired before this review was created, with the same
    immutable closure, humans, plan, version and runtime terms. Matching the
    closure also prevents a consumed recovery fence from using this path.
    The reservation row remains locked by the caller, so competing decisions
    cannot both replace its confirmation provenance.
    """
    if budget.state != "confirmed" or not (budget.reason or "").startswith(
        CONFIRMATION_REASON
    ):
        return False
    previous_id = budget.reason.removeprefix(CONFIRMATION_REASON)
    if not previous_id or previous_id == review.reauthorization_id:
        return False
    previous = await session.get(
        OperationReauthorization, previous_id, with_for_update=True
    )
    return (
        previous is not None
        and previous.result == "allowed-once"
        and not previous.revoked
        and previous.decided_at is not None
        and previous.created_at <= previous.decided_at < previous.expires_at
        and previous.expires_at <= review.created_at <= now
        and all(
            getattr(previous, field) == getattr(review, field)
            for field in (
                "original_approval_id",
                "operation_id",
                "org_id",
                "workspace_id",
                "requester",
                "approved_by",
                "plan_digest",
                "expected_version",
                "scope",
                "amendment_json",
            )
        )
    )
