"""Exercise ADP's private guard against the 0.14.3 request shape, without cloud calls."""

import asyncio
import json

import httpx
import pytest
from app import skypilot_proxy
from fastapi.testclient import TestClient
from harness_jobs.identity import OperationRefused
from superplane_executor.skypilot import SkyPilot


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "mixed_clouds",
        "static_ip",
        "numeric_false",
        "extra_key",
        "missing_key",
        "tenant",
        "project",
        "not_mapping",
        "wrong_route",
        "credential_env",
        "health_token",
    ],
)
def test_nebius_launch_allows_only_exact_public_override(monkeypatch, fault):
    monkeypatch.setenv("SKYPILOT_SERVICE_TOKEN", "x" * 32)
    monkeypatch.setenv("SKYPILOT_HEALTH_TOKEN", "h" * 48)
    forwarded = []

    def backend(request):
        forwarded.append(request)
        return httpx.Response(
            200, json=None, headers={"X-Skypilot-Request-ID": "original-request"}
        )

    original = httpx.AsyncClient
    monkeypatch.setattr(
        skypilot_proxy.httpx,
        "AsyncClient",
        lambda **options: original(transport=httpx.MockTransport(backend), **options),
    )
    body = {
        "task": "resources: {cloud: nebius}",
        "cluster_name": "original-allocation",
        "retry_until_up": False,
        "down": True,
        "idle_minutes_to_autostop": 0,
        "env_vars": {"SKYPILOT_USER_ID": "original-user"},
        "override_skypilot_config": {
            "nebius": {
                "tenant_id": "tenant-fixture0001",
                "project_id": "project-fixture0001",
                "use_static_ip_address": False,
            }
        },
    }
    selected = body["override_skypilot_config"]["nebius"]
    if fault == "mixed_clouds":
        body["override_skypilot_config"]["aws"] = {}
    if fault == "static_ip":
        selected["use_static_ip_address"] = True
    if fault == "numeric_false":
        selected["use_static_ip_address"] = 0
    if fault == "extra_key":
        selected["credentials"] = "forged"
    if fault == "missing_key":
        del selected["use_static_ip_address"]
    if fault == "tenant":
        selected["tenant_id"] = "other-tenant"
    if fault == "project":
        selected["project_id"] = "project-../foreign"
    if fault == "not_mapping":
        body["override_skypilot_config"] = ["nebius"]
    if fault == "credential_env":
        body["env_vars"]["AWS_ACCESS_KEY_ID"] = "forged"
    token = "h" * 48 if fault == "health_token" else "x" * 32
    with TestClient(skypilot_proxy.app) as client:
        response = client.post(
            "/status" if fault == "wrong_route" else "/launch",
            json=body,
            headers={"Authorization": "Bearer " + token},
        )
    if fault:
        assert response.status_code == 403
        assert forwarded == []
    else:
        assert response.status_code == 200
        assert response.headers["X-Skypilot-Request-ID"] == "original-request"
        assert len(forwarded) == 1 and json.loads(forwarded[0].content) == body
        assert "authorization" not in forwarded[0].headers


def test_candidate_guard_denies_tokens_overrides_and_forged_upstream_headers(
    monkeypatch,
):
    monkeypatch.setenv("SKYPILOT_SERVICE_TOKEN", "x" * 32)
    monkeypatch.delenv("SKYPILOT_HEALTH_TOKEN", raising=False)
    forwarded = []
    request_id = "12345678-1234-1234-1234-123456789abc"

    def backend(request):
        forwarded.append(request)
        return httpx.Response(
            200, json=None, headers={"X-Skypilot-Request-ID": request_id}
        )

    original = httpx.AsyncClient
    monkeypatch.setattr(
        skypilot_proxy.httpx,
        "AsyncClient",
        lambda **options: original(transport=httpx.MockTransport(backend), **options),
    )
    with TestClient(skypilot_proxy.app) as client:
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            assert (
                client.post("/launch", json={"task": "{}"}, headers=headers).status_code
                == 401
            )
        assert forwarded == []
        headers = {
            "Authorization": "Bearer " + "x" * 32,
            "X-Skypilot-Auth-Mode": "token",
            "X-Forwarded-User": "administrator",
        }
        refused = client.post(
            "/launch",
            json={"task": "{}", "env_vars": {"AWS_ACCESS_KEY_ID": "forged"}},
            headers=headers,
        )
        assert refused.status_code == 403
        assert forwarded == []
        assert client.get("/api/stream", headers=headers).status_code == 404
        assert forwarded == []
        accepted = client.post("/launch", json={"task": "{}"}, headers=headers)
        assert accepted.status_code == 200
        assert accepted.headers["X-Skypilot-Request-ID"] == request_id
        assert len(forwarded) == 1
        assert forwarded[0].url.path == "/launch"
        for header in ("authorization", "x-skypilot-auth-mode", "x-forwarded-user"):
            assert header not in forwarded[0].headers


@pytest.mark.asyncio
async def test_client_submits_and_polls_through_private_guard(tmp_path, monkeypatch):
    request_id = "12345678-1234-1234-1234-123456789abc"
    token_file = tmp_path / "service-token"
    token_file.write_text("x" * 32)
    monkeypatch.setenv("SKYPILOT_SERVICE_TOKEN", "x" * 32)
    monkeypatch.delenv("SKYPILOT_HEALTH_TOKEN", raising=False)
    forwarded = []
    statuses = iter(["WAITING", "SUCCEEDED"])

    def backend(request):
        forwarded.append(request)
        assert "authorization" not in request.headers
        if request.url.path == "/launch":
            assert request.method == "POST"
            return httpx.Response(
                200, json=None, headers={"X-Skypilot-Request-ID": request_id}
            )
        assert request.url.path == "/api/status"
        assert request.url.params["request_ids"] == request_id
        assert request.url.params["all_status"] == "true"
        return httpx.Response(
            200, json=[{"request_id": request_id, "status": next(statuses)}]
        )

    original_client = httpx.AsyncClient
    client = original_client(
        transport=httpx.ASGITransport(app=skypilot_proxy.app),
        follow_redirects=False,
    )
    monkeypatch.setattr(
        skypilot_proxy.httpx,
        "AsyncClient",
        lambda **options: original_client(
            transport=httpx.MockTransport(backend), **options
        ),
    )
    original_sleep = asyncio.sleep

    async def fast_poll(seconds):
        if seconds != 5:
            await original_sleep(seconds)

    monkeypatch.setattr(asyncio, "sleep", fast_poll)
    async with client:
        sky = SkyPilot("https://sky.example", token_file, client)
        handle = await sky.submit("/launch", {"task": "{}"})
        assert handle == request_id
        checks = []

        async def authorize():
            checks.append(True)

        assert await sky.complete(handle, authorize)
        assert len(checks) == 2
        assert [request.url.path for request in forwarded] == [
            "/launch",
            "/api/status",
            "/api/status",
        ]
        statuses = iter(["WAITING", "SUCCEEDED"])
        checks.clear()

        async def revoke_after_first_poll():
            checks.append(True)
            if len(checks) == 2:
                raise OperationRefused("lease revoked")

        with pytest.raises(OperationRefused, match="lease revoked"):
            await sky.complete(handle, revoke_after_first_poll)
        assert len(forwarded) == 4
        token_file.write_text("rotated-token")
        with pytest.raises(OperationRefused):
            await sky.status(handle)
        assert len(forwarded) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["FAILED", "CANCELLED"])
async def test_client_reports_terminal_failures_through_private_guard(
    tmp_path, monkeypatch, status
):
    request_id = "12345678-1234-1234-1234-123456789abc"
    token_file = tmp_path / "service-token"
    token_file.write_text("x" * 32)
    monkeypatch.setenv("SKYPILOT_SERVICE_TOKEN", "x" * 32)
    monkeypatch.delenv("SKYPILOT_HEALTH_TOKEN", raising=False)

    def backend(request):
        assert request.url.path == "/api/status"
        return httpx.Response(200, json=[{"request_id": request_id, "status": status}])

    original_client = httpx.AsyncClient
    client = original_client(transport=httpx.ASGITransport(app=skypilot_proxy.app))
    monkeypatch.setattr(
        skypilot_proxy.httpx,
        "AsyncClient",
        lambda **options: original_client(
            transport=httpx.MockTransport(backend), **options
        ),
    )
    async with client:
        sky = SkyPilot("https://sky.example", token_file, client)
        assert await sky.status(request_id) == status
        assert not await sky.complete(request_id, lambda: asyncio.sleep(0))


def test_nebius_plugin_routes_require_service_token_and_exact_paths(monkeypatch):
    monkeypatch.setenv("SKYPILOT_SERVICE_TOKEN", "s" * 48)
    monkeypatch.setenv("SKYPILOT_HEALTH_TOKEN", "h" * 48)
    forwarded = []

    def backend(request):
        forwarded.append(request)
        return httpx.Response(200, json={"complete": True})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        skypilot_proxy.httpx,
        "AsyncClient",
        lambda **options: original(transport=httpx.MockTransport(backend), **options),
    )
    with TestClient(skypilot_proxy.app) as client:
        path = "/internal/nebius/hybrid-action"
        assert client.post(path, json={}).status_code == 401
        assert (
            client.post(
                path, json={}, headers={"Authorization": "Bearer " + "h" * 48}
            ).status_code
            == 403
        )
        headers = {"Authorization": "Bearer " + "s" * 48}
        assert (
            client.post(path + "/arbitrary", json={}, headers=headers).status_code
            == 404
        )
        assert (
            client.post(
                path + "?command=arbitrary", json={}, headers=headers
            ).status_code
            == 404
        )
        assert not forwarded
        assert (
            client.post(
                path,
                json={"input": {"activation_code": "private-example"}},
                headers=headers,
            ).status_code
            == 200
        )
        assert len(forwarded) == 1 and forwarded[0].url.path == path
        assert "authorization" not in forwarded[0].headers
        assert b"private-example" in forwarded[0].content
