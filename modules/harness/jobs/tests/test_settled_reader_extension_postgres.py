# ruff: noqa: F811 -- reuse the real native closure fixture.
"""An exhausted reader bootstrap admits exactly one owner-authorized attempt."""

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from harness_jobs import settled_bootstrap, settled_bootstrap_repeat
from harness_jobs.execution import OperationExecutor
from harness_jobs.identity import OperationRefused, ResolvedPrincipal
from harness_jobs.leases import acquire
from harness_jobs.provider_retry import active_call_rows
from harness_jobs.recovery import sweep_scoped_expired_leases
from harness_jobs.store import _record

from .conftest import requires_postgres
from .test_provider_retry_postgres import recover
from .test_settled_bootstrap_repeat_postgres import component_proof
from .test_settled_bootstrap_repeat_postgres import repeated as repeated

pytestmark = [
    requires_postgres,
    pytest.mark.parametrize("repeated", [3], indirect=True),
]


async def extension_proof(repeated):
    first, _, _, operation, lease, call, closure = repeated
    assert lease["attempts"] == lease["max_attempts"] == 5
    value = await component_proof(operation, lease, call, closure, prior=first)
    extension = {
        "authorized_by": first["requester"],
        "authorization": "Authorize one additional attempt for this closed bootstrap",
        "previous_limit": 5,
        "recorded_attempts": 5,
        "additional_attempts": 1,
    }
    for target in (value, value["owner_evidence"]):
        target["attempt_extension"] = dict(extension)
    return value


def arguments(value, *, decision=True):
    deadline = datetime.now(UTC) + timedelta(hours=3)

    async def authorize(*_):
        if not decision:
            raise OperationRefused("fresh original-human decision required")
        return deadline

    async def prove(*_):
        return {**value, "runtime_authority_expires_at": deadline.isoformat()}

    return dict(
        reauthorization_id="reader-sixth-attempt",
        recovery_scope="unstarted-bootstrap",
        settled_bootstrap=True,
        authorize=authorize,
        prove_not_started=prove,
    )


@pytest.mark.parametrize(
    "fault",
    [
        "absent",
        "subject",
        "limit",
        "attempts",
        "additional",
        "boolean",
        "blank",
        "owner",
        "closure",
        "kind",
        "cleanup",
        "sessions",
        "decision",
    ],
)
async def test_exhausted_reader_refuses_missing_or_changed_authority(
    pool, repeated, fault
):
    first, _, paid, operation, lease, _, _ = repeated
    value = await extension_proof(repeated)
    for target in (value, value["owner_evidence"]):
        if fault == "absent":
            target.pop("attempt_extension")
        elif fault in {
            "subject",
            "limit",
            "attempts",
            "additional",
            "boolean",
            "blank",
        }:
            field, changed = {
                "subject": ("authorized_by", "another-human"),
                "limit": ("previous_limit", 4),
                "attempts": ("recorded_attempts", 4),
                "additional": ("additional_attempts", 2),
                "boolean": ("additional_attempts", True),
                "blank": ("authorization", " "),
            }[fault]
            target["attempt_extension"][field] = changed
        elif fault == "kind":
            target["evidence_kind"] = "bootstrap-acquisition-revoked-v1"
    if fault == "owner":
        value["owner_evidence"].pop("attempt_extension")
    elif fault == "closure":
        changed = copy.deepcopy(value["settled_bootstrap"])
        changed["call"]["idempotency_key"] = "another-intent"
        value["settled_bootstrap"] = changed
    elif fault == "cleanup":
        value["bootstrap_journal_revoked"] = False
    elif fault == "sessions":
        value["issued_sessions_expired"] = False
    async with pool.acquire() as connection:
        with pytest.raises(OperationRefused):
            await recover(
                connection,
                _record(operation),
                **arguments(value, decision=fault != "decision"),
            )
        assert (
            dict(await connection.fetchrow("SELECT * FROM harness_operation_leases"))
            == lease
        )
        assert (
            dict(
                await connection.fetchrow("SELECT * FROM harness_approval_consumption")
            )
            == paid
        )
        assert (
            dict(await connection.fetchrow("SELECT * FROM harness_provider_retries"))
            == first
        )


async def test_one_extension_is_atomic_replay_safe_and_retains_original_limits(
    pool, repeated, tmp_path, monkeypatch
):
    first, first_settlement, paid, operation, lease, _, closure = repeated
    value = await extension_proof(repeated)
    args = arguments(value)
    async with pool.acquire() as connection:
        result = await recover(connection, _record(operation), **args)
        assert await recover(connection, _record(operation), **args) == result
        assert json.loads(result["proof"])["settled_bootstrap"] == closure
        assert closure["lease"]["max_attempts"] == 5
        assert settled_bootstrap.validate(closure) == closure
        current = dict(
            await connection.fetchrow("SELECT * FROM harness_operation_leases")
        )
        assert current["attempts"] == 5 and current["max_attempts"] == 6
        assert current["closed_at"] is None
        assert current["fence_token"] == lease["fence_token"] + 1
        assert (
            dict(
                await connection.fetchrow("SELECT * FROM harness_approval_consumption")
            )
            == paid
        )
        assert (
            dict(
                await connection.fetchrow(
                    "SELECT * FROM harness_provider_retries "
                    "WHERE reauthorization_id=$1",
                    first["reauthorization_id"],
                )
            )
            == first
        )
        assert (
            dict(
                await connection.fetchrow(
                    "SELECT * FROM harness_recovery_settlements WHERE receipt_id=$1",
                    first_settlement["receipt_id"],
                )
            )
            == first_settlement
        )
        audits = await connection.fetch(
            "SELECT * FROM harness_execution_audit "
            "WHERE event='execution-attempt-limit-extended'"
        )
        assert len(audits) == 1 and audits[0]["actor"] == first["requester"]
        sixth = await acquire(
            connection,
            operation_id=operation["operation_id"],
            holder="sixth-worker",
            attempt_id="sixth-worker",
        )
        assert sixth.attempts == sixth.max_attempts == 6
        assert await recover(connection, _record(operation), **args) == result
    # Exercise the actual worker consumer with the newly committed receipt. An
    # older worker package rejects it before making this fresh private directory.
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[4] / "modules/domain-apps/superplane")
    )
    from workspace_provisioning.bootstrap_retry import retry_directory

    selected = SimpleNamespace(
        grant=SimpleNamespace(lease=sixth),
        plan_digest=operation["plan_digest"],
        request=SimpleNamespace(
            parameters={"lifecycle_artifact_id": value["source_artifact_id"]}
        ),
    )
    scratch = await retry_directory(
        selected,
        SimpleNamespace(connect=pool.acquire, state_root=tmp_path),
        SimpleNamespace(idempotency_key=result["replacement_key"]),
    )
    assert scratch.is_dir()


@pytest.fixture
async def sixth_closed(pool, repeated):
    _, _, _, operation, _, call, _ = repeated
    value = await extension_proof(repeated)
    async with pool.acquire() as connection:
        receipt = await recover(connection, _record(operation), **arguments(value))
        lease = await acquire(
            connection,
            operation_id=operation["operation_id"],
            holder="sixth-worker",
            attempt_id="sixth-worker",
        )
        current = _record(await connection.fetchrow("SELECT * FROM harness_operations"))
    await OperationExecutor(lease, connect=pool.acquire).record_intent(
        idempotency_key=receipt["replacement_key"],
        provider=call["provider"],
        operation_kind=call["operation_kind"],
        target=call["target"],
    )

    async def retained(connection, claim, result):
        await connection.execute(
            "INSERT INTO harness_recovery_settlements("
            "receipt_id,operation_id,org_id,workspace_id,job_id,attempt_id,"
            "claim_holder,claim_attempt_id,claim_fence_token,"
            "payload_digest,accounting) "
            "VALUES('sixth-settlement',$1,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb)",
            current.operation_id,
            current.org_id,
            current.workspace_id,
            current.job_id,
            current.attempt_id,
            claim.holder,
            claim.attempt_id,
            claim.fence_token,
            "c" * 64,
            json.dumps(
                {"action": "unknown", "budget": "retain", "release_permitted": False}
            ),
        )

    async with pool.acquire() as connection:
        await connection.execute(
            "UPDATE harness_operation_leases SET expires_at=now()-interval '1 second',"
            "runtime_deadline=now()-interval '1 second'"
        )
        result = await sweep_scoped_expired_leases(
            connection,
            principal=ResolvedPrincipal(
                current.org_id,
                current.workspace_id,
                "sixth-observer",
                frozenset({"workspace:recover"}),
            ),
            max_reconcile_attempts=1,
            on_settled=retained,
        )
        assert result.results[0].action == "unknown"
        await connection.execute(
            "UPDATE harness_recovery_settlements SET delivered_at=clock_timestamp() "
            "WHERE receipt_id='sixth-settlement'"
        )
        operation = dict(await connection.fetchrow("SELECT * FROM harness_operations"))
        lease = dict(
            await connection.fetchrow("SELECT * FROM harness_operation_leases")
        )
        calls = await active_call_rows(
            connection,
            operation["operation_id"],
            await connection.fetch("SELECT * FROM harness_provider_call_intent"),
        )
        closure = await settled_bootstrap.read(connection, operation, lease, calls[0])
    return operation, lease, dict(calls[0]), closure, receipt


@pytest.mark.parametrize(
    "fault", [None, "missing", "owner", "limit", "attempts", "receipt", "audit"]
)
async def test_later_closure_requires_the_consumed_extension(pool, sixth_closed, fault):
    operation, lease, call, closure, receipt = sixth_closed
    changed = copy.deepcopy(closure)
    prior = changed["predecessor"]
    proof = json.loads(prior["proof"])
    if fault == "missing":
        proof.pop("attempt_extension")
        proof["owner_evidence"].pop("attempt_extension")
    elif fault == "owner":
        proof["owner_evidence"]["attempt_extension"]["authorized_by"] = "foreign"
    elif fault == "limit":
        changed["lease"]["max_attempts"] = 7
    elif fault == "attempts":
        changed["lease"]["attempts"] = 7
    elif fault == "receipt":
        prior["requester"] = "foreign"
    elif fault == "audit":
        async with pool.acquire() as connection:
            await connection.execute(
                "DELETE FROM harness_execution_audit "
                "WHERE event='execution-attempt-limit-extended'"
            )
            with pytest.raises(OperationRefused):
                await settled_bootstrap.read(connection, operation, lease, call)
        return
    prior["proof"] = json.dumps(proof)
    if fault:
        with pytest.raises(OperationRefused):
            settled_bootstrap.validate(changed)
    else:
        assert settled_bootstrap.validate(changed) == changed
        assert lease["attempts"] == lease["max_attempts"] == 6
        assert proof["settled_bootstrap"]["lease"]["max_attempts"] == 5
        assert changed.get("unstarted_retries", []) == []
        with pytest.raises(OperationRefused):
            settled_bootstrap_repeat.validate_attempt_extension(
                proof["attempt_extension"], changed
            )
        next_proof = await component_proof(
            operation, lease, call, closure, prior=receipt
        )
        async with pool.acquire() as connection:
            next_args = arguments(next_proof)
            next_args["reauthorization_id"] = "another-native-decision"
            with pytest.raises(OperationRefused, match="exhausted"):
                await recover(connection, _record(operation), **next_args)
