"""Forward only gateway-authorized calls using the façade's IAM identity."""

import asyncio
import base64
import hashlib
import json
import os
import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import boto3
import httpx
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from tools_facade.encoding import canonical


def signed_headers(url, body, service, region, extra_headers=None):
    credentials = boto3.Session().get_credentials()
    if credentials is None:
        raise RuntimeError("Tools façade IAM credentials unavailable")
    request = AWSRequest(method="POST", url=url, data=body, headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream", **(extra_headers or {}),
    })
    SigV4Auth(credentials.get_frozen_credentials(), service, region).add_auth(request)
    return dict(request.headers)


TOOL_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,63}___[a-z][a-z0-9_]{0,63}$"


class ToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool: str = Field(pattern=TOOL_NAME_PATTERN)
    arguments: dict = Field(default_factory=dict)
    execution_id: UUID | None = None
    request_id: UUID


class Principal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    team_id: str = Field(min_length=1)
    root_human_id: str = Field(min_length=1)


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: str = Field(pattern=r"^1\.0$")
    allowed: bool
    principal: Principal
    receipt_id: str = Field(min_length=1)
    run_id: str | None = None
    workload_id: str | None = None
    run_expires_at: int | None = None


class ToolDescription(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=TOOL_NAME_PATTERN)
    description: str
    input_schema: dict = Field(alias="inputSchema")


class ToolListing(Decision):
    tools: list[ToolDescription]


class GatewayAuthorizer:
    async def list_tools(self, headers):
        return await self._request({"schema_version": "1.0", "action": "list"}, headers)

    async def authorize(self, tool, arguments, headers):
        return await self._request({"schema_version": "1.0", "tool": tool, "arguments": arguments}, headers)

    async def recover(self, tool, headers):
        return await self._request({"schema_version": "1.0", "action": "recover", "tool": tool}, headers)

    async def close(self, tool, headers):
        return await self._request({"schema_version": "1.0", "action": "close", "tool": tool}, headers)

    async def _request(self, payload, headers):
        url = os.environ["ADP_TOOLS_INTERNAL_AUTH_URL"]
        body = canonical(payload)
        proofs = {}
        for name in ("x-adp-run-credential", "x-adp-workload-token"):
            if headers.get(name):
                proofs[name] = headers[name]
        if headers.get("authorization"):
            proofs["x-adp-user-authorization"] = headers["authorization"]
        signed = signed_headers(url, body, "execute-api", os.environ["AWS_REGION"], proofs)
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=10) as client:
            response = await client.post(url, content=body, headers=signed)
        if response.status_code in (401, 403, 404):
            raise HTTPException(403, "tool authority refused")
        if response.status_code == 429:
            try:
                reason = response.json().get("detail")
            except (ValueError, AttributeError):
                reason = None
            if reason not in ("tool_rate_limit_exceeded", "tool_budget_exceeded"):
                reason = "tool_limit_exceeded"
            retry_after = response.headers.get("retry-after", "")
            valid_retry = retry_after.isascii() and retry_after.isdecimal() and len(retry_after) <= 5
            if not valid_retry or not (0 < int(retry_after) <= 86400):
                retry_after = "1"
            raise HTTPException(429, reason, headers={"Retry-After": retry_after})
        response.raise_for_status()
        return response.json()


class AgentCoreClient:
    async def invoke(self, tool, arguments, decision):
        endpoint = os.environ["ADP_TOOLS_AGENTCORE_URL"]
        region = os.environ["AWS_REGION"]
        parsed = urlsplit(endpoint)
        if (parsed.scheme != "https" or not parsed.hostname or
                not parsed.hostname.endswith(f".gateway.bedrock-agentcore.{region}.amazonaws.com") or
                parsed.path != "/mcp" or parsed.username or parsed.password or parsed.query or parsed.fragment or
                parsed.port not in (None, 443)):
            raise RuntimeError("Invalid AgentCore gateway URL")
        packet = {"jsonrpc": "2.0", "id": str(uuid4()), "method": "tools/call",
                  "params": {"name": tool, "arguments": arguments}}
        body = canonical(packet)
        now = int(time.time())
        claims = {
            "caller_role_arn": os.environ["ADP_TOOLS_FACADE_ROLE_ARN"],
            "principal": decision.principal.model_dump(exclude={"root_human_id"}),
            "root_human_id": decision.principal.root_human_id,
            "receipt_id": decision.receipt_id,
            "method": "tools/call", "tool": tool,
            "arguments_sha256": hashlib.sha256(canonical(arguments)).hexdigest(),
            "issued_at": now, "expires_at": now + 30,
        }
        signature = await asyncio.to_thread(
            boto3.client("kms", region_name=region).sign,
            KeyId=os.environ["ADP_TOOLS_ASSERTION_KEY_ARN"], Message=canonical(claims),
            MessageType="RAW", SigningAlgorithm="RSASSA_PSS_SHA_256",
        )
        envelope = {
            "claims": claims,
            "signature": base64.urlsafe_b64encode(signature["Signature"]).decode().rstrip("="),
        }
        headers = signed_headers(endpoint, body, "bedrock-agentcore", region)
        headers["x-adp-assertion"] = base64.urlsafe_b64encode(canonical(envelope)).decode().rstrip("=")
        headers["x-adp-tenant"] = decision.principal.tenant_id
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=30) as client:
            response = await client.post(endpoint, content=body, headers=headers)
        response.raise_for_status()
        if len(response.content) > 262144:
            raise ValueError("Oversized AgentCore response")
        if response.headers.get("content-type", "").split(";", 1)[0] == "text/event-stream":
            events = [
                json.loads("\n".join(line[5:].lstrip() for line in event.splitlines() if line.startswith("data:")))
                for event in response.text.replace("\r\n", "\n").split("\n\n")
                if any(line.startswith("data:") for line in event.splitlines())
            ]
            if len(events) != 1:
                raise ValueError("Unexpected AgentCore event stream")
            result = events[0]
        else:
            result = response.json()
        if result.get("jsonrpc") != "2.0" or result.get("id") != packet["id"]:
            raise ValueError("Invalid AgentCore response")
        return result


def create_app(*, gateway=None, agentcore=None):
    from tools_facade.executions import ExecutionStore

    app = FastAPI()
    authorizer = gateway or GatewayAuthorizer()
    provider = agentcore or AgentCoreClient()
    executions = ExecutionStore()

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    def require_identity(request):
        bearer = request.headers.getlist("authorization")
        bound = bool(request.headers.get("x-adp-run-credential") and request.headers.get("x-adp-workload-token"))
        if bearer:
            if (len(bearer) != 1 or request.headers.get("x-adp-run-credential")
                    or request.headers.get("x-adp-workload-token")):
                raise HTTPException(403, "ambiguous tool identity")
            scheme, separator, token = bearer[0].partition(" ")
            if scheme.lower() != "bearer" or not separator or not token or len(token) > 8192 or any(
                character.isspace() for character in token
            ):
                raise HTTPException(403, "bearer required")
        elif not bound:
            raise HTTPException(403, "verified run binding required")

    @app.get("/api/agent/tools")
    @app.get("/agent/tools")
    async def list_tools(request: Request):
        require_identity(request)
        try:
            listing = ToolListing.model_validate(await authorizer.list_tools(request.headers))
        except HTTPException:
            raise
        except (httpx.HTTPError, ValidationError, ValueError, KeyError) as exc:
            raise HTTPException(503, "tool authority unavailable") from exc
        if not listing.allowed or listing.principal.user_id != listing.principal.root_human_id:
            raise HTTPException(403, "tool authority refused")
        return {"tools": [tool.model_dump(by_alias=True) for tool in listing.tools], "receipt_id": listing.receipt_id,
                "root_human_id": listing.principal.root_human_id}

    @app.post("/api/agent/tools/call")
    @app.post("/api/tools/{tool}")
    @app.post("/agent/tools/call")
    @app.post("/tools/{tool}")
    async def call(body: ToolCall, request: Request, tool: str | None = None):
        if tool is not None and tool != body.tool:
            raise HTTPException(400, "tool mismatch")
        require_identity(request)
        try:
            decision = Decision.model_validate(await authorizer.authorize(body.tool, body.arguments, request.headers))
        except HTTPException:
            raise
        except (httpx.HTTPError, ValidationError, ValueError, KeyError) as exc:
            raise HTTPException(503, "tool authority unavailable") from exc
        if not decision.allowed or decision.principal.user_id != decision.principal.root_human_id:
            raise HTTPException(403, "tool authority refused")
        if request.headers.get("x-adp-run-credential") and not (
            decision.run_id and decision.workload_id and decision.run_expires_at
        ):
            raise HTTPException(503, "tool authority unavailable")
        operation_key, operation, created = await asyncio.to_thread(
            executions.claim, body.execution_id, body.request_id, body.tool, body.arguments, decision,
        )
        if not created:
            receipt = executions.receipt(operation)
            return JSONResponse(status_code=200 if receipt["status"] == "confirmed" else 202, content=receipt)
        await asyncio.to_thread(executions.dispatched, operation_key)
        operation["status"] = {"S": "unknown"}
        try:
            result = await provider.invoke(body.tool, body.arguments, decision)
        except (httpx.HTTPError, ValueError, KeyError, RuntimeError):
            return JSONResponse(status_code=202, content=executions.receipt(operation))
        try:
            confirmed = await asyncio.to_thread(executions.confirmed, operation_key, result)
        except HTTPException:
            return JSONResponse(status_code=202, content=executions.receipt(operation))
        return executions.receipt(confirmed)

    async def recover(request, tool):
        require_identity(request)
        try:
            decision = Decision.model_validate(await authorizer.recover(tool, request.headers))
        except HTTPException:
            raise
        except (httpx.HTTPError, ValidationError, ValueError, KeyError) as exc:
            raise HTTPException(503, "tool authority unavailable") from exc
        if not decision.allowed or decision.principal.user_id != decision.principal.root_human_id:
            raise HTTPException(403, "tool authority refused")
        if request.headers.get("x-adp-run-credential") and not (
            decision.run_id and decision.workload_id and decision.run_expires_at
        ):
            raise HTTPException(503, "tool authority unavailable")
        return decision

    @app.post("/api/agent/tools/executions/{execution_id}/close")
    @app.post("/agent/tools/executions/{execution_id}/close")
    async def execution_close(execution_id: UUID, request: Request,
                              tool: str = Query(pattern=TOOL_NAME_PATTERN)):
        require_identity(request)
        try:
            decision = Decision.model_validate(await authorizer.close(tool, request.headers))
        except HTTPException:
            raise
        except (httpx.HTTPError, ValidationError, ValueError, KeyError) as exc:
            raise HTTPException(503, "tool authority unavailable") from exc
        if not decision.allowed or decision.principal.user_id != decision.principal.root_human_id:
            raise HTTPException(403, "tool authority refused")
        if request.headers.get("x-adp-run-credential") and not (
            decision.run_id and decision.workload_id and decision.run_expires_at
        ):
            raise HTTPException(503, "tool authority unavailable")
        receipt = await asyncio.to_thread(executions.close, execution_id, tool, decision)
        return JSONResponse(status_code=202, content=receipt)

    @app.get("/api/agent/tools/executions/{execution_id}/operations/{request_id}")
    @app.get("/agent/tools/executions/{execution_id}/operations/{request_id}")
    async def operation_get(execution_id: UUID, request_id: UUID, request: Request,
                            tool: str = Query(pattern=TOOL_NAME_PATTERN)):
        decision = await recover(request, tool)
        operation = await asyncio.to_thread(executions.lookup, execution_id, request_id, tool, decision)
        return executions.receipt(operation)

    @app.get("/api/agent/tools/executions/{execution_id}/operations/{request_id}/artifacts/result")
    @app.get("/agent/tools/executions/{execution_id}/operations/{request_id}/artifacts/result")
    async def artifact_read(execution_id: UUID, request_id: UUID, request: Request,
                            tool: str = Query(pattern=TOOL_NAME_PATTERN), offset: int = Query(default=0, ge=0),
                            length: int = Query(default=8192, ge=1, le=8192)):
        decision = await recover(request, tool)
        operation = await asyncio.to_thread(executions.lookup, execution_id, request_id, tool, decision)
        return executions.result_chunk(operation, offset, length)

    return app


app = create_app()
