"""Recovery can validate lineage without obtaining any execution authority."""

import asyncio
from contextlib import asynccontextmanager
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest

from account_factory.modes import OwnershipMode
from workspace_provisioning import runtime
from workspace_provisioning.artifacts import (
    canonical,
    continuation_parameters,
    digest,
    initial_execution_steps,
)
from workspace_provisioning.runtime_config import LifecycleRefused

from .test_lifecycle_artifacts import artifact, Reader


def test_supplied_managed_runtime_refuses_before_authority_or_worker_state(
    monkeypatch, tmp_path
):
    async def validated(operation, context):
        return (
            {"workspace_variables": {"networking_mode": "supplied"}},
            SimpleNamespace(mode=OwnershipMode.EXISTING_ACCOUNT_MANAGED),
            None,
            None,
            None,
        )

    async def forbidden(*args, **kwargs):
        raise AssertionError("unsupported managed runtime must not obtain authority")

    monkeypatch.setattr(runtime, "validate_phase", validated)
    monkeypatch.setattr(runtime, "current_operation", forbidden)
    monkeypatch.setattr(runtime, "delivery_session", forbidden)
    context = SimpleNamespace(state_root=tmp_path / "never-created")
    operation = SimpleNamespace(
        request=SimpleNamespace(parameters={"lifecycle_inputs": "{}"}),
        grant=SimpleNamespace(
            lease=SimpleNamespace(org_id="org", workspace_id="workspace")
        ),
    )
    with pytest.raises(LifecycleRefused, match="requires owned networking"):
        asyncio.run(runtime.run_lifecycle(operation, context))
    assert list(tmp_path.iterdir()) == []


def setup(monkeypatch, row):
    markers = ({"runtime": "approved"}, object(), object())
    monkeypatch.setattr(
        runtime, "validated_request", lambda operation, context: markers
    )
    parameters = continuation_parameters(row)
    operation = SimpleNamespace(
        request=SimpleNamespace(parameters=parameters),
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                org_id=row["org_id"],
                workspace_id=row["workspace_id"],
                operation_id="apply-operation",
            )
        ),
    )
    source = {
        "state": "succeeded",
        "org_id": row["org_id"],
        "workspace_id": row["workspace_id"],
        "job_id": row["source_job_id"],
        "attempt_id": row["source_attempt_id"],
        "plan_digest": row["source_payload_digest"],
        "request_payload": row["source_request_payload"],
    }

    class Shared:
        async def fetchrow(self, sql, operation_id):
            if "harness_provider_retries" in sql:
                assert operation_id == "apply-operation"
                return None
            assert operation_id == row["source_operation_id"]
            return source

    @asynccontextmanager
    async def connect():
        yield Shared()

    class NoAuthority:
        def __getattr__(self, name):
            raise AssertionError(
                "pure validation must not resolve/deliver/preflight: " + name
            )

    context = SimpleNamespace(
        connect=connect, domain_connect=Reader(row).connect, authority=NoAuthority()
    )
    return operation, context, source, markers


def test_exact_source_lineage_without_execution_resolution(monkeypatch):
    row = artifact()
    operation, context, _, markers = setup(monkeypatch, row)
    result = asyncio.run(runtime.validate_phase(operation, context))
    assert result[:3] == markers
    assert result[3] == row
    assert result[4].step_id == "apply-infrastructure"


@pytest.mark.parametrize(
    "key",
    [
        "max_cost_micros",
        "allocation_id",
        "lifecycle_policy_sha256",
        "credential_id",
        "lifecycle_request",
        "execution_steps",
    ],
)
def test_changed_continuation_cannot_reuse_original_proposal(monkeypatch, key):
    operation, context, _, _ = setup(monkeypatch, artifact())
    operation.request.parameters[key] = "changed"
    with pytest.raises(LifecycleRefused, match="continuation differs"):
        asyncio.run(runtime.validate_phase(operation, context))


@pytest.mark.parametrize(
    "key",
    [
        "job_id",
        "attempt_id",
        "org_id",
        "workspace_id",
        "plan_digest",
        "request_payload",
        "state",
    ],
)
def test_source_must_be_completed_original_admission(monkeypatch, key):
    operation, context, source, _ = setup(monkeypatch, artifact())
    source[key] = "changed"
    with pytest.raises(LifecycleRefused, match="completed original"):
        asyncio.run(runtime.validate_phase(operation, context))


def test_historical_recovery_does_not_extend_execution_proposal_expiry(monkeypatch):
    row = artifact()
    row["created_at"] -= timedelta(hours=2)
    operation, context, _, _ = setup(monkeypatch, row)
    with pytest.raises(LifecycleRefused, match="expired"):
        asyncio.run(runtime.validate_phase(operation, context))
    assert (
        asyncio.run(runtime.validate_phase(operation, context, require_fresh=False))[3]
        == row
    )


def test_historical_budget_validation_does_not_enable_execution(monkeypatch):
    from harness_jobs.execution_rpc import ExecutionGrant
    from harness_jobs.identity import REQUIRED_PERMISSION, ResolvedPrincipal
    from harness_jobs.leases import ExecutionLease
    from harness_jobs.recovery_grant import RecoveryGrant
    from workspace_provisioning import planning_budget

    row = artifact()
    amendment = {
        "source_operation_id": row["source_operation_id"],
        "source_plan_digest": row["source_payload_digest"],
        "previous_daily_micros": 3000000,
        "daily_micros": 5000000,
        "next_lifecycle_inputs": canonical(
            {"isolation_mode": "namespace", "budget_max_daily_usd": "5"}
        ),
        "next_plan_revision": "c" * 64,
    }
    row["artifact_metadata_json"] = canonical(
        {"next_phase": "apply-infrastructure", "daily_budget_amendment": amendment}
    )
    row["artifact_id"] = digest(
        {k: v for k, v in row.items() if k not in {"artifact_id", "created_at"}}
    )
    operation, context, _, _ = setup(monkeypatch, row)
    now = row["created_at"]
    lease = ExecutionLease(
        operation_id="apply-operation",
        org_id=row["org_id"],
        workspace_id=row["workspace_id"],
        holder="worker",
        fence_token=1,
        attempt_id="attempt",
        acquired_at=now,
        expires_at=now + timedelta(minutes=1),
        runtime_deadline=now + timedelta(minutes=1),
        attempts=1,
    )
    principal = ResolvedPrincipal(
        row["org_id"],
        row["workspace_id"],
        "worker",
        frozenset({REQUIRED_PERMISSION, "workspace:recover"}),
    )
    operation.grant = ExecutionGrant(principal, lease)

    async def expired_confirmation(*args, require_fresh=True, **kwargs):
        if require_fresh:
            raise LifecycleRefused("consumed planning budget confirmation expired")
        return amendment

    monkeypatch.setattr(planning_budget, "approved_budget", expired_confirmation)
    with pytest.raises(LifecycleRefused, match="confirmation expired"):
        asyncio.run(runtime.validate_phase(operation, context))
    # Historical proposal reads in paid after-step inventory are not recovery.
    with pytest.raises(LifecycleRefused, match="confirmation expired"):
        asyncio.run(runtime.validate_phase(operation, context, require_fresh=False))
    operation.grant = RecoveryGrant(principal, lease)
    with pytest.raises(LifecycleRefused, match="confirmation expired"):
        asyncio.run(runtime.validate_phase(operation, context))
    assert (
        asyncio.run(runtime.validate_phase(operation, context, require_fresh=False))[3]
        == row
    )


def test_initial_execution_has_only_the_exact_described_phase(monkeypatch):
    row = artifact()
    operation, context, _, _ = setup(monkeypatch, row)
    parameters = json.loads(row["parameters_json"])
    parameters["execution_steps"] = initial_execution_steps(parameters)
    operation.request.parameters = parameters
    assert (
        asyncio.run(runtime.validate_phase(operation, context))[4].step_id
        == "prepare-infrastructure"
    )
    parameters["execution_steps"] = "[]"
    with pytest.raises(LifecycleRefused, match="initial lifecycle descriptors"):
        asyncio.run(runtime.validate_phase(operation, context))


@pytest.mark.asyncio
async def test_current_authority_deadline_cancels_preflight(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from workspace_provisioning import authority

    real_timeout = asyncio.timeout
    limits = []
    cancelled = []

    def short_timeout(seconds):
        limits.append(seconds)
        return real_timeout(0.01)

    async def preflight(operation):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(True)

    lease = SimpleNamespace(
        **{
            name: name
            for name in (
                "operation_id",
                "org_id",
                "workspace_id",
                "holder",
                "attempt_id",
                "fence_token",
            )
        }
    )
    operation = SimpleNamespace(
        grant=SimpleNamespace(lease=lease),
        job_id="job",
        plan_digest="digest",
        reservation_state="confirmed",
        request=SimpleNamespace(action="inspect", parameters={}),
    )
    context = SimpleNamespace(
        authority=SimpleNamespace(
            resolve=AsyncMock(return_value=operation), preflight=preflight
        )
    )
    monkeypatch.setattr(authority.asyncio, "timeout", short_timeout)
    with pytest.raises(TimeoutError):
        await authority.current_operation(operation, context)
    assert limits == [30] and cancelled == [True]
