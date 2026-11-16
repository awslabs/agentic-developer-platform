"""Historical recovery actors may use login subjects or workspace user IDs."""

# ruff: noqa: F811

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import update

from src.orchestration.models import OrchestrationDecision
from src.orchestration.review_cycle import CycleBlockedError
from src.shared.models.base import Base
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import Organization, User
from src.shared.models.vault import UserIdentity
from tests.orchestration.test_completed_replacement_recovery import call, obsolete_handoff, prepare
from tests.orchestration.test_merge_controller import merge  # noqa: F401
from tests.orchestration.test_protected_merge_recovery import legacy_stall
from tests.orchestration.test_review_cycle import ORG, cycle, pg_server, pg_url, state, store, tick  # noqa: F401

pytestmark = [
    pytest.mark.parametrize("cycle", [{"plan_version": 2, "claim_generation": 2}], indirect=True),
    pytest.mark.parametrize("merge", [{"reviewer_owned": True}], indirect=True),
]


async def alias_history(ctx, monkeypatch, *, source_is_login=True):
    req, _ = await prepare(ctx, monkeypatch, stalled=False)
    raw, decision_id, history = await obsolete_handoff(ctx)
    # Existing grant authority is "human". Model both orientations with real
    # identity rows, rather than mocking the principal-equivalence resolver.
    user_id, login = ("workspace-owner", "human") if source_is_login else ("human", "login-owner")
    historical_actor = user_id if source_is_login else login
    async with ctx.factory() as db:
        connection = await db.connection()
        await connection.run_sync(
            lambda conn: Base.metadata.create_all(conn, tables=[m.__table__ for m in (Organization, User, TenantMembership, UserIdentity)])
        )
        db.add(Organization(id=ORG, name=ORG))
        db.add(User(id=user_id, org_id=ORG, cognito_sub=login, team_id="team", email="owner@example.test"))
        await db.flush()
        # Fixture-only injection models immutable historical storage.
        await connection.execute(
            update(OrchestrationDecision.__table__).where(OrchestrationDecision.id == decision_id).values(actor_id=historical_actor)
        )
        await db.commit()
    await legacy_stall(ctx)
    # Identity-boundary tests keep the recovery window stable. A real quarter-
    # hour boundary between preview and accept legitimately changes its hash.
    observed = datetime.now(UTC)

    class RecoveryClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return observed.astimezone(tz) if tz is not None else observed.replace(tzinfo=None)

    monkeypatch.setattr("src.orchestration.released_reviewer_recovery.datetime", RecoveryClock)
    return req, raw, decision_id, history, user_id, historical_actor


@pytest.mark.parametrize("source_is_login", [True, False])
async def test_same_owner_alias_preserves_history_and_dispatches_once(merge, monkeypatch, source_is_login):
    req, raw, decision_id, history, _, actor = await alias_history(merge, monkeypatch, source_is_login=source_is_login)
    before = await state(merge)
    preview = await call(merge, req)
    assert preview["retired_handoff"]["decision_id"] == decision_id
    assert (await state(merge))[0].handoff_receipt_ref == raw
    req.expected_snapshot = preview["snapshot"]
    await call(merge, req, accept=True)
    after = await state(merge)
    assert after[0].handoff_receipt_ref is None
    assert after[0].id == before[0].id and after[0].attempts == before[0].attempts
    assert after[1].generation == before[1].generation + 1
    assert after[2].attempts == before[2].attempts
    merge.identity = replace(merge.identity, claim_generation=after[1].generation)
    count = len(merge.calls)
    await tick(merge)
    await tick(merge)
    assert len(merge.calls) == count + 1
    async with merge.factory() as db:
        row = await db.get(OrchestrationDecision, decision_id)
        assert row.actor_id == actor and row.reason == history


async def revoke_alias(ctx, user_id, change):
    async with ctx.factory() as db:
        user = await db.get(User, user_id)
        if change == "different-human":
            user.cognito_sub = "other-login"
            db.add(User(id="other-human", org_id=ORG, cognito_sub="human", team_id="team", email=user.email))
        elif change == "foreign-tenant":
            user.org_id = "foreign-org"
        elif change == "missing":
            user.cognito_sub = None
        elif change == "revoked":
            db.add(TenantMembership(user_id=user.id, tenant_id=ORG, revoked_at=datetime.now(UTC)))
        elif change == "shadow":
            user.is_shadow = True
        elif change == "bot":
            user.user_kind = "bot"
        await db.commit()


@pytest.mark.parametrize("stage", ["preview", "accept", "publication"])
@pytest.mark.parametrize("change", ["different-human", "foreign-tenant", "missing", "revoked", "shadow", "bot"])
async def test_alias_authority_is_rechecked_at_each_boundary(merge, monkeypatch, stage, change):
    req, raw, _, _, user_id, _ = await alias_history(merge, monkeypatch)
    before = await state(merge)
    count = len(merge.calls)
    if stage != "preview":
        req.expected_snapshot = (await call(merge, req))["snapshot"]
    if stage == "publication":
        await call(merge, req, accept=True)
        after = await state(merge)
        merge.identity = replace(merge.identity, claim_generation=after[1].generation)
    await revoke_alias(merge, user_id, change)
    if stage == "publication":
        await tick(merge)
    else:
        with pytest.raises(CycleBlockedError, match="replacement_historical_handoff_unverified"):
            await call(merge, req, accept=stage == "accept")
        after = await state(merge)
        assert after[0].handoff_receipt_ref == raw
        assert after[1].generation == before[1].generation and after[1].active_run_id is None
        assert after[2].state == "failed"
    assert len(merge.calls) == count
    assert (await state(merge))[2].attempts == before[2].attempts


async def test_recovery_window_change_still_rejects_identity_preview(merge, monkeypatch):
    req, raw, _, _, _, _ = await alias_history(merge, monkeypatch)
    before = await state(merge)
    preview = await call(merge, req)
    req.expected_snapshot = preview["snapshot"]
    expired_at = datetime.fromisoformat(preview["expires_at"])

    class NextWindow(datetime):
        @classmethod
        def now(cls, tz=None):
            return expired_at.astimezone(tz) if tz is not None else expired_at.replace(tzinfo=None)

    monkeypatch.setattr("src.orchestration.released_reviewer_recovery.datetime", NextWindow)
    with pytest.raises(CycleBlockedError, match="recovery_preview_changed"):
        await call(merge, req, accept=True)
    after = await state(merge)
    assert after[0].handoff_receipt_ref == raw
    assert after[1].generation == before[1].generation
    assert after[2].attempts == before[2].attempts
