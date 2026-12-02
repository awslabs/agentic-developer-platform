"""Whether the owner's Crew home is actually being backed up, in the words of their own box.

A Crew box captures its home every 15 minutes and once more before every stop, and the capture
fails OPEN by design (modules/user-services/dev-box/controller/checkpoint.py): a refused capture
never blocks a stop. The refusal used to be recorded only as a ``dev_box_events`` row the owner
cannot read, so when the owner's home crossed the archive size bound on 2026-11-06 every capture
was refused for five days, 33 stops in a row, and nobody was told. They found out by accident.

This summary is attached to every ``GET /cloud-desktops`` Crew box and answers three questions
from data the gateway already holds:

* when the home was last captured and verified (``crew_checkpoints``, the record the gateway wrote
  itself when it verified the upload — never the host's claim);
* what the most recent pre-stop capture did, and the refusal the host named when it failed
  (``dev_box_events.event_type`` + ``detail``);
* whether backups are silently stale: the periodic timer's refusals never reach the gateway at all,
  so a running box whose newest verified capture is older than ``STALE_AFTER`` is called out even
  when no stop has been attempted.

Advisory only. Nothing here blocks a stop, a start or a replace.
"""

import os
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from src.shared.models.crew_checkpoint import CrewCheckpoint
from src.shared.models.dev_box import DevBoxEvent

EVENT_PREFIX = "pre_stop_checkpoint_"
#: The timer captures every 15 minutes; four missed windows on a running box is a real failure, not a hiccup.
STALE_AFTER = timedelta(hours=1)
STATES = ("disabled", "healthy", "failing", "stale", "never", "unknown")


def _aware(value):
    return None if value is None else (value if value.tzinfo else value.replace(tzinfo=UTC))


async def checkpoint_health(db, box, *, now=None) -> dict | None:
    """The owner-visible backup health of one Crew box; ``None`` for a profile that has no Crew home."""
    if box.profile != "crew":
        return None
    now = now or datetime.now(UTC)
    verified = await db.scalar(
        select(CrewCheckpoint)
        .where(
            CrewCheckpoint.tenant_id == box.org_id,
            CrewCheckpoint.user_id == box.user_id,
            # A host capture of this owner's Crew home; a pod capture must not stand in for it.
            CrewCheckpoint.target_kind == "ec2-instance",
            CrewCheckpoint.status == "verified",
        )
        .order_by(CrewCheckpoint.sequence.desc())
        .limit(1)
    )
    events = list(
        (
            await db.scalars(
                select(DevBoxEvent)
                .where(
                    DevBoxEvent.box_id == box.id,
                    DevBoxEvent.user_id == box.user_id,
                    DevBoxEvent.org_id == box.org_id,
                    DevBoxEvent.deployment_id == box.deployment_id,
                    DevBoxEvent.event_type.startswith(EVENT_PREFIX),
                )
                .order_by(DevBoxEvent.created_at.desc(), DevBoxEvent.id.desc())
                .limit(50)
            )
        ).all()
    )
    outcomes = [event.event_type[len(EVENT_PREFIX) :] for event in events]
    consecutive_failures = 0
    for outcome in outcomes:
        if outcome != "failed":
            break
        consecutive_failures += 1
    captured_at = _aware(verified.captured_at) if verified is not None else None
    verified_at = _aware(verified.verified_at) if verified is not None else None
    last_attempt = events[0] if events else None
    stale = captured_at is None or now - captured_at > STALE_AFTER
    # Preserve all historical evidence below; the current capability is not a failed capture.
    if os.environ.get("ADP_CREW_CHECKPOINTS_ENABLED") != "true":
        state = "disabled"
    elif consecutive_failures:
        state = "failing"
    elif captured_at is None:
        state = "never" if box.observed_state == "running" else "unknown"
    elif stale and box.observed_state == "running":
        state = "stale"
    else:
        state = "healthy"
    return {
        "state": state,
        "last_verified_at": captured_at.isoformat() if captured_at is not None else None,
        "verified_at": verified_at.isoformat() if verified_at is not None else None,
        "archive_size": verified.archive_size if verified is not None else None,
        "last_attempt_at": _aware(last_attempt.created_at).isoformat() if last_attempt is not None else None,
        "last_attempt_outcome": outcomes[0] if outcomes else None,
        "consecutive_failures": consecutive_failures,
        # The host's own refusal class and message, as the controller recorded it; older rows have none.
        "refusal_reason": last_attempt.detail if consecutive_failures and last_attempt is not None else None,
    }
