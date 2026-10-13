"""Original bootstrap retry preserves paid history and requires its own proof."""

import json

import pytest

from harness_jobs.execution import CallOutcome, OperationExecutor
from harness_jobs.execution_rpc import ExecutionGrant, ExecutionRPCServer
from harness_jobs.identity import OperationRefused
from harness_jobs.leases import acquire
from harness_jobs.schema import downgrade

from .conftest import cancellation_principal, requires_postgres
from .test_provider_retry_postgres import recover, source

pytestmark = requires_postgres


async def boundary(operation, lease, call):
    owner = {
        **{
            k: operation[k]
            for k in ("operation_id", "org_id", "workspace_id", "plan_digest")
        },
        "record_id": "protected-bootstrap-source",
        "evidence_kind": "bootstrap-journal-barrier-v1",
        "source_fence": call["fence_token"],
        "source_key": call["idempotency_key"],
        "source_image": "qualified-original-image",
        "source_hashes": {"runtime": "qualified"},
    }
    return {
        "evidence_kind": "bootstrap-journal-barrier-v1",
        "original_authority_expired": True,
        "issued_sessions_expired": True,
        "bootstrap_mutations_started": False,
        "owner_evidence_id": owner["record_id"],
        "owner_evidence": owner,
        "source_artifact_id": call["target"],
        "source_artifact_sha256": "b" * 64,
    }


async def test_bootstrap_retry_uses_new_call_with_original_admission_and_counts(pool):
    record, original, step = await source(pool, bootstrap=True)
    async with pool.acquire() as c:
        paid = dict(await c.fetchrow("SELECT * FROM harness_approval_consumption"))
        receipt = await recover(
            c, record, recovery_scope="unstarted-bootstrap", prove_not_started=boundary
        )
        assert (
            await recover(
                c,
                record,
                recovery_scope="unstarted-bootstrap",
                prove_not_started=boundary,
            )
            == receipt
        )
        lease = await acquire(
            c, operation_id=record.operation_id, holder="next", attempt_id="next"
        )
        assert lease.attempts == original.attempts + 1
        assert lease.max_attempts == original.max_attempts
        assert (
            dict(await c.fetchrow("SELECT * FROM harness_approval_consumption")) == paid
        )
        with pytest.raises(Exception, match="cannot discard bootstrap"):
            async with c.transaction():
                await downgrade(c, target=15)
    calls = []

    async def provider(call):
        calls.append(call)
        return CallOutcome.SUCCEEDED, "fixture bootstrap completed", "fixture-result"

    executor = OperationExecutor(lease, connect=pool.acquire, provider_call=provider)
    rpc = ExecutionRPCServer(
        connect=pool.acquire, provider_call=provider, authenticate=lambda _: None
    )
    await rpc.execute_step(
        ExecutionGrant(cancellation_principal("next"), lease), executor, step.step_id
    )
    assert [c.idempotency_key for c in calls] == [receipt["replacement_key"]]
    async with pool.acquire() as c:
        assert await c.fetchval("SELECT state FROM harness_operations") == "succeeded"
        history = await c.fetch(
            "SELECT * FROM harness_provider_call_intent ORDER BY fence_token"
        )
        assert len(history) == 2 and history[0]["fence_token"] == original.fence_token
        assert history[0]["attempt_id"] == original.attempt_id
        assert history[0]["stage"] == "reconciled"
        assert json.loads(receipt["proof"])["bootstrap_mutations_started"] is False


@pytest.mark.parametrize(
    "fault",
    [
        "phase",
        "started",
        "sessions",
        "foreign",
        "artifact",
        "extension",
        "missing-owner",
    ],
)
async def test_bootstrap_retry_refuses_unproven_or_foreign_boundary_without_mutation(
    pool, fault
):
    record, _, _ = await source(pool, bootstrap=fault != "phase")

    async def prove(*args):
        proof = await boundary(*args)
        if fault == "started":
            proof["bootstrap_mutations_started"] = True
        elif fault == "sessions":
            proof["issued_sessions_expired"] = False
        elif fault == "foreign":
            proof["owner_evidence"]["operation_id"] = "another-operation"
        elif fault == "artifact":
            proof["source_artifact_id"] = "c" * 64
        elif fault == "extension":
            proof["attempt_extension"] = {"additional_attempts": 1}
        elif fault == "missing-owner":
            del proof["owner_evidence"]
        return proof

    async with pool.acquire() as c:
        before = dict(await c.fetchrow("SELECT * FROM harness_operation_leases"))
        with pytest.raises(OperationRefused):
            await recover(
                c, record, recovery_scope="unstarted-bootstrap", prove_not_started=prove
            )
        assert (
            dict(await c.fetchrow("SELECT * FROM harness_operation_leases")) == before
        )
        assert await c.fetchval("SELECT count(*) FROM harness_provider_retries") == 0
        assert (
            await c.fetchval("SELECT stage FROM harness_provider_call_intent")
            == "intended"
        )


async def test_schema_15_upgrade_preserves_original_admission(pool):
    from harness_jobs.schema import apply, current_version

    record, _, _ = await source(pool, bootstrap=True)
    async with pool.acquire() as connection:
        before = dict(
            await connection.fetchrow("SELECT * FROM harness_approval_consumption")
        )
        async with connection.transaction():
            assert await downgrade(connection, target=15) == 15
        assert await current_version(connection) == 15
        assert await apply(connection) == 16
        assert (
            dict(
                await connection.fetchrow("SELECT * FROM harness_approval_consumption")
            )
            == before
        )
        receipt = await recover(
            connection,
            record,
            recovery_scope="unstarted-bootstrap",
            prove_not_started=boundary,
        )
        assert receipt["recovery_scope"] == "unstarted-bootstrap"


@pytest.mark.parametrize(
    "fault", [None, "reused-proof", "changed-artifact", "ceiling", "started"]
)
async def test_later_bootstrap_failure_requires_fresh_proof_and_retains_chain(
    pool, fault
):
    from harness_jobs.provider_retry import effective_step_key
    from harness_jobs.store import _record

    record, original, step = await source(pool, bootstrap=True)
    async with pool.acquire() as c:
        admission = dict(await c.fetchrow("SELECT * FROM harness_approval_consumption"))
        first = await recover(
            c, record, recovery_scope="unstarted-bootstrap", prove_not_started=boundary
        )
        lease = await acquire(
            c, operation_id=record.operation_id, holder="retry", attempt_id="retry"
        )
        current = _record(await c.fetchrow("SELECT * FROM harness_operations"))
    await OperationExecutor(lease, connect=pool.acquire).record_intent(
        idempotency_key=first["replacement_key"],
        provider=step.provider,
        operation_kind=step.operation_kind,
        target=step.target,
    )

    async def new_boundary(*args):
        proof = await boundary(*args)
        if fault != "reused-proof":
            proof["owner_evidence_id"] = proof["owner_evidence"]["record_id"] = (
                "new-protected-proof"
            )
        if fault == "changed-artifact":
            proof["source_artifact_sha256"] = "c" * 64
        if fault == "started":
            proof["bootstrap_mutations_started"] = True
        return proof

    async with pool.acquire() as c:
        await c.execute(
            "UPDATE harness_operation_leases SET "
            "expires_at=now()-interval '1 second',"
            "runtime_deadline=now()-interval '1 second'"
        )
        if fault == "ceiling":
            await c.execute("UPDATE harness_operation_leases SET attempts=max_attempts")
        before = dict(await c.fetchrow("SELECT * FROM harness_operation_leases"))
        args = dict(
            reauthorization_id="another-human-decision",
            recovery_scope="unstarted-bootstrap",
            prove_not_started=new_boundary,
        )
        if fault:
            with pytest.raises(OperationRefused):
                await recover(c, current, **args)
            assert (
                dict(await c.fetchrow("SELECT * FROM harness_operation_leases"))
                == before
            )
            assert (
                await c.fetchval("SELECT count(*) FROM harness_provider_retries") == 1
            )
            assert (
                await c.fetchval(
                    "SELECT stage FROM harness_provider_call_intent "
                    "WHERE idempotency_key=$1",
                    first["replacement_key"],
                )
                == "intended"
            )
        else:
            second = await recover(c, current, **args)
            assert second["original_key"] == first["replacement_key"]
            assert (
                dict(
                    await c.fetchrow(
                        "SELECT * FROM harness_provider_retries WHERE source_fence=$1",
                        original.fence_token,
                    )
                )
                == first
            )
            assert (
                await effective_step_key(c, current, step) == second["replacement_key"]
            )
            assert (
                await c.fetchval(
                    "SELECT count(*) FROM harness_provider_call_intent "
                    "WHERE stage='reconciled'"
                )
                == 2
            )
            third = await acquire(
                c, operation_id=record.operation_id, holder="third", attempt_id="third"
            )
            assert third.attempts == original.attempts + 2
            assert third.max_attempts == original.max_attempts
        assert (
            dict(await c.fetchrow("SELECT * FROM harness_approval_consumption"))
            == admission
        )


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "not-revoked",
        "created",
        "not-attempted",
        "owner",
        "event",
        "absence",
        "hash",
    ],
)
async def test_denied_first_grant_boundary_keeps_attempt_and_admission_history(
    pool, fault
):
    record, original, _ = await source(pool, bootstrap=True)

    async def prove(*args):
        proof = await boundary(*args)
        owner = proof["owner_evidence"]
        denial = {
            **{k: owner[k] for k in ("operation_id", "org_id", "workspace_id")},
            **{
                k: "d" * 64
                for k in (
                    "generation",
                    "claim",
                    "plan_sha256",
                    "cloudtrail_sha256",
                    "inventory_sha256",
                )
            },
            "event_ids": ["aws-denial"],
            "denied_request_verified": True,
            "absence_verified": True,
        }
        owner.update(
            evidence_kind="bootstrap-denied-first-grant-v1", denied_grant=dict(denial)
        )
        proof.update(
            evidence_kind=owner["evidence_kind"],
            bootstrap_mutations_started=True,
            bootstrap_grants_created=False,
            bootstrap_journal_revoked=True,
            denied_grant=denial,
        )
        if fault == "not-revoked":
            proof["bootstrap_journal_revoked"] = False
        elif fault == "created":
            proof["bootstrap_grants_created"] = True
        elif fault == "not-attempted":
            proof["bootstrap_mutations_started"] = False
        elif fault == "owner":
            owner["denied_grant"]["generation"] = "e" * 64
        elif fault == "event":
            denial["event_ids"] = []
            owner["denied_grant"]["event_ids"] = []
        elif fault == "absence":
            denial["absence_verified"] = owner["denied_grant"]["absence_verified"] = (
                False
            )
        elif fault == "hash":
            denial["plan_sha256"] = owner["denied_grant"]["plan_sha256"] = "bad"
        return proof

    async with pool.acquire() as c:
        before = dict(await c.fetchrow("SELECT * FROM harness_approval_consumption"))
        if fault:
            with pytest.raises(OperationRefused):
                await recover(
                    c,
                    record,
                    recovery_scope="unstarted-bootstrap",
                    prove_not_started=prove,
                )
            assert (
                await c.fetchval("SELECT count(*) FROM harness_provider_retries") == 0
            )
        else:
            receipt = await recover(
                c, record, recovery_scope="unstarted-bootstrap", prove_not_started=prove
            )
            assert json.loads(receipt["proof"])["bootstrap_mutations_started"] is True
        assert (
            await c.fetchval("SELECT attempts FROM harness_operation_leases")
            == original.attempts
        )
        assert (
            dict(await c.fetchrow("SELECT * FROM harness_approval_consumption"))
            == before
        )


@pytest.mark.parametrize(
    "fault",
    [None, "receipt", "digest", "journal", "source-fence", "attempted", "absent-label"],
)
async def test_retained_revocation_is_linked_to_actual_predecessor(pool, fault):
    import copy
    import hashlib

    from harness_jobs.provider_retry import effective_step_key
    from harness_jobs.store import _record

    record, original, step = await source(pool, bootstrap=True)

    async def denied(*args):
        proof = await boundary(*args)
        owner = proof["owner_evidence"]
        denial = {
            **{k: owner[k] for k in ("operation_id", "org_id", "workspace_id")},
            **{
                k: "d" * 64
                for k in (
                    "generation",
                    "claim",
                    "plan_sha256",
                    "cloudtrail_sha256",
                    "inventory_sha256",
                )
            },
            "event_ids": ["verified-denial"],
            "denied_request_verified": True,
            "absence_verified": True,
        }
        owner.update(
            evidence_kind="bootstrap-denied-first-grant-v1",
            denied_grant=copy.deepcopy(denial),
        )
        proof.update(
            evidence_kind=owner["evidence_kind"],
            bootstrap_mutations_started=True,
            bootstrap_grants_created=False,
            bootstrap_journal_revoked=True,
            denied_grant=denial,
        )
        return proof

    async with pool.acquire() as c:
        first = await recover(
            c, record, recovery_scope="unstarted-bootstrap", prove_not_started=denied
        )
        lease = await acquire(
            c, operation_id=record.operation_id, holder="next", attempt_id="next"
        )
        current = _record(await c.fetchrow("SELECT * FROM harness_operations"))
        admission = dict(await c.fetchrow("SELECT * FROM harness_approval_consumption"))
    await OperationExecutor(lease, connect=pool.acquire).record_intent(
        idempotency_key=first["replacement_key"],
        provider=step.provider,
        operation_kind=step.operation_kind,
        target=step.target,
    )

    async def retained(*args):
        proof = await boundary(*args)
        prior = json.loads(first["proof"])
        reference = {
            "reauthorization_id": first["reauthorization_id"],
            "source_fence": first["source_fence"],
            "proof_sha256": hashlib.sha256(
                json.dumps(prior, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
            "journal": {
                k: prior["denied_grant"][k]
                for k in (
                    "operation_id",
                    "org_id",
                    "workspace_id",
                    "generation",
                    "claim",
                    "plan_sha256",
                )
            },
        }
        if fault == "receipt":
            reference["reauthorization_id"] = "other"
        elif fault == "digest":
            reference["proof_sha256"] = "0" * 64
        elif fault == "journal":
            reference["journal"]["generation"] = "0" * 64
        elif fault == "source-fence":
            reference["source_fence"] = lease.fence_token
        proof["owner_evidence"].update(
            record_id="fresh-owner-proof",
            evidence_kind="bootstrap-retained-revocation-barrier-v1",
            retained_revocation=copy.deepcopy(reference),
        )
        proof.update(
            owner_evidence_id="fresh-owner-proof",
            evidence_kind=proof["owner_evidence"]["evidence_kind"],
            retained_revocation=reference,
        )
        if fault == "attempted":
            proof["bootstrap_mutations_started"] = True
        elif fault == "absent-label":
            proof["evidence_kind"] = proof["owner_evidence"]["evidence_kind"] = (
                "bootstrap-journal-barrier-v1"
            )
        return proof

    async with pool.acquire() as c:
        await c.execute(
            "UPDATE harness_operation_leases SET expires_at=now()-interval '1 hour',"
            "runtime_deadline=now()-interval '1 hour'"
        )
        kwargs = dict(
            reauthorization_id="retained-human-decision",
            recovery_scope="unstarted-bootstrap",
            prove_not_started=retained,
        )
        if fault:
            with pytest.raises(OperationRefused):
                await recover(c, current, **kwargs)
            assert (
                await c.fetchval("SELECT count(*) FROM harness_provider_retries") == 1
            )
        else:
            second = await recover(c, current, **kwargs)
            assert second["original_key"] == first["replacement_key"]
            assert (
                await effective_step_key(c, current, step) == second["replacement_key"]
            )
            third = await acquire(
                c, operation_id=record.operation_id, holder="last", attempt_id="last"
            )
            assert third.attempts == original.attempts + 2
            assert third.max_attempts == original.max_attempts
        assert (
            dict(await c.fetchrow("SELECT * FROM harness_approval_consumption"))
            == admission
        )
        assert (
            dict(
                await c.fetchrow(
                    "SELECT * FROM harness_provider_retries WHERE source_fence=$1",
                    first["source_fence"],
                )
            )
            == first
        )
