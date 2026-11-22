from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.adapters.operation_dispatch import OperationDispatcher
from app.config import settings
from app.services.registration_readiness import registration_runtime_checks


@pytest.fixture
def runtime(monkeypatch):
    mode = "native-controller"
    expected = {"worker_image_digest": "sha256:" + "a" * 64}
    proof = {
        "version": 1,
        "installed": True,
        "checked_at": datetime.now(UTC).isoformat(),
        "domain": "superplane",
        "org_id": "org-a",
        "adp_org_id": "adp-a",
        "worker_mode": mode,
        **expected,
    }
    producer = {
        "version": 1,
        "ready": True,
        "domain": "superplane",
        "org_id": "org-a",
        "domain_org_id": "org-a",
        "adp_org_id": "adp-a",
    }
    calls = []

    async def post(path, body):
        calls.append((path, body))
        return producer if path == "/producer-readiness" else proof

    dispatcher = OperationDispatcher(
        None,
        SimpleNamespace(post=post),
        policy_for=lambda _org: SimpleNamespace(adp_org_id="adp-a"),
    )
    facade = SimpleNamespace(_lifecycle_verify=dispatcher.binding_ready)
    composition = SimpleNamespace(dispatcher=dispatcher)
    dependencies = {
        "operation_store": True,
        "authority": True,
        "lifecycle_registry": False,
    }

    async def dependencies_for(selected):
        assert selected is composition
        return dependencies

    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", True)
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", mode)
    monkeypatch.setattr(
        "app.operation_activation.expected_lifecycle_binding", lambda: expected
    )
    monkeypatch.setattr(
        "app.services.provisioning.get_operation_facade", lambda: facade
    )
    monkeypatch.setattr("app.installation.runtime_dependencies", dependencies_for)
    return composition, proof, producer, dependencies, calls


@pytest.mark.asyncio
async def test_registered_runtime_reads_nonconsuming_bound_proof(runtime):
    composition, _, _, _, calls = runtime
    assert all((await registration_runtime_checks(composition, "org-a")).values())
    assert calls == [
        ("/producer-readiness", {"domain": "superplane", "org_id": "org-a"}),
        (
            "/binding-proof",
            {
                "domain": "superplane",
                "org_id": "org-a",
                "worker_mode": "native-controller",
            },
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"installed": False},
        {"worker_mode": "native-lifecycle"},
        {"adp_org_id": "other"},
        {"worker_image_digest": "sha256:" + "b" * 64},
        {"checked_at": "invalid"},
        {"checked_at": (datetime.now(UTC) - timedelta(minutes=5)).isoformat()},
    ],
)
async def test_registered_runtime_refuses_wrong_missing_or_stale_binding(
    runtime, change
):
    composition, proof, _, _, _ = runtime
    proof.update(change)
    assert (await registration_runtime_checks(composition, "org-a"))[
        "installed_worker"
    ] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unavailable", ["producer", "operation_store", "authority", "dispatch"]
)
async def test_registered_runtime_refuses_unavailable_dependencies(
    runtime, monkeypatch, unavailable
):
    composition, _, producer, dependencies, _ = runtime
    if unavailable == "producer":
        producer["ready"] = False
    elif unavailable == "dispatch":
        monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", False)
    else:
        dependencies[unavailable] = False
    assert not all((await registration_runtime_checks(composition, "org-a")).values())
