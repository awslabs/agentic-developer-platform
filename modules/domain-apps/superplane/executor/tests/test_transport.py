"""Pinned REST behavior, token rotation, and rejection without ambient credentials."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from botocore.credentials import Credentials
from harness_jobs.identity import (
    OperationRefused,
    OperationRequest,
    encode_payload,
    payload_digest,
)

from superplane_executor.authority import GatewayAuthority
from superplane_executor.skypilot import SkyPilot


async def test_skypilot_uses_header_handle_and_never_retries_mutation(tmp_path):
    token = tmp_path / "token"
    token.write_text("a" * 32)
    requests = []
    request_id = "12345678-1234-1234-1234-123456789abc"

    def transport(request):
        requests.append(request)
        if request.url.path == "/launch":
            assert isinstance(json.loads(request.content)["task"], str)
            assert request.headers["Authorization"] == "Bearer " + "a" * 32
            return httpx.Response(
                200, json=None, headers={"X-Skypilot-Request-ID": request_id}
            )
        assert request.url.path == "/api/status"
        assert request.headers["Authorization"] == "Bearer " + "b" * 32
        return httpx.Response(
            200,
            json=[
                {
                    "request_id": request_id,
                    "status": "SUCCEEDED",
                    "return_value": "never decode pickle",
                }
            ],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        sky = SkyPilot("https://sky.example", token, client)
        handle = await sky.submit("/launch", {"task": "{}", "cluster_name": "scoped"})
        token.write_text("b" * 32)
        assert await sky.complete(handle, AsyncMock())
        assert len(requests) == 2


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(307, headers={"Location": "https://other.example"}),
        httpx.Response(503),
        httpx.Response(200, json={"request_id": "legacy-body-is-not-supported"}),
        httpx.Response(200, json=None, headers={"X-Skypilot-Request-ID": "12345678"}),
    ],
)
async def test_uncertain_launch_is_not_retried(tmp_path, response):
    token = tmp_path / "token"
    token.write_text("a" * 32)
    calls = []

    def transport(request):
        calls.append(request)
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        sky = SkyPilot("https://sky.example", token, client)
        with pytest.raises(OperationRefused):
            await sky.submit("/launch", {"task": "{}"})
        assert len(calls) == 1


@pytest.mark.parametrize("state", ["WAITING", "FAILED", "CANCELLED"])
async def test_skypilot_observes_waiting_and_terminal_failures(tmp_path, state):
    token = tmp_path / "token"
    token.write_text("a" * 32)
    request_id = "12345678-1234-1234-1234-123456789abc"

    def transport(request):
        assert request.url.params["request_ids"] == request_id
        assert request.headers["Authorization"] == "Bearer " + "a" * 32
        return httpx.Response(200, json=[{"request_id": request_id, "status": state}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        sky = SkyPilot("https://sky.example", token, client)
        assert await sky.status(request_id) == state
        if state != "WAITING":
            assert not await sky.complete(request_id, AsyncMock())


@pytest.mark.parametrize("body", ["not-json", "[null]", "[]"])
async def test_skypilot_refuses_malformed_request_status(tmp_path, body):
    token = tmp_path / "token"
    token.write_text("a" * 32)
    request_id = "12345678-1234-1234-1234-123456789abc"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=body))
    ) as client:
        sky = SkyPilot("https://sky.example", token, client)
        with pytest.raises(OperationRefused):
            await sky.status(request_id)


@pytest.mark.parametrize(
    "case", ["absent", "unavailable", "malformed", "foreign", "ambiguous"]
)
async def test_exact_request_absence_is_distinct_from_uncertainty(tmp_path, case):
    token = tmp_path / "token"
    token.write_text("a" * 32)
    request_id = "12345678-1234-1234-1234-123456789abc"
    row = {"request_id": request_id, "status": "SUCCEEDED"}
    responses = {
        "absent": httpx.Response(200, json=[]),
        "unavailable": httpx.Response(503),
        "malformed": httpx.Response(200, json={}),
        "foreign": httpx.Response(200, json=[{**row, "request_id": "other"}]),
        "ambiguous": httpx.Response(200, json=[row, row]),
    }

    def transport(request):
        assert request.method == "GET"
        assert request.url.params["request_ids"] == request_id
        assert request.url.params["all_status"] == "true"
        return responses[case]

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        sky = SkyPilot("https://sky.example", token, client)
        if case == "absent":
            assert await sky.status_observation(request_id) is None
        else:
            with pytest.raises(OperationRefused):
                await sky.status_observation(request_id)
        with pytest.raises(OperationRefused):
            await sky.status(request_id)


async def test_gateway_authority_uses_sigv4_projected_run_and_verified_binding(
    tmp_path,
):
    run, workload = tmp_path / "run", tmp_path / "workload"
    run.write_text("signed-run-token")
    workload.write_text("bound-pod-token")
    session = Mock()
    session.get_credentials.return_value = Credentials("test-access", "test-secret")
    request = OperationRequest(action="provision", idempotency_key="approved")
    now = datetime.now(UTC)
    data = dict(
        version=1,
        reservation_state="confirmed",
        max_resource_units=2,
        max_runtime_seconds=300,
        max_cost_micros=1000000,
        operation_id="operation",
        org_id="adp-org",
        workspace_id="workspace",
        job_id="admitted-job",
        holder="invocation#1",
        attempt_id="attempt",
        fence_token=2,
        attempts=1,
        max_attempts=5,
        acquired_at=now.isoformat(),
        expires_at=(now + timedelta(seconds=30)).isoformat(),
        runtime_deadline=(now + timedelta(seconds=300)).isoformat(),
        request_payload=encode_payload(request),
        plan_digest=payload_digest(request),
    )

    def transport(req):
        assert req.headers["Authorization"].startswith("AWS4-HMAC-SHA256 ")
        assert req.headers["X-Adp-Run-Credential"] == "signed-run-token"
        assert req.headers["X-Adp-Workload-Token"] == "bound-pod-token"
        assert json.loads(req.content) == {"operation_id": "operation"}
        return httpx.Response(200, json=data)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        authority = GatewayAuthority(
            endpoint="https://gateway.example",
            region="us-east-1",
            run_credential_file=run,
            workload_token_file=workload,
            session=session,
            client=client,
        )
        verified = await authority.resolve("operation")
        assert verified.grant.principal.subject == "invocation#1"
        assert verified.job_id == "admitted-job"
        data["plan_digest"] = "f" * 64
        with pytest.raises(OperationRefused):
            await authority.resolve("operation")


@pytest.mark.parametrize("foreign", [False, True])
async def test_only_the_admitted_aws_role_can_be_delivered(tmp_path, foreign):
    authority = GatewayAuthority(
        endpoint="https://gateway.example",
        region="us-east-1",
        run_credential_file=tmp_path / "run",
        workload_token_file=tmp_path / "workload",
    )
    authority.credential_request = Mock(
        return_value={
            "credential_id": "approved",
            "provider_account_id": "123456789012",
        }
    )
    role = (
        "arn:aws:iam::"
        + ("999999999999" if foreign else "123456789012")
        + ":role/provider"
    )
    authority.post = AsyncMock(
        return_value={
            "credential_id": "approved",
            "credential_type": "aws_role",
            "value": json.dumps({"role_arn": role}),
        }
    )
    try:
        if foreign:
            with pytest.raises(OperationRefused):
                await authority.delivery_role(object())
        else:
            assert await authority.delivery_role(object()) == {"role_arn": role}
    finally:
        await authority.aclose()


async def test_unbound_transport_is_limited_to_actual_bootstrap_paths(tmp_path):
    run, workload = tmp_path / "unissued-run", tmp_path / "workload"
    workload.write_text("pod-token")
    session = Mock()
    session.get_credentials.return_value = Credentials("test-access", "test-secret")
    seen = []

    def transport(request):
        seen.append(request)
        assert request.headers["Authorization"].startswith("AWS4-HMAC-SHA256 ")
        assert request.headers["X-Adp-Workload-Token"] == "pod-token"
        assert "X-Adp-Run-Credential" not in request.headers
        return httpx.Response(200, json={"body": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        authority = GatewayAuthority(
            endpoint="https://gateway.example",
            region="us-east-1",
            run_credential_file=run,
            workload_token_file=workload,
            session=session,
            client=client,
        )
        assert await authority.post(
            "/internal/v1/controller-execution/task/acquire", {}, bootstrap=True
        ) == {"body": None}
        with pytest.raises(OperationRefused):
            await authority.post(
                "/internal/v1/controller-execution/lease", {}, bootstrap=True
            )
        assert len(seen) == 1 and not run.exists()


@pytest.mark.parametrize(
    "route,read_timeout",
    [
        ("provider-session", 25),
        ("authority", 25),
        ("provider-preflight", 25),
        ("recovery/lifecycle", 25),
        ("task/acquire", 15),
    ],
)
@pytest.mark.parametrize("failure", [None, "refused", "timeout"])
async def test_bounded_authority_responses_and_route_specific_retries(
    tmp_path, monkeypatch, capsys, route, read_timeout, failure
):
    seen = []

    def transport(request):
        seen.append(request)
        assert request.extensions["timeout"] == {
            "connect": 10,
            "read": read_timeout,
            "write": 10,
            "pool": 10,
        }
        if failure == "timeout":
            raise httpx.ReadTimeout("secret-provider-response", request=request)
        return httpx.Response(403 if failure else 200, json={"issued": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(transport), timeout=10
    ) as client:
        authority = GatewayAuthority(
            endpoint="https://gateway.example",
            region="us-east-1",
            run_credential_file=tmp_path / "run",
            workload_token_file=tmp_path / "workload",
            client=client,
        )
        monkeypatch.setattr(authority, "_headers", lambda *args, **kwargs: {})
        if failure:
            with pytest.raises(OperationRefused):
                await authority.post("/internal/v1/controller-execution/" + route, {})
        else:
            assert await authority.post(
                "/internal/v1/controller-execution/" + route, {}
            ) == {"issued": True}
    assert len(seen) == (
        2
        if route in {"authority", "provider-preflight"} and failure == "timeout"
        else 1
    )
    output = capsys.readouterr().err
    assert "secret-provider-response" not in output
    if failure == "timeout":
        assert json.loads(output) == {
            "event": "paid_authority_transport_failed",
            "exception_type": "ReadTimeout",
            "path": "/internal/v1/controller-execution/" + route,
            **(
                {"acquisition_response": {"phase": "request"}}
                if route == "task/acquire"
                else {}
            ),
        }


@pytest.mark.parametrize("route", ["authority", "provider-preflight", "task/heartbeat"])
async def test_authority_read_retries_once_with_fresh_workload_identity(
    tmp_path, route
):
    run, workload = tmp_path / "run", tmp_path / "workload"
    run.write_text("original-run")
    workload.write_text("original-workload")
    session = Mock()
    session.get_credentials.return_value = Credentials("test-access", "test-secret")
    seen = []

    def transport(request):
        seen.append(request)
        if len(seen) == 1:
            run.write_text("rotated-run")
            workload.write_text("rotated-workload")
            raise httpx.ReadTimeout("response lost", request=request)
        assert request.headers["X-Adp-Run-Credential"] == "rotated-run"
        assert request.headers["X-Adp-Workload-Token"] == "rotated-workload"
        return httpx.Response(200, json={"current": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        authority = GatewayAuthority(
            endpoint="https://gateway.example",
            region="us-east-1",
            run_credential_file=run,
            workload_token_file=workload,
            session=session,
            client=client,
        )
        assert await authority.post(
            "/internal/v1/controller-execution/" + route, {"operation_id": "original"}
        ) == {"current": True}
    assert len(seen) == 2 and seen[0].content == seen[1].content


@pytest.mark.parametrize("route", ["authority", "provider-preflight", "task/heartbeat"])
async def test_authority_read_total_deadline_stops_a_hanging_transport(
    tmp_path, monkeypatch, route
):
    import asyncio
    import superplane_executor.authority as module

    real_timeout = asyncio.timeout
    limits = []

    def short_timeout(seconds):
        limits.append(seconds)
        return real_timeout(0.01)

    monkeypatch.setattr(module.asyncio, "timeout", short_timeout)
    calls = []

    async def transport(request):
        calls.append(request)
        await asyncio.Event().wait()

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        authority = GatewayAuthority(
            endpoint="https://gateway.example",
            region="us-east-1",
            run_credential_file=tmp_path / "run",
            workload_token_file=tmp_path / "workload",
            client=client,
        )
        monkeypatch.setattr(authority, "_headers", lambda *args, **kwargs: {})
        with pytest.raises(OperationRefused):
            await authority.post("/internal/v1/controller-execution/" + route, {})
    assert limits == [25] and len(calls) == 1


@pytest.mark.parametrize("route", ["authority", "provider-preflight", "task/heartbeat"])
@pytest.mark.parametrize("status", [502, 503, 504])
async def test_read_proxy_failure_rechecks_with_rotated_identity(
    tmp_path, route, status
):
    run, workload = tmp_path / "run", tmp_path / "workload"
    run.write_text("original-run")
    workload.write_text("original-workload")
    session = Mock()
    session.get_credentials.return_value = Credentials("test-access", "test-secret")
    seen = []

    def transport(request):
        seen.append(request)
        if len(seen) == 1:
            run.write_text("rotated-run")
            workload.write_text("rotated-workload")
            return httpx.Response(status, text="upstream temporarily unavailable")
        assert request.headers["X-Adp-Run-Credential"] == "rotated-run"
        assert request.headers["X-Adp-Workload-Token"] == "rotated-workload"
        return httpx.Response(200, json={"current": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        authority = GatewayAuthority(
            endpoint="https://gateway.example",
            region="us-east-1",
            run_credential_file=run,
            workload_token_file=workload,
            session=session,
            client=client,
        )
        assert await authority.post(
            "/internal/v1/controller-execution/" + route,
            {"operation_id": "original"},
        ) == {"current": True}
    assert len(seen) == 2 and seen[0].content == seen[1].content


@pytest.mark.parametrize(
    "route,first,second,expected_calls",
    [
        ("authority", 502, 502, 2),
        ("provider-preflight", 503, 403, 2),
        ("authority", 403, 200, 1),
        ("authority", 429, 200, 1),
        ("provider-session", 502, 200, 1),
        ("lease", 503, 200, 1),
        ("renew", 504, 200, 1),
        ("recovery/lifecycle", 502, 200, 1),
    ],
)
async def test_proxy_retry_is_bounded_and_never_replays_mutations(
    tmp_path, monkeypatch, capsys, route, first, second, expected_calls
):
    seen = []

    def transport(request):
        seen.append(request)
        return httpx.Response(
            first if len(seen) == 1 else second, text="private-response-not-for-logs"
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        authority = GatewayAuthority(
            endpoint="https://gateway.example",
            region="us-east-1",
            run_credential_file=tmp_path / "run",
            workload_token_file=tmp_path / "workload",
            client=client,
        )
        monkeypatch.setattr(authority, "_headers", lambda *args, **kwargs: {})
        with pytest.raises(OperationRefused):
            await authority.post("/internal/v1/controller-execution/" + route, {})
    assert len(seen) == expected_calls
    output = capsys.readouterr().err
    assert "private-response-not-for-logs" not in output
    event = json.loads(output)
    assert event["path"] == "/internal/v1/controller-execution/" + route
    assert event["status_code"] == (first if expected_calls == 1 else second)


async def test_heartbeat_survives_one_connect_error(tmp_path):
    """Pinned reproduction of the 2026-11-16 production incident: a transient
    ConnectError on /task/heartbeat (a fresh connection per call, since the
    client disables keepalive) used to be fatal immediately, permanently
    losing an already-bound, otherwise-healthy execution for the rest of its
    grant -- this domain has no other path to reclaim it. Heartbeat only
    renews a liveness timestamp server-side, so replaying it is as safe as
    the authority/provider-preflight reads it now shares retry behavior
    with."""
    run, workload = tmp_path / "run", tmp_path / "workload"
    run.write_text("a" * 32)
    workload.write_text("b" * 32)
    session = Mock()
    session.get_credentials.return_value = Credentials("test-access", "test-secret")
    seen = []

    def transport(request):
        seen.append(request)
        if len(seen) == 1:
            raise httpx.ConnectError("connection reset", request=request)
        return httpx.Response(200, json={"accepted": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        authority = GatewayAuthority(
            endpoint="https://gateway.example",
            region="us-east-1",
            run_credential_file=run,
            workload_token_file=workload,
            session=session,
            client=client,
        )
        assert await authority.post(
            "/internal/v1/controller-execution/task/heartbeat", {}
        ) == {"accepted": True}
    assert len(seen) == 2


async def test_heartbeat_still_fails_after_two_connect_errors(tmp_path):
    run, workload = tmp_path / "run", tmp_path / "workload"
    run.write_text("a" * 32)
    workload.write_text("b" * 32)
    session = Mock()
    session.get_credentials.return_value = Credentials("test-access", "test-secret")
    seen = []

    def transport(request):
        seen.append(request)
        raise httpx.ConnectError("connection reset", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        authority = GatewayAuthority(
            endpoint="https://gateway.example",
            region="us-east-1",
            run_credential_file=run,
            workload_token_file=workload,
            session=session,
            client=client,
        )
        with pytest.raises(OperationRefused):
            await authority.post("/internal/v1/controller-execution/task/heartbeat", {})
    assert len(seen) == 2


async def test_proxy_retry_delay_stays_inside_total_authority_deadline(
    tmp_path, monkeypatch
):
    import asyncio
    import superplane_executor.authority as module

    real_timeout = asyncio.timeout
    limits, calls = [], []

    def short_timeout(seconds):
        limits.append(seconds)
        return real_timeout(0.01)

    monkeypatch.setattr(module.asyncio, "timeout", short_timeout)

    def transport(request):
        calls.append(request)
        return httpx.Response(502)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        authority = GatewayAuthority(
            endpoint="https://gateway.example",
            region="us-east-1",
            run_credential_file=tmp_path / "run",
            workload_token_file=tmp_path / "workload",
            client=client,
        )
        monkeypatch.setattr(authority, "_headers", lambda *args, **kwargs: {})
        with pytest.raises(OperationRefused):
            await authority.post("/internal/v1/controller-execution/authority", {})
    assert limits == [25] and len(calls) == 1


@pytest.mark.parametrize(
    "body", [[], [{"status": "WAITING"}], [{"status": "SUCCEEDED"}], {}, None]
)
async def test_lost_handle_absence_requires_empty_complete_exact_cluster_history(
    tmp_path, body
):
    token = tmp_path / "token"
    token.write_text("a" * 32)
    cluster = "sp-" + "a" * 31

    def transport(request):
        assert request.method == "GET" and request.url.path == "/api/status"
        assert dict(request.url.params) == {
            "cluster_name": cluster,
            "all_status": "true",
        }
        return httpx.Response(200, json=body)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        sky = SkyPilot("https://sky.example", token, client)
        if body == []:
            assert await sky.cluster_requests_absent(cluster)
        else:
            with pytest.raises(OperationRefused):
                await sky.cluster_requests_absent(cluster)
