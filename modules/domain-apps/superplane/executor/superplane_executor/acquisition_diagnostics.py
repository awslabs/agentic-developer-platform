"""Credential-free framing evidence for a failed, single task acquisition."""

import re


class AcquisitionDiagnostics:
    def __init__(self):
        self.summary = {"phase": "request"}

    async def trace(self, event, info):
        # HTTPX uses HTTP/1.1 for this client. Do not retain arbitrary trace
        # objects: they include signed requests, token headers and exceptions.
        if event == "http11.receive_response_headers.complete":
            _, status, _, raw_headers = info["return_value"]
            headers = {}
            for name, value in raw_headers:
                headers.setdefault(name.lower(), []).append(value.lower())

            def category(name, allowed):
                values = headers.get(name, [])
                if not values:
                    return "absent"
                if len(values) == 1 and values[0] in allowed:
                    return values[0].decode("ascii")
                return "other"

            lengths = headers.get(b"content-length", [])
            length = (
                int(lengths[0])
                if len(lengths) == 1 and re.fullmatch(rb"[0-9]{1,18}", lengths[0])
                else None
            )
            request_ids = headers.get(b"x-amzn-requestid", [])
            request_id = (
                request_ids[0].decode("ascii")
                if len(request_ids) == 1
                and re.fullmatch(
                    rb"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}",
                    request_ids[0],
                )
                else None
            )
            self.summary.update(
                phase="response_headers",
                status_code=status,
                content_length_present=bool(lengths),
                content_length_bytes=length,
                transfer_encoding=category(b"transfer-encoding", {b"chunked"}),
                content_encoding=category(
                    b"content-encoding", {b"identity", b"gzip", b"deflate", b"br"}
                ),
                connection=category(b"connection", {b"close", b"keep-alive"}),
                api_gateway_request_id=request_id,
            )
        elif event == "http11.receive_response_body.started":
            self.summary["phase"] = "response_body"
        elif event == "http11.receive_response_body.complete":
            self.summary["phase"] = "response_complete"
