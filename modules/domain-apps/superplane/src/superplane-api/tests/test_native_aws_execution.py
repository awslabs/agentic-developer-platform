"""Native requirements flow through the existing registered issue API."""

import importlib.util
from pathlib import Path

import pytest

from tests.test_aws_hybrid_profile_renderer import renderer
from tests.test_nebius_deployment_plan import hybrid_fixture
from tests.test_registered_dispatch import registered_scope
from app.services.registered_dispatch import approved_preview
from app.services.registered_profiles import render_registered_profiles
from superplane_executor.deployment_plan import validate_request


def native_scope(tmp_path, *, spot=True):
    _, original, scope, target, _ = registered_scope(tmp_path)
    base = scope["profile"]
    base["plan"]["regions"] = [base["plan"]["regions"][0]]
    profile = renderer().build_native_profile(
        base, hybrid_fixture(base["plan"]["node_count"]), prefix="workload", spot=spot
    )["workload-native"]
    scope.update(
        profile=profile, profile_id="workload-native", execution_mode="issue-agent"
    )
    scope["profile_path"].write_text(
        render_registered_profiles("org-a", "adp-a", {"workload-native": profile})
    )
    return original, scope, target


@pytest.mark.parametrize("spot", [True, False])
def test_native_helper_registration_preview_has_no_preselected_region_or_image(
    tmp_path,
    spot,
):
    original, scope, target = native_scope(tmp_path, spot=spot)
    plan = scope["profile"]["plan"]
    path = (
        Path(__file__).resolve().parents[3]
        / "agent/skills/skypilot/scripts/capacity_task.py"
    )
    spec = importlib.util.spec_from_file_location("native_capacity_task", path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    requirements = {
        "parameters_b": 1,
        "weight_bits": 8,
        "kv_cache_gb_per_1024_tokens": 1,
        "context_tokens": 1024,
        "concurrency": 1,
        "runtime_overhead_gb": 1,
        "gpu_memory_gb": {g.split(":")[0]: 80 for g in plan["accelerators"]},
    }
    task = helper.capacity_task(
        name="gpu-native",
        gpus=plan["accelerators"],
        nodes=plan["node_count"],
        disk_gb=plan["disk_size"],
        hold_seconds=300,
        clouds=["aws"],
        spot=spot,
        model_requirements=requirements,
    )
    original = original["operation"]
    handoff = helper.operation_handoff(
        task,
        requirements,
        workspace=original["workspace"],
        target=original["target"],
        eks_region=original["eks_region"],
        budget_usd=original["budget_usd"],
        deadline_utc=original["deadline_utc"],
        retention="cleanup",
    )
    assert handoff["operation"]["allowed_regions"] == []
    assert handoff["operation"]["join_path_by_region"] == {}
    preview = approved_preview(
        handoff,
        target=target,
        name="model-server",
        model_options=plan["model_options"],
        **scope,
    )
    parsed = validate_request(
        preview.request,
        target,
        org_id=scope["principal"].org_id,
        workspace_id=scope["principal"].workspace_id,
    )
    assert parsed.native_aws == plan["aws_native_placement"]
    assert parsed.spot_only is spot
    assert preview.request.parameters["registered_spot"] == str(spot).lower()
    assert preview.request.parameters["registered_regions"] == "[]"
    assert parsed.cluster_region == original["eks_region"]
    assert (
        not {"regions", "region", "image_id", "vpc_name", "provider_probe"}
        & plan.keys()
    )
    assert parsed.data["workload"]["image"] == plan["workload"]["image"]


def native_provider(state="selected", status="SUCCEEDED"):
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock
    from app.services.aws_hybrid_execution import IssueNativeAWSProvider

    p = object.__new__(IssueNativeAWSProvider)
    p.plan = NS(
        cluster_name="sp-" + "a" * 32,
        cloud_cluster_name="sp-" + "a" * 32,
        data={"provider_account_id": "000000000002"},
    )
    p.scope = {
        "operation_id": "operation",
        "org_id": "org",
        "workspace_id": "workspace",
        "allocation_id": "allocation",
        "cluster_name": p.plan.cluster_name,
    }
    p.meta, p.observation = {}, None
    p.sky = NS(status=AsyncMock(return_value=status))
    p.context = NS(
        journal=AsyncMock(
            return_value=[
                {
                    "operation_kind": "launch",
                    "request_id": "launch-request",
                    "idempotency_key": "launch-step",
                }
            ]
        )
    )
    binding = {"region": "ap-south-2"}
    reply = {
        "provider": "aws",
        "account_id": "000000000002",
        "operation_id": "operation",
        "cluster_name": p.plan.cluster_name,
        "cloud_cluster_name": p.plan.cloud_cluster_name,
        "proof": None,
        "state": state,
        "region": "ap-south-2",
        "binding": binding if state == "selected" else None,
    }
    if state == "empty":
        reply.update(proof="native-launch-exhausted", region=None)
    observation = {key: [] for key in p.kinds}
    observation["instances"] = [
        {"id": "owned-node", "region": "ap-south-2", "state": "RUNNING"}
    ]
    retention = {ids: [] for ids, _ in p.kinds.values()}
    retention["instance_ids"] = ["owned-node"]
    p.backend = NS(
        selected=None,
        identity=AsyncMock(),
        placement=AsyncMock(return_value=reply),
        inventory=AsyncMock(
            return_value={"observation": observation, "retention": retention}
        ),
        inventory_seed=lambda *a: retention,
    )
    p.backend.bind = lambda actual: setattr(
        p.backend, "selected", {"region": actual["region"], "binding": actual}
    )
    p.save, p.remember = AsyncMock(), AsyncMock()
    return p


async def test_native_placement_uses_observed_region_before_existing_inventory():
    p = native_provider()
    result = await p.inventory()
    assert p.compute_region == "ap-south-2"
    assert p.meta["native_binding"] == {"region": "ap-south-2"}
    assert result["instances"][0]["id"] == "owned-node"
    assert p.remember.await_args.args[-2:] == ("launch-request", "ap-south-2")
    assert list(p.retained_resources()) == [("instance", "owned-node", "ap-south-2")]


async def test_native_pending_handle_can_be_torn_down_but_cannot_prove_absence():
    from harness_jobs.identity import OperationRefused
    import pytest

    p = native_provider("pending", "FAILED")
    await p.capture_before_down([], [])
    assert p.backend.selected is None and p.observation is None
    with pytest.raises(OperationRefused):
        await p.inventory(fresh=True)
    p.save.assert_not_awaited()


async def test_native_missing_handle_never_becomes_empty_without_exact_request_proof():
    from harness_jobs.identity import OperationRefused
    import pytest

    p = native_provider("missing", "FAILED")
    with pytest.raises(OperationRefused):
        await p.inventory()
    p = native_provider("empty", "FAILED")
    result = await p.inventory()
    assert result["complete"] is True and not result["instances"]
    assert list(p.retained_resources()) == []
    p.backend.inventory.assert_not_awaited()
    p.backend.placement.return_value.pop("proof")
    with pytest.raises(OperationRefused):
        await p.inventory(fresh=True)


def native_failure_provider(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock
    from app.services import nebius_execution as hybrid

    p = native_provider("empty", "FAILED")
    rows = p.context.journal.return_value
    rows.append(
        {
            "operation_kind": "delete_cluster",
            "request_id": "down-request",
            "idempotency_key": "down-step",
        }
    )
    observations = [
        {"action": "launch", "status": "FAILED", "request_id": "launch-request"},
        {"action": "down", "status": "FAILED", "request_id": "down-request"},
    ]

    @asynccontextmanager
    async def connect():
        yield NS()

    p.context.owner = NS(operation_connect=connect)
    p.context.verify = AsyncMock()
    p.context.runtime = NS(observe=AsyncMock())
    outcomes = {"launch-step": None, "down-step": None}
    read = AsyncMock(
        side_effect=lambda connection, *, idempotency_key: NS(
            outcome=outcomes[idempotency_key]
        )
    )
    monkeypatch.setattr(hybrid, "read_call", read)
    return p, observations, outcomes


async def test_native_empty_cleanup_resolves_only_exact_current_launch_and_down(
    monkeypatch,
):
    from app.services import nebius_execution as hybrid

    p, observations, outcomes = native_failure_provider(monkeypatch)
    assert await p.reconcile_failure(observations) == (True, True)
    assert p.context.runtime.observe.await_count == 2
    assert {
        c.kwargs["idempotency_key"] for c in p.context.runtime.observe.await_args_list
    } == {"launch-step", "down-step"}
    assert all(
        c.kwargs["outcome"] == hybrid.CallOutcome.ABSENT
        for c in p.context.runtime.observe.await_args_list
    )
    assert observations[0]["status"] == observations[1]["status"] == "FAILED"
    outcomes.update({key: hybrid.CallOutcome.ABSENT for key in outcomes})
    p.backend.identity.reset_mock()
    p.backend.placement.reset_mock()
    p.context.verify.reset_mock()
    assert await p.reconcile_failure(observations) == (True, False)
    assert p.context.runtime.observe.await_count == 2
    p.backend.identity.assert_not_awaited()
    p.backend.placement.assert_not_awaited()
    p.context.verify.assert_awaited_once()


@pytest.mark.parametrize("resolved", [(), ("launch-step",), ("down-step",)])
async def test_native_pending_or_partial_outcomes_still_require_fresh_proof(
    monkeypatch, resolved
):
    from app.services import nebius_execution as hybrid
    from harness_jobs.identity import OperationRefused

    p, observations, outcomes = native_failure_provider(monkeypatch)
    outcomes.update({key: hybrid.CallOutcome.ABSENT for key in resolved})
    p.backend.placement.return_value["proof"] = None
    with pytest.raises(OperationRefused, match="absence has not been verified"):
        await p.reconcile_failure(observations)
    p.backend.identity.assert_awaited_once()
    p.backend.placement.assert_awaited_once()
    p.context.runtime.observe.assert_not_awaited()


async def test_native_resolved_calls_still_require_current_authority(monkeypatch):
    from app.services import nebius_execution as hybrid
    from harness_jobs.identity import OperationRefused

    p, observations, outcomes = native_failure_provider(monkeypatch)
    outcomes.update({key: hybrid.CallOutcome.ABSENT for key in outcomes})
    p.context.verify.side_effect = OperationRefused("authority revoked")
    with pytest.raises(OperationRefused, match="authority revoked"):
        await p.reconcile_failure(observations)
    p.context.runtime.observe.assert_not_awaited()


async def test_native_resolved_calls_do_not_replace_fresh_finalizer_proof(monkeypatch):
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock
    from app.services import nebius_execution as hybrid
    from harness_jobs.identity import OperationRefused

    p, observations, outcomes = native_failure_provider(monkeypatch)
    outcomes.update({key: hybrid.CallOutcome.ABSENT for key in outcomes})
    assert await p.reconcile_failure(observations) == (True, False)
    p.backend.placement.assert_not_awaited()

    # Exercise the actual finalizer discovery, with current proof unavailable.
    # Prior resolved calls cannot make this later physical observation succeed.
    finalizer = object.__new__(hybrid.NebiusFinalizer)
    finalizer.provider, finalizer.known = p, AsyncMock(return_value={})
    operation = NS(
        grant=NS(lease=NS()), request=NS(parameters={"allocation_id": "allocation"})
    )
    p.backend.placement.return_value["proof"] = None
    with pytest.raises(OperationRefused, match="absence has not been verified"):
        await finalizer.discover(operation, {}, p.plan, p.context.journal.return_value)
    p.backend.identity.assert_awaited_once()
    p.backend.placement.assert_awaited_once()
    p.context.runtime.observe.assert_not_awaited()


async def test_native_empty_cleanup_refuses_extra_or_changed_original_requests(
    monkeypatch,
):
    from app.services import nebius_execution as hybrid
    from harness_jobs.identity import OperationRefused
    import pytest

    for fault in ("extra", "changed", "no-proof"):
        p, observations, outcomes = native_failure_provider(monkeypatch)
        rows = p.context.journal.return_value
        # Even fully resolved calls cannot bypass the exact original-row check.
        if fault != "no-proof":
            outcomes.update({key: hybrid.CallOutcome.ABSENT for key in outcomes})
        if fault == "extra":
            rows.append(
                {
                    "operation_kind": "wireguard-node-0",
                    "request_id": "extra",
                    "idempotency_key": "extra",
                }
            )
        elif fault == "changed":
            rows[1]["request_id"] = "other-down"
        else:
            p.backend.placement.return_value["proof"] = None
        with pytest.raises(OperationRefused):
            await p.reconcile_failure(observations)


@pytest.mark.parametrize("spot", [True, False])
def test_native_profile_purchase_mode_cannot_disagree_with_policy(tmp_path, spot):
    from superplane_contracts.registered_profiles import valid_profile

    _, scope, _ = native_scope(tmp_path, spot=spot)
    profile = scope["profile"]
    assert valid_profile(profile)
    profile["plan"]["spot"] = not spot
    assert not valid_profile(profile)
