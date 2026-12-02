"""Real HTTP framing failures remain single acquisitions and redact secrets."""

import asyncio
import json

import httpx
import pytest
from harness_jobs.identity import OperationRefused
from superplane_executor.acquisition_diagnostics import AcquisitionDiagnostics
from superplane_executor.authority import GatewayAuthority


class ShortReadTransport(httpx.AsyncHTTPTransport):
    async def handle_async_request(self, request):
        request.extensions["timeout"]["read"] = 0.05
        return await super().handle_async_request(request)


@pytest.mark.parametrize("framing", ["complete", "headers_missing", "short", "chunked"])
@pytest.mark.parametrize("endpoint", ["task/acquire", "bootstrap"])
async def test_real_http_failure_identifies_received_headers_without_replaying(
    tmp_path, monkeypatch, capsys, framing, endpoint
):
    calls, handlers = [], set()
    release = asyncio.Event()

    async def serve(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            calls.append(await reader.readuntil(b"\r\n\r\n"))
            if framing != "headers_missing":
                frame = (
                    b"Transfer-Encoding: chunked\r\n"
                    if framing == "chunked"
                    else b"Content-Length: "
                    + (b"14" if framing == "short" else b"13")
                    + b"\r\n"
                )
                writer.write(
                    b"HTTP/1.1 200 private-reason\r\n"
                    + frame
                    + b"Connection: keep-alive\r\n"
                    + b"Set-Cookie: private-cookie\r\n"
                    + b"X-Amzn-RequestId: bd18067f-a386-453d-9c87-5268e2664c8d\r\n\r\n"
                    + (b"d\r\n" if framing == "chunked" else b"")
                    + b'{"body":null}'
                    + (b"\r\n" if framing == "chunked" else b"")
                )
                await writer.drain()
            # Preserve keep-alive while the client consumes or times out.
            await release.wait()
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        async with httpx.AsyncClient(transport=ShortReadTransport()) as client:
            authority = GatewayAuthority(
                endpoint="https://gateway.example",
                region="us-east-1",
                run_credential_file=tmp_path / "run",
                workload_token_file=tmp_path / "workload",
                client=client,
            )
            # Only the test replaces the validated production HTTPS endpoint.
            authority.endpoint = "http://127.0.0.1:" + str(
                server.sockets[0].getsockname()[1]
            )
            monkeypatch.setattr(
                authority,
                "_headers",
                lambda *args, **kwargs: {"X-Adp-Workload-Token": "private-token"},
            )
            if framing == "complete":
                assert await authority.post(
                    "/internal/v1/controller-execution/" + endpoint,
                    {},
                    bootstrap=True,
                ) == {"body": None}
            else:
                with pytest.raises(OperationRefused):
                    await authority.post(
                        "/internal/v1/controller-execution/" + endpoint,
                        {},
                        bootstrap=True,
                    )
    finally:
        release.set()
        server.close()
        await server.wait_closed()
        await asyncio.gather(*handlers)

    assert len(calls) == 1 and not (tmp_path / "run").exists()
    output = capsys.readouterr().err
    assert "private-" not in output
    assert "body" not in output.replace("response_body", "")
    if framing == "complete":
        assert not output
    else:
        report = json.loads(output)
        assert report["exception_type"] == "ReadTimeout"
        response = report[
            "acquisition_response"
            if endpoint == "task/acquire"
            else "bootstrap_response"
        ]
        if framing == "headers_missing":
            assert response == {"phase": "request"}
        else:
            assert response["phase"] == "response_body"
            assert response["status_code"] == 200
            assert response["content_length_bytes"] == (
                14 if framing == "short" else None
            )
            assert response["transfer_encoding"] == (
                "chunked" if framing == "chunked" else "absent"
            )
            assert response["connection"] == "keep-alive"
            assert response["api_gateway_request_id"] == (
                "bd18067f-a386-453d-9c87-5268e2664c8d"
            )


async def test_arbitrary_header_and_trace_values_are_never_retained():
    diagnostics = AcquisitionDiagnostics()
    await diagnostics.trace(
        "http11.send_request_headers.started", {"secret": "private"}
    )
    await diagnostics.trace(
        "http11.receive_response_headers.complete",
        {
            "return_value": (
                b"HTTP/1.1",
                200,
                b"private-reason",
                [
                    (b"content-length", b"private-length"),
                    (b"transfer-encoding", b"private-transfer"),
                    (b"content-encoding", b"private-encoding"),
                    (b"connection", b"private-connection"),
                    (b"x-amzn-requestid", b"private-request-id"),
                    (b"set-cookie", b"private-cookie"),
                ],
            )
        },
    )
    assert "private" not in json.dumps(diagnostics.summary)
    assert diagnostics.summary["content_length_present"]
    assert diagnostics.summary["content_length_bytes"] is None
    assert diagnostics.summary["transfer_encoding"] == "other"
    assert diagnostics.summary["content_encoding"] == "other"
    assert diagnostics.summary["connection"] == "other"
    assert diagnostics.summary["api_gateway_request_id"] is None


async def test_bootstrap_does_not_reuse_acquisition_connection(tmp_path, monkeypatch):
    """A completed response on a stalled keep-alive socket cannot strand issuance."""
    requests, handlers = [], set()

    async def serve(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(line.split(b":", 1)[1])
                for line in header.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            payload = await reader.readexactly(length)
            requests.append((header.split(b"\r\n")[0], json.loads(payload)))
            response = b'{"accepted":true}'
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: "
                + str(len(response)).encode()
                + b"\r\nConnection: keep-alive\r\n\r\n"
                + response
            )
            await writer.drain()
            # This connection cannot serve another request. Closing it must
            # cause bootstrap to establish a new connection, never replay it.
            await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    authority = GatewayAuthority(
        endpoint="https://gateway.example",
        region="us-east-1",
        run_credential_file=tmp_path / "run",
        workload_token_file=tmp_path / "workload",
    )
    authority.endpoint = "http://127.0.0.1:" + str(server.sockets[0].getsockname()[1])
    authority.client.timeout = httpx.Timeout(0.2)
    monkeypatch.setattr(authority, "_headers", lambda *a, **k: {})
    try:
        for endpoint, payload in [
            ("task/acquire", {}),
            ("bootstrap", {"invocation_id": "test", "envelope_digest": "a" * 64}),
        ]:
            assert await authority.post(
                "/internal/v1/controller-execution/" + endpoint,
                payload,
                bootstrap=True,
            ) == {"accepted": True}
    finally:
        await authority.aclose()
        server.close()
        await server.wait_closed()
        await asyncio.gather(*handlers)
    assert len(requests) == 2
    assert requests[0][0].startswith(
        b"POST /internal/v1/controller-execution/task/acquire "
    )
    assert requests[1][0].startswith(
        b"POST /internal/v1/controller-execution/bootstrap "
    )
    assert requests[1][1]["envelope_digest"] == "a" * 64
    assert not (tmp_path / "run").exists()
