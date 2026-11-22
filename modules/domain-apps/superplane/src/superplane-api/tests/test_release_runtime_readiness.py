from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.adapters.operation_dispatch import OperationDispatcher
from app.config import settings
from app.installation import registration_runtime_checks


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
        "state": "executable",
        "quiescent": None,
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
                "state": "executable",
            },
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"installed": False},
        {"state": "prepared"},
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


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["selected", "other", "absent"])
async def test_installed_readiness_requires_authenticated_organization_scope(
    runtime, monkeypatch, scope
):
    from unittest.mock import AsyncMock

    from fastapi import HTTPException
    from app.routers import installation as router

    composition, _, _, dependencies, calls = runtime
    monkeypatch.setenv("SUPERPLANE_RELEASE_ID", "b" * 64)
    monkeypatch.setenv("SUPERPLANE_SOURCE_REVISION", "c" * 40)
    monkeypatch.setattr(
        router, "runtime_dependencies", AsyncMock(return_value=dependencies)
    )
    monkeypatch.setattr(
        router, "prepared_lifecycle_binding", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        router,
        "capabilities_async",
        AsyncMock(
            return_value={
                "credential_evidence": True,
                "provider_authority": True,
                "allocation_inventory": True,
                "operation_facade": True,
            }
        ),
    )
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                trust_composition=composition,
                domain_policy=object(),
            )
        )
    )
    submitter = SimpleNamespace(
        lease_scopes={"controller_management/org-a"}, workspaces=[]
    )
    if scope == "other":
        with pytest.raises(HTTPException) as failure:
            await router.installation_readiness(request, submitter, "other")
        assert failure.value.status_code == 403
        assert not calls
        return
    result = await router.installation_readiness(
        request, submitter, "org-a" if scope == "selected" else None
    )
    if scope == "absent":
        assert result["runtime_eligibility"] is None
        assert not calls
        return
    assert result["release_id"] == "b" * 64
    assert result["source_revision"] == "c" * 40
    assert result["runtime_eligibility"] == {
        "organization_id": "org-a",
        "worker_image_digest": "sha256:" + "a" * 64,
        "worker_state": "executable",
        "checks": {
            "operation_runtime": True,
            "producer": True,
            "installed_worker": True,
        },
    }
    assert [path for path, _ in calls] == ["/producer-readiness", "/binding-proof"]


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_runtime_endpoint_authenticates_installed_submitter(
    runtime, monkeypatch, enabled
):
    import json
    from unittest.mock import AsyncMock

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from app.routers import installation as router

    composition, proof, producer, dependencies, calls = runtime
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", enabled)
    composition.dispatcher.enabled = enabled
    org_id = "10000000-0000-0000-0000-000000000001"
    proof["org_id"] = producer["org_id"] = producer["domain_org_id"] = org_id
    application = FastAPI()
    application.include_router(router.router)
    application.state.trust_composition = composition
    monkeypatch.setattr(
        router, "runtime_dependencies", AsyncMock(return_value=dependencies)
    )
    monkeypatch.setattr(
        router, "prepared_lifecycle_binding", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        router,
        "capabilities_async",
        AsyncMock(
            return_value={
                "credential_evidence": True,
                "provider_authority": True,
                "allocation_inventory": True,
                "operation_facade": True,
            }
        ),
    )
    monkeypatch.setattr(
        settings,
        "observation_submitters",
        json.dumps(
            [
                {
                    "submitter_id": "release-check",
                    "credential": "fixture-credential",
                    "signing_key": "fixture-signing-key",
                    "workspaces": [],
                    "lease_scopes": [f"controller_management/{org_id}"],
                }
            ]
        ),
    )
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        for headers in ({}, {"Authorization": "wrong-credential"}):
            response = await client.get(
                "/internal/installation", params={"org_id": org_id}, headers=headers
            )
            assert response.status_code == 401
        assert not calls
        response = await client.get(
            "/internal/installation",
            params={"org_id": org_id},
            headers={"Authorization": "fixture-credential"},
        )
        assert response.status_code == 200
        if enabled:
            assert (
                response.json()["runtime_eligibility"]["checks"]["installed_worker"]
                is True
            )
        else:
            assert response.json()["runtime_eligibility"] is None
    assert [path for path, _ in calls] == (
        ["/producer-readiness", "/binding-proof"] if enabled else []
    )
