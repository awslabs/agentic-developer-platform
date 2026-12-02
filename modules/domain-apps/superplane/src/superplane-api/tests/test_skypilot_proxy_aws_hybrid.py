"""AWS fixed-script endpoints cross the real ASGI guard with exact boundaries."""

import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app import skypilot_proxy

ROUTES = ("identity", "inventory", "hybrid-action", "hybrid-action-status", "placement")
SERVICE = {"Authorization": "Bearer " + "s" * 48}
HEALTH = {"Authorization": "Bearer " + "h" * 48}


@pytest.fixture
def transport(monkeypatch):
    monkeypatch.setenv("SKYPILOT_SERVICE_TOKEN", "s" * 48)
    monkeypatch.setenv("SKYPILOT_HEALTH_TOKEN", "h" * 48)
    state = SimpleNamespace(requests=[], options=[], status=200, fail=False)

    def backend(request):
        state.requests.append(request)
        if state.fail:
            raise httpx.ReadTimeout("upstream unavailable", request=request)
        return httpx.Response(
            state.status,
            json={"accepted": True},
            headers={
                "X-Skypilot-Request-ID": "original-request",
                "Location": "https://foreign.invalid",
            },
        )

    original = httpx.AsyncClient

    def client(**options):
        state.options.append(options)
        return original(transport=httpx.MockTransport(backend), **options)

    monkeypatch.setattr(skypilot_proxy.httpx, "AsyncClient", client)
    return state


@pytest.mark.parametrize("route", ROUTES)
def test_service_can_forward_only_the_exact_aws_post_route(transport, route):
    path = "/internal/aws-hybrid/" + route
    body = {
        "binding": {"region": "us-east-1"},
        "input": {"activation_code": "private-fixture"},
    }
    if route == "placement":
        body = {
            "org_id": "org",
            "workspace_id": "workspace",
            "allocation_id": "allocation",
            "operation_id": "operation",
            "cluster_name": "original-allocation",
            "policy": {
                "account_id": "000000000002",
                "instance_profile": "existing-node",
                "node_count": 1,
                "disk_size": 80,
                "accelerators": ["H100:1"],
                "max_gpus_per_node": 1,
            },
            "launch_request_id": "original-launch",
            "down_request_id": "original-down",
        }
    headers = {**SERVICE, "X-Skypilot-Auth-Mode": "token", "X-Forwarded-User": "forged"}
    with TestClient(skypilot_proxy.app) as client:
        response = client.post(path, json=body, headers=headers)
    assert response.status_code == 200
    assert response.headers["X-Skypilot-Request-ID"] == "original-request"
    assert "location" not in response.headers
    assert len(transport.requests) == 1
    forwarded = transport.requests[0]
    assert forwarded.method == "POST"
    assert str(forwarded.url) == "http://127.0.0.1:46580" + path
    assert json.loads(forwarded.content) == body
    assert all(
        name not in forwarded.headers
        for name in ("authorization", "x-skypilot-auth-mode", "x-forwarded-user")
    )
    assert transport.options == [
        {"timeout": 20, "follow_redirects": False, "trust_env": False}
    ]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    "fault,status",
    [
        ("missing", 401),
        ("wrong-token", 401),
        ("health", 403),
        ("query", 404),
        ("method", 404),
        ("extension", 404),
        ("encoded", 404),
        ("oversize", 413),
    ],
)
def test_aws_routes_refuse_before_any_upstream_call(transport, route, fault, status):
    path = "/internal/aws-hybrid/" + route
    headers, method, body = SERVICE, "POST", b"{}"
    if fault == "missing":
        headers = {}
    elif fault == "wrong-token":
        headers = {"Authorization": "Bearer wrong"}
    elif fault == "health":
        headers = HEALTH
    elif fault == "query":
        path += "?command=unreviewed"
    elif fault == "method":
        method = "GET"
    elif fault == "extension":
        path += "/arbitrary"
    elif fault == "encoded":
        path = path.replace("aws-hybrid", "aws%2dhybrid")
    elif fault == "oversize":
        body = b"x" * (2 * 1024 * 1024 + 1)
    with TestClient(skypilot_proxy.app) as client:
        response = client.request(method, path, headers=headers, content=body)
    assert response.status_code == status
    assert not transport.requests and not transport.options


def test_aws_body_bound_and_upstream_failure_behavior(transport):
    path = "/internal/aws-hybrid/inventory"
    with TestClient(skypilot_proxy.app) as client:
        assert (
            client.post(
                path, headers=SERVICE, content=b"x" * (2 * 1024 * 1024)
            ).status_code
            == 200
        )
        transport.status = 302
        assert client.post(path, headers=SERVICE, json={}).status_code == 502
        transport.fail = True
        assert client.post(path, headers=SERVICE, json={}).status_code == 503
    assert len(transport.requests) == 3
    assert all(
        options["timeout"] == 20 and options["follow_redirects"] is False
        for options in transport.options
    )


def test_native_launch_exact_public_override_crosses_authenticated_proxy(transport):
    body = {
        "task": json.dumps(
            {
                "num_nodes": 1,
                "resources": {
                    "cloud": "aws",
                    "accelerators": "H100:1",
                    "use_spot": True,
                },
            }
        ),
        "cluster_name": "native-allocation",
        "retry_until_up": False,
        "down": True,
        "idle_minutes_to_autostop": 0,
        "env_vars": {"SKYPILOT_USER_ID": "original-user"},
        "override_skypilot_config": {
            "aws": {"remote_identity": "existing-node", "disk_encrypted": True}
        },
    }
    with TestClient(skypilot_proxy.app) as client:
        response = client.post("/launch", json=body, headers=SERVICE)
    assert response.status_code == 200
    assert len(transport.requests) == 1
    assert json.loads(transport.requests[0].content) == body
