"""Exercise real Kubernetes clients with only the HTTP transport replaced."""

import asyncio
import base64
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import json
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qsl, urlsplit

from kubernetes import client
import pytest
from urllib3 import HTTPResponse

from harness_jobs.identity import OperationRefused, ResolvedPrincipal
from harness_jobs.leases import ExecutionLease
from harness_jobs.recovery_grant import RecoveryGrant
from superplane_bootstrap.errors import BootstrapRefused
from superplane_bootstrap.kube_grants import KubeGrants
from superplane_bootstrap.target import VerifiedTarget
from app.services import management_nodes as nodes
from app.services import management_registration as registration
from app.services.capacity_submission import complete_submission


NODE = "/api/v1/nodes/mi-" + "1" * 17
CSR = "/apis/certificates.k8s.io/v1/certificatesigningrequests"


@pytest.fixture
def transport(monkeypatch, tmp_path):
    events = []
    ca = tmp_path / "cluster-ca.pem"
    ca.write_bytes(b"fixture pinned CA")
    config = client.Configuration()
    config.host = "https://management.example"
    config.ssl_ca_cert = str(ca)
    config.verify_ssl = True
    config.proxy = None
    config.api_key_prefix["authorization"] = "Bearer"
    config.api_key["authorization"] = "seed"
    api = client.ApiClient(config)
    target = VerifiedTarget(
        org_id="org",
        workspace_id="workspace",
        account_id="123456789012",
        region="us-east-1",
        cluster_name="platform",
        cluster_arn="arn:aws:eks:us-east-1:123456789012:cluster/platform",
        endpoint=config.host,
        certificate_authority_data=base64.b64encode(ca.read_bytes()).decode(),
        principal_arn="arn:aws:iam::123456789012:role/issuer",
        cluster_ownership="adopted",
    )
    grants = KubeGrants(SimpleNamespace(client=api), target)
    expires = datetime.now(UTC) + timedelta(minutes=2)
    context = SimpleNamespace(
        target={
            "cluster_id": "cluster",
            "endpoint": config.host,
            "platform_eligible": True,
            "membership_credential": {},
        },
        db=object(),
        intent=SimpleNamespace(org_id="org", workspace_id="workspace"),
        operation=SimpleNamespace(
            grant=SimpleNamespace(
                lease=SimpleNamespace(expires_at=expires, runtime_deadline=expires)
            )
        ),
    )
    context.verify = AsyncMock(side_effect=lambda **_: events.append("native"))
    authority = SimpleNamespace(document={"target": {"endpoint": config.host}})
    monkeypatch.setattr(
        registration, "configuration", lambda _: ({}, {"cluster_id": "cluster"})
    )
    monkeypatch.setattr(
        registration, "installed", AsyncMock(return_value=(None, authority))
    )
    state = SimpleNamespace(
        api=api,
        config=config,
        context=context,
        events=events,
        calls=[],
        status=200,
        response={"kind": "Node", "metadata": {"name": "original"}},
        setup=None,
        refresh=None,
        thread_done=Event(),
        setups=0,
        authority=authority,
    )

    @contextmanager
    def management_clients(config_arg, authority_arg, workspace, verify):
        assert authority_arg is authority and workspace == "workspace"
        state.setups += 1
        try:
            # Same read-only setup callback fan-out that caused ~150s of
            # repeated full gateway admission in the real operation.
            for _ in range(35):
                verify()
            if state.setup:
                state.setup()
            verify()

            def refresh(selected):
                verify()
                events.append("refresh")
                if state.refresh:
                    state.refresh()
                selected.api_key["authorization"] = "refreshed"
                verify()

            api.configuration.refresh_api_key_hook = refresh
            yield grants, None
        finally:
            state.thread_done.set()

    monkeypatch.setattr(registration, "management_clients", management_clients)

    def http(method, url, **kwargs):
        events.append("http")
        state.calls.append((method, url, kwargs))
        return HTTPResponse(
            body=json.dumps(state.response).encode(),
            status=state.status,
            headers={"content-type": "application/json"},
            preload_content=False,
        )

    monkeypatch.setattr(api.rest_client.pool_manager, "request", http)
    yield state
    if cached := getattr(context, "_management_node_transport", None):
        cached.close()
    api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path,body,content_type",
    [
        ("GET", NODE, None, None),
        (
            "PATCH",
            NODE,
            [{"op": "test", "path": "/metadata/uid", "value": "original"}],
            "application/json-patch+json",
        ),
        ("DELETE", NODE, {"preconditions": {"uid": "original"}}, None),
        ("GET", CSR + "?limit=129", None, None),
        ("GET", CSR + "/csr-original", None, None),
        (
            "PUT",
            CSR + "/csr-original/approval",
            {"status": {"conditions": [{"type": "Approved"}]}},
            None,
        ),
        ("GET", "/apis/cilium.io/v2/ciliumnodes/mi-" + "1" * 17, None, None),
    ],
)
async def test_real_sdk_auth_serialization_and_native_wire_boundary(
    transport, method, path, body, content_type
):
    result = await nodes.request(
        transport.context, method, path, body=body, content_type=content_type
    )
    assert result.status_code == 200 and result.json() == transport.response
    assert transport.events == ["refresh", "native", "http"]
    assert transport.context.verify.await_count == 1
    called_method, url, kwargs = transport.calls[0]
    requested, actual = urlsplit(path), urlsplit(url)
    assert called_method == method
    assert actual.scheme == "https" and actual.netloc == "management.example"
    assert actual.path == requested.path
    # The legacy SDK passes query fields to urllib3; 37 serializes them in URL.
    assert parse_qsl(actual.query) + list(kwargs.get("fields") or []) == parse_qsl(
        requested.query
    )
    assert kwargs["headers"]["authorization"] == "Bearer refreshed"
    assert kwargs["headers"]["Content-Type"] == (content_type or "application/json")
    if body is not None:
        assert json.loads(kwargs["body"]) == body
    assert transport.config.verify_ssl and transport.config.ssl_ca_cert


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 403])
async def test_real_sdk_404_and_refusal(transport, status):
    transport.status = status
    transport.response = {"kind": "Status", "message": "private-provider-detail"}
    if status == 404:
        result = await nodes.request(transport.context, "GET", NODE)
        assert result.status_code == 404
    else:
        with pytest.raises(
            OperationRefused, match="management Node request refused"
        ) as error:
            await nodes.request(transport.context, "GET", NODE)
        assert "private-provider-detail" not in str(error.value)
    assert len(transport.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["revoked", "expired", "tls"])
async def test_setup_or_auth_change_prevents_requested_wire_call(
    transport, monkeypatch, fault
):
    if fault == "revoked":
        revoked = False

        def revoke():
            nonlocal revoked
            revoked = True

        async def native(**_):
            transport.events.append("native")
            if revoked:
                raise OperationRefused("native approval revoked")

        transport.refresh = revoke
        transport.context.verify.side_effect = native
    elif fault == "expired":
        # Advance only the adapter clock during authentication. Even a later
        # lease extension cannot extend the captured in-flight deadline.
        deadline = transport.context.operation.grant.lease.expires_at

        def expire():
            transport.context.operation.grant.lease.expires_at = deadline + timedelta(
                hours=1
            )
            monkeypatch.setattr(
                nodes,
                "datetime",
                SimpleNamespace(now=lambda _: deadline + timedelta(seconds=1)),
            )

        transport.refresh = expire
    else:
        transport.refresh = lambda: setattr(transport.config, "verify_ssl", False)
    with pytest.raises((OperationRefused, BootstrapRefused)):
        await nodes.request(transport.context, "PATCH", NODE, body=[])
    assert transport.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("protected_cleanup", [False, True])
async def test_only_actual_request_cancellation_stops_the_thread(
    transport, protected_cleanup
):
    started, release = asyncio.Event(), Event()
    loop = asyncio.get_running_loop()

    def blocked_setup():
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)

    transport.setup = blocked_setup

    async def submit():
        return await nodes.request(
            transport.context,
            "DELETE",
            NODE,
            body={"preconditions": {"uid": "original"}},
        )

    coroutine = (
        complete_submission(
            submit, deadline=transport.context.operation.grant.lease.expires_at
        )
        if protected_cleanup
        else submit()
    )
    task = asyncio.create_task(coroutine)
    await started.wait()
    task.cancel()
    if not protected_cleanup:
        with pytest.raises(asyncio.CancelledError):
            await task
    release.set()
    if protected_cleanup:
        with pytest.raises(asyncio.CancelledError):
            await task
    await nodes.close(transport.context)
    assert await asyncio.to_thread(transport.thread_done.wait, 5)
    assert len(transport.calls) == int(protected_cleanup)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "PUT"])
@pytest.mark.parametrize("closed_during_refresh", [False, True])
async def test_terminal_node_reads_survive_but_csr_writes_stop(
    transport, method, closed_during_refresh
):
    terminal = not closed_during_refresh

    async def verify(*, require_active=False):
        transport.events.append("native")
        if require_active and terminal:
            raise OperationRefused("original execution is terminal")

    def close():
        nonlocal terminal
        terminal = True

    transport.context.verify = AsyncMock(side_effect=verify)
    if closed_during_refresh:
        transport.refresh = close
    if method == "GET":
        transport.status = 404
        result = await nodes.request(transport.context, "GET", NODE)
        assert result.status_code == 404 and len(transport.calls) == 1
    else:
        with pytest.raises(OperationRefused, match="original execution is terminal"):
            await nodes.request(
                transport.context, "PUT", CSR + "/csr-original/approval", body={}
            )
        assert transport.calls == []


@pytest.mark.asyncio
async def test_one_request_reuses_setup_but_rechecks_each_wire_call(transport):
    await nodes.request(transport.context, "GET", NODE)
    await nodes.request(transport.context, "PATCH", NODE, body=[])
    assert transport.setups == 1
    assert transport.context.verify.await_count == 2
    assert transport.events == ["refresh", "native", "http"] * 2
    assert not transport.thread_done.is_set()
    await nodes.close(transport.context)
    assert transport.thread_done.is_set()
    with pytest.raises(OperationRefused):
        await nodes.request(transport.context, "GET", NODE)
    assert len(transport.calls) == 2


@pytest.mark.asyncio
async def test_reused_transport_refuses_changed_installed_authority(transport):
    await nodes.request(transport.context, "GET", NODE)
    transport.authority.document["revision"] = "changed"
    with pytest.raises(OperationRefused):
        await nodes.request(transport.context, "PATCH", NODE, body=[])
    assert transport.setups == 1 and len(transport.calls) == 1


@pytest.mark.asyncio
async def test_reused_transport_does_not_reuse_a_previous_authorization(transport):
    await nodes.request(transport.context, "GET", NODE)
    transport.context.verify.side_effect = OperationRefused("native approval revoked")
    with pytest.raises(OperationRefused, match="native approval revoked"):
        await nodes.request(transport.context, "PATCH", NODE, body=[])
    assert transport.setups == 1
    assert len(transport.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["read", "patch", "delete", "revoked", "expired"])
async def test_recovery_reads_use_live_claim_after_original_deadline(
    transport, monkeypatch, case
):
    now = datetime.now(UTC)
    original_deadline = now - timedelta(days=1)
    lease = ExecutionLease(
        operation_id="original-operation",
        org_id="org",
        workspace_id="workspace",
        holder="recovery-holder",
        fence_token=2,
        attempt_id="recovery-attempt",
        expires_at=now + timedelta(minutes=2),
        acquired_at=now,
        runtime_deadline=original_deadline,
        attempts=1,
    )
    transport.context.operation.grant = RecoveryGrant(
        ResolvedPrincipal(
            "org", "workspace", "owner", frozenset({"workspace:recover"})
        ),
        lease,
    )
    transport.context.operation.request = SimpleNamespace(
        action="provision",
        parameters={
            "registered_deadline_utc": original_deadline.strftime("%Y-%m-%dT%H:%M:%SZ")
        },
    )
    if case == "revoked":
        def revoke():
            transport.context.verify.side_effect = OperationRefused("claim revoked")

        transport.refresh = revoke
    elif case == "expired":
        def expire():
            monkeypatch.setattr(
                nodes,
                "datetime",
                SimpleNamespace(now=lambda _: lease.expires_at + timedelta(seconds=1)),
            )

        transport.refresh = expire
    method = {"patch": "PATCH", "delete": "DELETE"}.get(case, "GET")
    if case == "read":
        result = await nodes.request(transport.context, method, NODE)
        assert result.status_code == 200
        assert transport.events == ["refresh", "native", "http"]
        transport.context.verify.assert_awaited_once_with(require_active=False)
    else:
        with pytest.raises(OperationRefused):
            await nodes.request(transport.context, method, NODE)
        assert transport.calls == []
