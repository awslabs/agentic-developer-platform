"""Real assignment/review/claim fences around a substituted native merge effect."""

from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import delete, select

from src.orchestration.merge_evidence import EvidenceUnavailableError, GitHubMergeObserver
from src.orchestration.models import OrchestrationAction, OrchestrationWorkClaim
from src.orchestration.review_cycle import CycleBlockedError
from src.orchestration.reviewer_checks import ReviewMergeRequest, _reviewer_operation
from src.orchestration.run_reports import OrchestrationRunReport, RunReportError
from tests.orchestration.test_merge_controller import prepared_merge
from tests.orchestration.test_shared_cycle import cycle, pg_server, pg_url, shared, store  # noqa: F401


@pytest.mark.parametrize("failure", [None, "claim", "head", "ci", "lost_response", "missing_review", "github", "base"])
async def test_native_delivery_reauthorizes_and_reconciles_without_weakening_assignment(shared, monkeypatch, failure):  # noqa: F811
    async with prepared_merge(shared, monkeypatch) as ctx:
        envelope = ctx.calls[-1]
        async with ctx.factory() as db:
            report = await db.get(OrchestrationRunReport, envelope["message_id"])
            report.terminal_receipt = None
            report.worker_receipt = {"ownership_nonce": "a" * 32}
            if failure == "missing_review":
                await db.execute(delete(OrchestrationAction).where(OrchestrationAction.kind == "review_evidence"))
            await db.commit()

        # Reuse the real claim/policy/review fixture and substitute only the
        # provider adapter; native owner credentials and PUT are tested separately.
        if failure != "github":
            monkeypatch.setattr("src.orchestration.reviewer_checks.artifact_scope", lambda _: ("gitlab", "https://gitlab.test"))

        async def observe(binding, **kwargs):
            result = await GitHubMergeObserver(ctx.merge_services.provider.client, "scoped-test-token", lambda: datetime.now(UTC)).observe(binding)
            return replace(result, checks=tuple(replace(check, source="gitlab_job") for check in result.checks)), None

        monkeypatch.setattr("src.orchestration.gitlab_merge.observe_gitlab", observe)
        mutations = []

        async def perform(binding, state, *, method, reauthorize, client):
            # A separately committed mutation during native I/O must be caught
            # by the callback before any provider write.
            if failure == "claim":
                async with ctx.factory() as db:
                    claim = await db.get(OrchestrationWorkClaim, ctx.identity.claim_id)
                    claim.active_run_id = "superseding-run"
                    await db.commit()
            elif failure == "head":
                ctx.remote["pr"]["head"]["sha"] = "f" * 40
            elif failure == "ci":
                ctx.remote["checks"]["check_runs"][0]["conclusion"] = "failure"
            await reauthorize()
            async with ctx.factory() as db:
                rows = list(await db.scalars(select(OrchestrationAction).where(OrchestrationAction.kind == "reviewer_merge_ci")))
                assert rows and rows[-1].detail["eligible"]  # committed before PUT
            mutations.append((state.head_sha, method))
            ctx.merge_remote()
            if failure == "lost_response":
                raise httpx.ReadTimeout("lost after native merge")

        monkeypatch.setattr("src.orchestration.gitlab_merge.perform_gitlab", perform)
        arguments = dict(
            credential=envelope["run_report"]["credential"],
            head_sha=ctx.head,
            for_merge=True,
            provider=ctx.merge_services.provider,
            storage=ctx.merge_services.storage,
            delivery=ReviewMergeRequest(head_sha=ctx.head, base_sha=("f" if failure == "base" else "b") * 40, method="squash"),
        )
        if failure and failure != "lost_response":
            async with ctx.factory() as db:
                with pytest.raises((RunReportError, CycleBlockedError, EvidenceUnavailableError)):
                    await _reviewer_operation(db, **arguments)
            assert not mutations
            return
        if failure == "lost_response":
            async with ctx.factory() as db:
                with pytest.raises(httpx.ReadTimeout):
                    await _reviewer_operation(db, **arguments)
        else:
            async with ctx.factory() as db:
                result = await _reviewer_operation(db, **arguments)
                assert result["merged"] and result["merge_sha"] == "c" * 40
        async with ctx.factory() as db:
            before = list(await db.scalars(select(OrchestrationAction).where(OrchestrationAction.kind == "reviewer_merge_ci")))
            result = await _reviewer_operation(db, **arguments)
            after = list(await db.scalars(select(OrchestrationAction).where(OrchestrationAction.kind == "reviewer_merge_ci")))
            assert len(after) == len(before)
            assert result["merged"] and result["head_sha"] == ctx.head
        assert mutations == [(ctx.head, "squash")]


async def test_bad_report_credential_cannot_reach_native_provider(shared):  # noqa: F811
    provider = AsyncMock()
    async with shared.factory() as db:
        with pytest.raises(RunReportError):
            await _reviewer_operation(
                db,
                credential="invalid",
                head_sha=shared.head,
                for_merge=True,
                provider=provider,
                delivery=ReviewMergeRequest(head_sha=shared.head, base_sha="b" * 40, method="merge"),
            )
    provider.read.assert_not_called()
