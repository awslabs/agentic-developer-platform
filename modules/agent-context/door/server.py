"""Context MCP Server — the verb surface for the Knowledge layer.

Exposes 7 tools at :5100:
  - search: exact code search (Zoekt) + optional semantic + memory
  - understand: structural backend (code-index.json)
  - impact: call-graph analysis (code-index.json + cross-repo Zoekt)
  - browse: catalog + S3 content listing
  - remember: session memory persistence
  - experience: personal context (save/recall/list_syntheses)
  - secure: vulnerability identification, remediation planning, verification

Every verb result routes through door/acl.py (fail-closed).
Verb logic lives in importable functions for later gateway re-route.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import asynccontextmanager
from typing import Any

import boto3
from fastapi import FastAPI, HTTPException, Request, Response

from .acl import (
    KnowledgeScopeLimitError,
    CallerPrincipal,
    PostgresACLStore,
    SearchHit,
    extract_caller_principal,
    filter_results,
    is_shared_content_path,
    record_acl_denial,
    _normalize_repo_name,
)
from .browse_backend import browse, _safe_name_index
from .config import config
from .l5_contributions import router as l5_contribution_router
from .understanding import router as understanding_router
from .metrics import record_query, setup_door_metrics
from .project_filter import (
    ProjectFilterError,
    ProjectScope,
    apply_project_filter,
    resolve_project_repos,
)
from .remember_backend import recall_memory, remember
from .search_backend import ZoektSearchBackend, ZoektUnavailable
from .product_diff_impact import recommend_impact, resolve_diff_changes
from .structural_backend import (impact, read_product_impact_publications, read_product_structure,
                                 understand, understand_product_structure)
from .tracing import get_tracer, setup_tracing, shutdown_tracing

log = logging.getLogger(__name__)
ACL_READINESS_TIMEOUT_SECONDS = 1.5

# ---------------------------------------------------------------------------
# Tool definitions (matches tests/conftest.py EXPECTED_MCP_TOOLS contract)
# ---------------------------------------------------------------------------

TOOLS: list[dict[str, Any]] = [
    {
        "name": "search",
        "description": "Search code or knowledge content. Use scope=personal for your knowledge, or scope=docs with product_id for Product knowledge. Product access requires current team membership. General docs search is not admitted by agent tools; code (default) is exact repository search",
        "parameters": {
            "query": {"type": "string", "required": True},
            "scope": {"type": "string", "required": False},
            "limit": {"type": "integer", "required": False},
            "project": {"type": "string", "required": False},
            "product_id": {"type": "string", "required": False},
        },
    },
    {
        "name": "understand",
        "description": "Understand a legacy repo target or a Product file/symbol target with product_id and asset_id; Product results are bounded and scoped to the current source revision",
        "parameters": {
            "target": {"type": "string", "required": True},
            "depth": {"type": "string", "required": False},
            "project": {"type": "string", "required": False},
            "product_id": {"type": "string", "required": False},
            "asset_id": {"type": "string", "required": False},
            "max_depth": {"type": "integer", "required": False},
            "max_nodes": {"type": "integer", "required": False},
        },
    },
    {
        "name": "impact",
        "description": (
            "Before editing or deleting a symbol, call impact(cross_repo=true) for the "
            "COMPLETE caller set across all repos. Returns verdict-first ranked results "
            "bounded at 100, grouped by repo. Prefer this over grep for blast-radius analysis."
        ),
        "parameters": {
            "target": {"type": "string", "required": False},
            "cross_repo": {"type": "boolean", "required": False},
            "project": {"type": "string", "required": False},
            "product_id": {"type": "string", "required": False},
            "source_binding_id": {"type": "string", "required": False},
            "base_revision": {"type": "string", "required": False},
            "head_revision": {"type": "string", "required": False},
            "diff": {"type": "string", "required": False},
            "max_depth": {"type": "integer", "required": False},
            "max_nodes": {"type": "integer", "required": False},
        },
    },
    {
        "name": "browse",
        "description": (
            "Navigate the indexed content filesystem. "
            "Start with browse(action='ls', uri='/') to discover all indexed repos "
            "and their capabilities (code_search, call_graph, wiki, sbom, vectors "
            "with metrics). Use the capability manifest to plan which verbs to call."
        ),
        "parameters": {
            "action": {"type": "string", "required": True},
            "uri": {"type": "string", "required": True},
            "depth": {"type": "integer", "required": False},
            "project": {"type": "string", "required": False},
        },
    },
    {
        "name": "remember",
        "description": "Save session context, decisions, and learnings to long-term memory",
        "parameters": {
            "session_id": {"type": "string", "required": True},
            "messages": {"type": "array", "required": True},
            "outcome": {"type": "string", "required": False},
        },
    },
    {
        "name": "experience",
        "description": (
            "Save or recall experiential knowledge (per-user, persona-scoped, synthesized)"
        ),
        "parameters": {
            "action": {
                "type": "string",
                "enum": ["save", "recall", "list_syntheses"],
                "required": True,
            },
            "persona": {
                "type": "string",
                "enum": ["operations", "developer", "architect", "reviewer"],
                "required": True,
            },
            "content": {"type": "string", "required": False},
            "learning_type": {"type": "string", "required": False},
            "context": {"type": "object", "required": False},
            "query": {"type": "string", "required": False},
            "visibility": {"type": "string", "enum": ["private", "shared"], "required": False},
            "limit": {"type": "integer", "required": False},
            "cross_persona": {"type": "boolean", "required": False},
        },
    },
    {
        "name": "secure",
        "description": (
            "Identify, locate, and plan remediation for vulnerabilities. "
            "Given a CVE, repo, or package, returns reachability-scored findings "
            "with remediation guidance. The security entry point."
        ),
        "parameters": {
            "cve": {"type": "string", "required": False},
            "repo": {"type": "string", "required": False},
            "package": {"type": "string", "required": False},
            "action": {
                "type": "string",
                "enum": ["identify", "plan", "verify"],
                "required": False,
            },
            "severity_min": {
                "type": "string",
                "enum": ["CRITICAL", "HIGH", "MEDIUM", "LOW"],
                "required": False,
            },
            "reachable_only": {"type": "boolean", "required": False},
            "project": {"type": "string", "required": False},
        },
    },
]


# ---------------------------------------------------------------------------
# Application state (backends initialized at startup)
# ---------------------------------------------------------------------------


class AppState:
    """Holds initialized backend instances."""

    def __init__(self) -> None:
        self.zoekt: ZoektSearchBackend | None = None
        self.s3_client: Any = None
        self.db_pool: Any = None
        self.experience_tool: Any = None
        self.acl_store: Any = None
        self.neptune_driver: Any = None
        self.semantic_code_store: Any = None
        self.semantic_http_client: Any = None
        # Why the Door refused to become ready, or "" when the ACL store is up.
        # Reads consult this: no ACL store means no reads, never unfiltered
        # reads (#5658).
        #
        # Full detail (message included) is for logs. `acl_store_error_kind`
        # holds just the exception class name, which is what the unauthenticated
        # /ready body may disclose — a connection-failure message carries the
        # RDS host, port and user.
        self.acl_store_error: str = ""
        self.acl_store_error_kind: str = ""
        self.acl_probe_task: asyncio.Task | None = None
        self.acl_probe_store: Any = None

    @property
    def acl_ready(self) -> bool:
        """True when the ACL store is live and reads may be authorised."""
        return self.acl_store is not None and not self.acl_store_error


state = AppState()


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize backends on startup, clean up on shutdown."""
    # Metrics (fail-open: never blocks startup)
    setup_door_metrics()

    # Tracing setup (must be early, before middleware registration)
    setup_tracing(app)

    # Required-configuration check, logged once and up front (#5658).
    #
    # This is reported BEFORE any backend is constructed so the reason a Door
    # will never become ready is the first thing in the pod log, rather than
    # something to be inferred from a connection traceback further down.
    # Reporting it does not abort startup — the readiness probe is what keeps
    # traffic away, and a live process keeps the explanation observable.
    missing = config.missing_required()
    if missing:
        log.error(
            "MISSING REQUIRED CONFIGURATION: %s. The Door cannot authorise reads "
            "without its ACL store and will report NOT READY on /ready.",
            ", ".join(missing),
        )

    # Zoekt backend (always available)
    state.zoekt = ZoektSearchBackend(config.zoekt_url, timeout=config.zoekt_timeout)

    # S3 client (for structural backend + browse)
    if config.s3_bucket:
        state.s3_client = boto3.client("s3", region_name=config.s3_region)

    # Database pool (for browse catalog + ACL)
    # Uses IAM auth tokens in production (DB_USE_IAM_AUTH=true) — mints a
    # fresh token per new connection since RDS IAM tokens expire ~15 min.
    # Falls back to static DATABASE_URL for local/CI.
    #
    # REQUIRED, not optional (#5658). This database holds the ACL rows that are
    # the Door's whole tenant boundary. If it is missing or unreachable we
    # record why, leave acl_store as None and fail the readiness probe — the
    # pod is pulled from service rather than serving unfiltered reads. The
    # process still starts so the probe and its error message are observable
    # (a crash loop hides the cause behind a restart counter).
    state.acl_store_error = ""
    state.acl_store_error_kind = ""
    try:
        from .db import create_db_pool

        state.db_pool = create_db_pool(config)
        log.info("Database pool initialized (iam=%s)", config.db_use_iam_auth)
    except Exception as exc:
        state.db_pool = None
        state.acl_store_error = f"{type(exc).__name__}: {exc}"
        state.acl_store_error_kind = type(exc).__name__
        log.error(
            "FATAL CONFIGURATION: the Door could not connect to its ACL database "
            "and will report itself NOT READY. No knowledge reads will be served. "
            "Provision the agent-context database connection (DB_USE_IAM_AUTH+DB_HOST, "
            "or DATABASE_URL) for this environment. Cause: %s",
            state.acl_store_error,
        )

    # ACL store (Postgres-backed)
    if state.db_pool:
        from .acl import PostgresACLStore

        state.acl_store = PostgresACLStore(
            state.db_pool, tenant_scope_enabled=config.tenant_scope_enabled
        )
    else:
        state.acl_store = None
        if not state.acl_store_error:
            state.acl_store_error = "database pool unavailable"
        if not state.acl_store_error_kind:
            state.acl_store_error_kind = "database pool unavailable"

    # Neptune driver (for structural queries — impact/understand)
    if config.neptune_enabled:
        try:
            from .neptune_client import get_neptune_driver

            state.neptune_driver = get_neptune_driver()
            if state.neptune_driver:
                log.info("Neptune driver initialized (endpoint: %s)", config.neptune_endpoint)
            else:
                log.warning("Neptune enabled but driver not created (no endpoint?)")
        except Exception:
            log.warning("Failed to initialize Neptune driver", exc_info=True)

    # Experience tool (for remember + experience verbs)
    _init_experience_tool()

    # S3 Vectors code store + async HTTP client for semantic search (#1774)
    if config.semantic_enabled and config.s3_vectors_bucket:
        try:
            import httpx

            from personal_context.backends.s3_vectors_backend import S3VectorsCodeStore

            state.semantic_code_store = S3VectorsCodeStore(
                bucket_name=config.s3_vectors_bucket,
                region_name=config.s3_vectors_region or config.s3_region,
            )
            state.semantic_http_client = httpx.AsyncClient(timeout=10.0)
            log.info("Semantic code store initialized (bucket: %s)", config.s3_vectors_bucket)
        except Exception:
            log.warning("Failed to initialize semantic code store", exc_info=True)

    # Start the MCP session manager's task group AFTER backends are initialized.
    # The MCP tool shims reference module-level `state`, so backends must be live
    # before the session manager accepts requests. The sub-app's own lifespan is
    # NOT run by the parent (Starlette mount semantics), so we compose it here.
    # Import inside function body to avoid circular import (mcp_app imports from
    # this module; this module imports mcp_app at the bottom).
    from .mcp_app import mcp_server  # noqa: E402

    async with mcp_server.session_manager.run():
        log.info("Context MCP Server started on %s:%d", config.host, config.port)
        yield

    # Cleanup
    shutdown_tracing()
    if state.semantic_http_client:
        await state.semantic_http_client.aclose()
    if state.db_pool:
        state.db_pool.closeall()
    log.info("Context MCP Server shutting down")


def _init_experience_tool() -> None:
    """Initialize the experience tool with appropriate backends."""
    try:
        from personal_context.embeddings import LiteLLMEmbeddingClient
        from personal_context.experience_tool import ExperienceTool
        from personal_context.storage import PersonalContextStore

        # Use S3 AGFS backend if bucket is configured
        if config.s3_bucket:
            from personal_context.backends.s3_backend import S3AGFSBackend

            backend = S3AGFSBackend(bucket_name=config.s3_bucket, region_name=config.s3_region)
        else:
            # Fallback: no-op backend (for testing without S3)
            backend = _NoOpBackend()

        store = PersonalContextStore(backend)
        embedding_client = LiteLLMEmbeddingClient(proxy_url=config.litellm_url)

        # S3 Vectors embedding store (if configured)
        embedding_store = None
        if config.s3_vectors_bucket:
            from personal_context.backends.s3_vectors_backend import S3VectorsEmbeddingStore

            embedding_store = S3VectorsEmbeddingStore(
                bucket_name=config.s3_vectors_bucket,
                region_name=config.s3_vectors_region or config.s3_region,
            )

        state.experience_tool = ExperienceTool(
            store=store,
            embedding_client=embedding_client,
            embedding_store=embedding_store,
        )
        log.info("Experience tool initialized")
    except Exception:
        log.warning("Failed to initialize experience tool", exc_info=True)


class _NoOpBackend:
    """No-op AGFS backend for when S3 is not configured."""

    def put(self, path: str, data: Any) -> None:
        pass

    def get(self, path: str) -> Any:
        return None

    def delete(self, path: str) -> None:
        pass

    def list_prefix(self, prefix: str) -> list:
        return []


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------


app = FastAPI(title="Context MCP Server", lifespan=lifespan)

app.include_router(l5_contribution_router(state))
app.include_router(understanding_router)


# ---------------------------------------------------------------------------
# Identity-enrichment middleware (stamps caller identity onto current OTel span)
# ---------------------------------------------------------------------------

_door_tracer = get_tracer("knowledge-layer.door")


@app.middleware("http")
async def enrich_span_with_identity(request: Request, call_next):
    """Stamp caller identity headers onto the active OTel span for trace filtering."""
    try:
        from opentelemetry import trace as otel_trace

        span = otel_trace.get_current_span()
        if span and span.is_recording():
            span.set_attribute("caller.owner_sub", request.headers.get("x-owner-sub", ""))
            span.set_attribute("caller.tenant_id", request.headers.get("x-tenant-id", ""))
            span.set_attribute("caller.github_login", request.headers.get("x-github-login", ""))
    except Exception:
        pass  # Fail-open: tracing unavailable doesn't block requests
    response = await call_next(request)
    return response


# ---------------------------------------------------------------------------
# Authentication middleware (issue #4073, finding #8)
# ---------------------------------------------------------------------------
# Registered LAST on purpose. Starlette builds the middleware stack in reverse
# registration order, so the last-registered decorator is the OUTERMOST layer and
# therefore runs FIRST. Auth must be outermost for two reasons: unauthenticated
# identity claims must not be stamped onto an OTel span as though they were real
# (enrich_span_with_identity above reads exactly the headers an attacker forges),
# and a rejected request must not reach any verb logic.
#
# Moving this decorator above enrich_span_with_identity silently inverts that —
# the guard still returns 401, but only after the forged identity has been
# recorded on the trace. tests/unit/test_door_auth.py pins the ordering.
#
# This must be middleware, not a route dependency: app.mount("/mcp", ...) at the
# bottom of this module is a separate ASGI app, and FastAPI Depends() declared on
# the parent app does NOT run for mounted sub-apps. /mcp is the surface agent
# workers actually use (and the one with DNS-rebinding protection relaxed), so a
# Depends()-based guard would leave the principal hole wide open.
@app.middleware("http")
async def authenticate_request(request: Request, call_next):
    """Require verified request-bound identity for REST and mounted MCP."""
    from .auth import check_request_auth

    from adp_platform_common.l5_contributions.http import authenticate, is_receiver_path
    from fastapi import HTTPException
    from starlette.responses import JSONResponse

    if is_receiver_path(request.url.path, "context"):
        try:
            await authenticate(request, destination="product-context",
                               keys=json.loads(config.door_verification_keys))
        except HTTPException as error:
            return JSONResponse(error.detail, status_code=error.status_code)
        # L5 routes read only verified L5 assertions and never Door identity
        # headers. Strip those headers before identity tracing middleware runs.
        from .auth import IDENTITY_HEADERS
        request.scope["headers"] = [(key, value) for key, value in request.scope["headers"]
                                    if key.decode().lower() not in IDENTITY_HEADERS]
        if hasattr(request, "_headers"):
            del request._headers
        return await call_next(request)

    denial = await check_request_auth(request)
    if denial is not None:
        return denial
    if request.method == "POST" and request.url.path.rstrip("/") == "/mcp":
        body = await request.body()
        try:
            packet = json.loads(body)
            params = packet.get("params", {}) if isinstance(packet, dict) else {}
            arguments = params.get("arguments", {}) if isinstance(params, dict) else {}
        except (ValueError, TypeError):
            packet, params, arguments = {}, {}, {}
        if (isinstance(packet, dict) and packet.get("method") == "tools/call"
                and params.get("name") == "impact" and isinstance(arguments, dict)
                and (arguments.get("source_binding_id") or arguments.get("diff") is not None)):
            if len(body) >= 65536 or len(json.dumps(packet.get("id")).encode()) > 128:
                return JSONResponse({"error": "Qualified impact MCP envelope exceeds limits",
                                     "code": "invalid_mcp_envelope"}, status_code=422)
    return await call_next(request)


@app.get("/tools")
async def list_tools() -> list[dict[str, Any]]:
    """List available MCP tools with their descriptions and parameters."""
    return TOOLS


@app.get("/health")
async def health_check() -> dict[str, str]:
    """Liveness: the process is up. Says nothing about read authorisation."""
    return {"status": "ok"}


def _probe_acl_store(store: Any) -> str:
    """Return only a fault type, including for a probe that outlives its request."""
    try:
        store.check_health()
    except Exception as exc:
        return type(exc).__name__
    return ""


@app.get("/ready")
async def readiness_check() -> Response:
    """Readiness: reflects ACL-store availability (#5658).

    Returns 503 when the ACL store is not live. The Door cannot authorise a
    read without it, so a pod in that state must be taken out of service
    instead of answering.

    This endpoint is UNAUTHENTICATED (the kubelet cannot present the shared
    secret — see ``door/auth.py::_PUBLIC_PATHS``), so the body carries only the
    exception *type*, never its message. A psycopg2 failure string contains the
    RDS hostname, port and database user. Startup detail is in the pod log;
    ongoing probes report only the fault type. A bounded live schema query
    checks availability on every request, including recovery after a failure.
    """
    reason = state.acl_store_error_kind or "acl store not initialized"
    ready = False
    if state.acl_ready:
        store = state.acl_store
        # Keep one in-flight probe after a timeout: a broken socket must not
        # consume another executor thread on every unauthenticated request.
        if state.acl_probe_task is None or state.acl_probe_task.done():
            state.acl_probe_store = store
            state.acl_probe_task = asyncio.create_task(asyncio.to_thread(_probe_acl_store, store))
        try:
            reason = await asyncio.wait_for(
                asyncio.shield(state.acl_probe_task), timeout=ACL_READINESS_TIMEOUT_SECONDS
            )
            if state.acl_probe_store is not store or state.acl_store is not store:
                reason = "acl store changed"
            ready = not reason
        except Exception as exc:
            reason = type(exc).__name__
    if ready:
        return Response(
            content=json.dumps({"status": "ready", "acl_store": "available"}),
            status_code=200,
            media_type="application/json",
        )
    return Response(
        content=json.dumps(
            {
                "status": "not_ready",
                "acl_store": "unavailable",
                "reason": reason,
            }
        ),
        status_code=503,
        media_type="application/json",
    )


@app.post("/call")
async def call_tool(request: Request) -> Response:
    """Call an MCP tool by name with arguments.

    Request body: {"name": "<tool>", "arguments": {...}}
    """
    # Parse request body
    try:
        body = await request.body()
        payload = json.loads(body)
    except (json.JSONDecodeError, ValueError):
        return Response(
            content=json.dumps({"error": "Invalid JSON"}),
            status_code=400,
            media_type="application/json",
        )

    if not isinstance(payload, dict):
        return Response(
            content=json.dumps({"error": "Request body must be a JSON object"}),
            status_code=400,
            media_type="application/json",
        )

    name = payload.get("name", "")
    arguments = payload.get("arguments", {})

    if not name:
        return Response(
            content=json.dumps({"error": "Missing 'name' field"}),
            status_code=400,
            media_type="application/json",
        )

    if not isinstance(arguments, dict):
        return Response(
            content=json.dumps({"error": "'arguments' must be an object"}),
            status_code=400,
            media_type="application/json",
        )

    # Extract caller principal from headers (for ACL)
    # Uses shared helper for parity with MCP path (Issue #1602, I1)
    from .mcp_app import _extract_headers

    headers = _extract_headers(request)
    caller = extract_caller_principal(headers)

    # Route to verb handler (with metrics)
    tenant_id = headers.get("x-tenant-id", "")
    query_start = time.monotonic()
    try:
        result = await _dispatch_tool(name, arguments, headers, caller)
    except Exception:
        log.exception("Tool %s failed with unhandled error", name)
        duration_ms = (time.monotonic() - query_start) * 1000
        try:
            record_query(tenant_id=tenant_id, verb=name, duration_ms=duration_ms, error=True)
        except Exception:
            pass  # fail-open
        return Response(
            content=json.dumps({"error": f"Internal error processing tool '{name}'"}),
            status_code=500,
            media_type="application/json",
        )

    duration_ms = (time.monotonic() - query_start) * 1000
    try:
        record_query(tenant_id=tenant_id, verb=name, duration_ms=duration_ms, error=False)
    except Exception:
        pass  # fail-open

    return Response(
        content=json.dumps(result, default=str),
        status_code=200,
        media_type="application/json",
    )


# ---------------------------------------------------------------------------
# Verb dispatch
# ---------------------------------------------------------------------------


# Every verb on the dispatch surface, and how each is authorised.
#
# "enforced" = the handler routes its results through _apply_acl (or, for the
# secure verb, the equivalent _filter_by_acl in secure_backend), which needs the
# resolved caller and the live ACL store.
#
# "owner_scoped" = personal-context verbs that carry no repo provenance and are
# authorised by owner identity inside the experience tool instead.
#
# tests/unit/test_door_enforcement_coverage.py walks this table against the
# real dispatch function and fails if a verb is reachable without an entry, so
# adding a verb without deciding how it is authorised breaks the build rather
# than silently opening a read path (#5658).
ACL_ENFORCED_VERBS: frozenset[str] = frozenset(
    {"search", "understand", "impact", "browse", "secure"}
)
OWNER_SCOPED_VERBS: frozenset[str] = frozenset({"remember", "experience"})
DISPATCH_VERBS: frozenset[str] = ACL_ENFORCED_VERBS | OWNER_SCOPED_VERBS


def _acl_unavailable_response(name: str) -> dict[str, Any]:
    """Uniform refusal when the ACL store is not live.

    Returned before any backend is touched, so an unconfigured Door cannot leak
    even the existence of indexed content.
    """
    log.error(
        "Refusing verb %s: ACL store unavailable (%s). The Door serves no reads "
        "without its access-control database.",
        name,
        state.acl_store_error or "not initialized",
    )
    return {
        "error": "Knowledge access control is unavailable; no results can be authorised.",
        "code": "acl_store_unavailable",
    }


async def _dispatch_tool(
    name: str,
    arguments: dict[str, Any],
    headers: dict[str, str],
    caller: CallerPrincipal | None,
) -> dict[str, Any]:
    """Route a tool call to the appropriate verb handler.

    Authorisation preconditions are checked HERE, once, for every verb — not
    per handler. A handler that forgets its own check is therefore not a
    cross-tenant read, because it cannot be reached without the ACL store live
    and the caller resolved.
    """
    if name not in DISPATCH_VERBS:
        return {"error": f"Unknown tool: {name}"}

    requested_product = arguments.get("product_id")
    authorized_product = caller.product_id if caller else ""
    if name == "impact" and arguments.get("diff") is not None and not requested_product:
        return {"error": "Qualified diff requires a Product", "code": "invalid_product_impact"}
    if requested_product or authorized_product:
        if not authorized_product or requested_product != authorized_product or not caller.run_bound:
            return {"error": "Product knowledge authority required", "code": "product_access_denied"}
        product_understand = (name == "understand" and not arguments.get("project")
                              and isinstance(arguments.get("asset_id"), str))
        product_impact = (name == "impact" and not arguments.get("project")
                          and isinstance(arguments.get("source_binding_id"), str))
        product_search = (name == "search" and arguments.get("scope", "code") in {"code", "docs"}
                          and not arguments.get("project"))
        if not (product_search or product_understand or product_impact):
            return {"error": "Product knowledge requires a qualified source without a legacy project scope",
                    "code": "unsupported_product_operation"}

    # Gate 1: the ACL store must be live for any verb that authorises against
    # it. No store → no reads (#5658), checked before any backend call.
    if name in ACL_ENFORCED_VERBS and state.acl_store is None:
        if name == "secure":
            repo = arguments.get("repo")
            record_acl_denial(
                caller=extract_caller_principal(headers),
                requested=[repo] if isinstance(repo, str) and repo else [],
                reason="acl_store_unavailable",
            )
        return _acl_unavailable_response(name)

    if name == "secure":
        return await _handle_secure(
            arguments,
            extract_caller_principal(headers),
            acl_store=state.acl_store,
        )

    if requested_product and name == "understand":
        return await _handle_product_understand(arguments, caller)
    if requested_product and name == "impact":
        return await _handle_product_impact(arguments, caller)

    project_scope = _resolve_project_scope(arguments, caller)
    if isinstance(project_scope, dict):
        return project_scope

    if name == "search":
        return await _handle_search(arguments, caller, project_scope, headers=headers)
    elif name == "understand":
        return await _handle_understand(arguments, caller, project_scope)
    elif name == "impact":
        return await _handle_impact(arguments, caller, project_scope)
    elif name == "browse":
        return await _handle_browse(arguments, caller, project_scope)
    elif name == "remember":
        return await _handle_remember(arguments, headers)
    elif name == "experience":
        return await _handle_experience(arguments, headers)
    # Unreachable: DISPATCH_VERBS is validated above. Kept as a fail-closed
    # backstop so a verb added to the table but not to this chain returns an
    # error rather than falling through to None.
    return {"error": f"Unhandled tool: {name}", "code": "internal_error"}


# ---------------------------------------------------------------------------
# Project scope resolution helper
# ---------------------------------------------------------------------------


def _resolve_project_scope(
    arguments: dict[str, Any],
    caller: CallerPrincipal | None,
) -> ProjectScope | None | dict[str, Any]:
    """Resolve the optional 'project' argument to a ProjectScope.

    Returns:
        ProjectScope — if project was specified and resolved successfully.
        None — if no project specified (passthrough) or feature disabled.
        dict — error response if project resolution failed.
    """
    project_arg = arguments.get("project", "")
    if not project_arg or not config.project_filter_enabled:
        return None

    if caller is None or not caller.owner_sub:
        # Cannot resolve project without identity — but ACL will fail-close anyway
        return None

    if state.db_pool is None:
        log.warning("Project filter requested but no database pool available")
        return None

    try:
        return resolve_project_repos(
            project_id=project_arg,
            caller_owner_sub=caller.owner_sub,
            db_pool=state.db_pool,
            caller_tenant_id=caller.tenant_id,
        )
    except ProjectFilterError as e:
        return {"error": e.args[0], "code": e.code}
    except Exception:
        log.warning("Project resolution failed unexpectedly", exc_info=True)
        return {"error": "Failed to resolve project", "code": "project_resolution_error"}


# ---------------------------------------------------------------------------
# Verb handlers (importable functions wrapping backend calls + ACL)
# ---------------------------------------------------------------------------


def _project_code_index_ready(project_scope: ProjectScope) -> bool:
    if not project_scope.repo_names:
        return True
    if state.db_pool is None:
        return False
    repos = sorted(project_scope.repo_names)
    try:
        connection = state.db_pool.getconn()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT repo.repo_name, stage.status
                    FROM repositories AS repo
                    LEFT JOIN LATERAL (
                        SELECT run.id
                        FROM index_runs AS run
                        WHERE run.repo_id = repo.id
                        ORDER BY run.started_at DESC, run.id DESC
                        LIMIT 1
                    ) AS latest ON true
                    LEFT JOIN LATERAL (
                        SELECT status
                        FROM index_run_stages
                        WHERE run_id = latest.id AND repo = repo.repo_name AND stage = 'zoekt_index'
                        ORDER BY started_at DESC NULLS LAST, id DESC
                        LIMIT 1
                    ) AS stage ON true
                    WHERE repo.repo_name = ANY(%s)
                    """,
                    (repos,),
                )
                statuses = dict(cursor.fetchall())
        finally:
            state.db_pool.putconn(connection)
    except Exception:
        log.warning("Knowledge index status unavailable")
        return False
    return set(statuses) == set(repos) and all(status == "verified" for status in statuses.values())


async def _handle_search(
    arguments: dict[str, Any],
    caller: CallerPrincipal | None,
    project_scope: ProjectScope | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Handle the search verb: exact (Zoekt), semantic, or memory.

    Deduplicates results to one entry per file to maximize diversity
    (Zoekt returns multiple line-matches per file which consume result slots).
    Re-ranks results to boost files whose path matches the query (filename relevance).
    """
    query = arguments.get("query", "")
    scope = arguments.get("scope", "code")
    limit = arguments.get("limit", 20)

    if not isinstance(query, str) or len(query) > 4096 or type(limit) is not int or not 1 <= limit <= 100:
        return {"error": "Search requires a query up to 4096 characters and a limit from 1 to 100.", "code": "invalid_search"}
    query = query.strip()
    if not query:
        return {"results": [], "total": 0, "query": ""}

    if caller is not None and caller.product_id:
        return await _handle_semantic_search(query, limit, caller)
    if scope == "personal":
        return await _handle_semantic_search(query, limit, caller, project_scope, personal_only=True)

    # Route by scope
    if scope == "memory":
        # Memory search routes through recall_memory (personal context isolation).
        # Requires identity headers — the experience tool enforces them.
        if state.experience_tool is None or headers is None:
            return {"results": [], "total": 0, "query": query}
        results = await recall_memory(
            query,
            experience_tool=state.experience_tool,
            headers=headers,
            limit=limit,
        )
        return {"results": results, "total": len(results), "query": query}

    if scope == "docs":
        # Semantic search via S3 Vectors — scoped per caller (#1774)
        return await _handle_semantic_search(query, limit, caller, project_scope)

    # Default: exact code search via Zoekt
    if project_scope is not None and not _project_code_index_ready(project_scope):
        return {"error": "Knowledge code index is not ready.", "code": "knowledge_index_not_ready"}
    if state.zoekt is None:
        return {"error": "Knowledge code index is not ready.", "code": "knowledge_index_not_ready"}

    # Request more results than needed to compensate for file-level dedup + re-ranking
    raw_limit = limit * 10
    try:
        hits = await state.zoekt.search(query, limit=raw_limit)
    except ZoektUnavailable:
        return {"error": "Knowledge search backend is unavailable.", "code": "knowledge_backend_unavailable"}

    # ACL filter (Step 2: #1721 isolation)
    filtered = _apply_acl(hits, caller)

    # Project filter (Step 3: narrow to project repos)
    filtered = apply_project_filter(filtered, project_scope)

    # Deduplicate to one result per file (collect all unique files)
    seen_files: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for hit in filtered:
        file_key = hit.data.get("file", "")
        if file_key and file_key not in seen_files:
            seen_files.add(file_key)
            deduped.append(hit.data)

    # Definition-aware boost: when the query looks like a symbol identifier,
    # resolve its definition file(s) and pin them to the top (#3303, #3375).
    # Scope-less path: derive candidate repos from the Zoekt hits themselves
    # so that the boost fires even when project scope doesn't resolve.
    definition_files: set[str] = set()
    if _is_identifier_query(query):
        # Collect distinct repo names from the Zoekt results (top-N hits).
        # Strip host prefix (e.g. "github.com/org/repo" → "org/repo") because
        # Zoekt stores the full host-qualified name but Neptune and code-index
        # lookups expect org/repo format (#3512).
        zoekt_repos: set[str] = set()
        for hit in filtered:
            repo = hit.repo_name
            if repo:
                zoekt_repos.add(_strip_host_prefix(repo))
        definition_files = await _resolve_definition_files(
            query, project_scope, zoekt_repos=zoekt_repos
        )

        # Injection (#3451): if the resolved definition file(s) are NOT already
        # in the Zoekt results, synthesize entries and inject them so the boost
        # has something to pin. Without this, the boost only re-ranks existing
        # results and can't surface files that Zoekt didn't return.
        if definition_files:
            injected_count = 0
            max_injections = 2
            for def_file in sorted(definition_files):
                if injected_count >= max_injections:
                    break
                # Skip if already present (check both repo-prefixed and bare path)
                if def_file in seen_files:
                    continue
                # Synthesize a Zoekt-shaped result entry
                entry = _synthesize_definition_entry(
                    def_file, query, definition_files, zoekt_repos
                )
                if entry:
                    # Track the file path from the synthesized entry (bare form)
                    injected_file = entry.get("file", "")
                    if injected_file in seen_files:
                        continue
                    seen_files.add(def_file)
                    seen_files.add(injected_file)
                    deduped.append(entry)
                    injected_count += 1

    # Re-rank: boost definition files (score 200), then filename relevance
    deduped.sort(
        key=lambda d: -_definition_boosted_score(d.get("file", ""), query, definition_files)
    )

    return {"results": deduped[:limit], "total": min(len(deduped), limit), "query": query}


async def _handle_semantic_search(
    query: str,
    limit: int,
    caller: CallerPrincipal | None,
    project_scope: ProjectScope | None = None,
    *,
    personal_only: bool = False,
) -> dict[str, Any]:
    """Scoped semantic search via S3 Vectors (Story 5, #1774).

    Product calls search only their scoped registrations in the tenant index.
    Other calls union shared + tenant + personal indexes, excluding Product data.
    Requires semantic_enabled=True, s3_vectors_bucket configured, and a resolved caller.
    Uses singleton code_store and async HTTP client initialized at startup.
    """
    model = "amazon.titan-embed-text-v2:0"
    usage = {"version": 1, "model": model, "status": "not_started"}

    def completed(result):
        # The signed Gateway-to-Door call is the trusted transport. Provider
        # usage must survive subsequent vector/ACL failures so they can settle.
        return {**result, "embedding_usage": usage}

    if caller is None or not caller.is_resolved:
        return completed({"error": "Knowledge identity is unavailable.", "code": "knowledge_access_denied", "results": [], "total": 0})

    if not config.semantic_enabled or state.semantic_code_store is None or state.semantic_http_client is None:
        return completed({"error": "Content search is unavailable. Please try again.", "code": "semantic_search_unavailable", "results": [], "total": 0})

    try:
        # Resolve live generations before nearest-neighbor selection. Filtering
        # stale hits only afterwards lets old duplicate chunks consume top-K.
        active_attempt_ids = set()
        if caller.run_bound:
            if state.acl_store is None:
                return completed(_acl_unavailable_response("search"))
            active_attempt_ids = state.acl_store.get_active_ingestion_attempts(caller)
        # Generate query embedding via LiteLLM (async — does not block event loop)
        usage = {**usage, "status": "unknown"}
        embed_response = await state.semantic_http_client.post(
            f"{config.litellm_url}/embeddings",
            json={
                "input": query,
                "model": "bedrock/" + model,
                # One admitted provider call. Do not silently multiply the
                # embedding budget on router retries, SDK retries or fallbacks.
                "num_retries": 0,
                "max_retries": 0,
                "fallbacks": [],
                "context_window_fallbacks": [],
                "content_policy_fallbacks": [],
            },
        )
        embed_response.raise_for_status()
        embedding = embed_response.json()
        reported = embedding.get("usage", {})
        tokens = reported.get("prompt_tokens")
        if (
            embedding.get("model") not in {model, "bedrock/" + model}
            or type(tokens) is not int or not 1 <= tokens <= 8192
            or type(reported.get("total_tokens")) is not int or reported["total_tokens"] != tokens
            or type(reported.get("completion_tokens", 0)) is not int or reported.get("completion_tokens", 0) != 0
        ):
            raise ValueError("Embedding usage is unavailable")
        usage = {**usage, "status": "measured", "input_tokens": tokens}
        query_vector = embedding["data"][0]["embedding"]

        # Determine caller's org_id from tenant_id (best effort)
        org_id = caller.tenant_id or ""

        # Scoped query: union shared + tenant + personal indexes
        results = state.semantic_code_store.query_scoped(
            query_vector=query_vector,
            org_id=org_id,
            tenant_id=caller.tenant_id or None,
            owner_sub=caller.owner_sub or None,
            top_k=limit,
            active_attempt_ids=active_attempt_ids,
            **({"product_id": caller.product_id} if caller.product_id else {}),
            **({"personal_only": True} if personal_only else {}),
        )

        # Index selection bounds the tenant but does not authorize every private
        # repository inside that index. Apply the same current repository ACL
        # and project scope used by exact search, using ingestion's provenance.
        hits = []
        for r in results:
            metadata = r.get("metadata", {})
            hits.append(
                SearchHit(repo_name=metadata.get("repo", ""), data={
                    "key": r.get("key", ""),
                    "distance": r.get("distance", 1.0),
                    "repo": metadata.get("repo", ""),
                    "source_type": metadata.get("source_type", ""),
                    "section_heading": metadata.get("section_heading", ""),
                    "chunk_text": metadata.get("chunk_text", ""),
                    "product_id": metadata.get("product_id", ""),
                    "tenant_id": metadata.get("tenant_id", ""),
                    "owner_sub": metadata.get("owner_sub", ""),
                    "asset_id": metadata.get("asset_id", ""),
                    "ingestion_attempt_id": metadata.get("ingestion_attempt_id", ""),
                    "visibility": metadata.get("visibility", ""),
                    "source_ref": metadata.get("source_ref", ""),
                    "content_s3_key": metadata.get("content_s3_key", ""),
                })
            )
        filtered = apply_project_filter(_apply_acl(hits, caller, strict=True), project_scope)
        formatted = [hit.data for hit in filtered]
        return completed({"results": formatted[:limit], "total": len(formatted), "query": query})
    except KnowledgeScopeLimitError as exc:
        return completed({"error": str(exc), "code": "knowledge_scope_limit", "results": [], "total": 0})
    except Exception:
        log.warning("Semantic search failed", exc_info=True)
        return completed({"error": "Content search is unavailable. Please try again.", "code": "semantic_search_unavailable", "results": [], "total": 0})


def _authorized_structural_request(target: str, caller: CallerPrincipal | None) -> tuple[str, str] | None:
    """Resolve a fully qualified permitted repo before any graph or object read."""
    if caller is None or not caller.is_resolved or caller.product_id or state.acl_store is None:
        return None
    try:
        allowed = state.acl_store.get_allowed_repos(caller)
    except Exception:
        return None
    normalized_target = _normalize_repo_name(target)
    matches = [repo for repo in allowed if len(_normalize_repo_name(repo).split("/")) == 2
               and (normalized_target.casefold() == _normalize_repo_name(repo).casefold()
                    or normalized_target.casefold().startswith(_normalize_repo_name(repo).casefold() + "::")
                    or normalized_target.casefold().startswith(_normalize_repo_name(repo).casefold() + "/"))]
    if len(matches) != 1:
        return None
    repo = _normalize_repo_name(matches[0])
    suffix = normalized_target[len(repo):]
    suffix = suffix[2:] if suffix.startswith("::") else suffix.lstrip("/")
    # The explicit separator avoids the legacy parser guessing where org/repo
    # ends when a repository-relative file path contains more slashes.
    resolved_target = f"{repo}::{suffix}" if suffix else repo
    prefix = config.code_index_s3_prefix
    tenant, owner = _safe_name_index(state.db_pool).ownership.get(matches[0], (None, None))
    leaf = prefix.removeprefix("content/")
    if owner:
        prefix = f"users/{owner}/{leaf}"
    elif tenant:
        prefix = f"tenants/{tenant}/{leaf}"
    return resolved_target, prefix


async def _handle_understand(
    arguments: dict[str, Any],
    caller: CallerPrincipal | None,
    project_scope: ProjectScope | None = None,
) -> dict[str, Any]:
    """Handle the understand verb: structural index lookup."""
    target = arguments.get("target", "")
    depth = arguments.get("depth", "overview")

    if not target:
        return {"target": "", "summary": "No target specified", "definitions": []}

    if state.s3_client is None or not config.s3_bucket:
        return {"target": target, "summary": "Structural index not available", "definitions": []}

    request = _authorized_structural_request(target, caller)
    if request is None:
        return {"target": target, "summary": f"Found 0 definition(s) for '{target}'", "definitions": []}
    resolved_target, index_prefix = request
    hits = await understand(
        resolved_target,
        resolved_repo=resolved_target.split("::", 1)[0],
        s3_client=state.s3_client,
        bucket=config.s3_bucket,
        prefix=index_prefix,
        depth=depth,
        zoekt_backend=state.zoekt,
    )

    # ACL filter (Step 2: #1721 isolation)
    filtered = _apply_acl(hits, caller)

    # Project filter (Step 3: narrow to project repos)
    filtered = apply_project_filter(filtered, project_scope)

    definitions = [hit.data for hit in filtered]
    summary = f"Found {len(definitions)} definition(s) for '{target}'"
    result: dict[str, Any] = {"target": target, "summary": summary, "definitions": definitions}
    return result


async def _handle_product_understand(
    arguments: dict[str, Any], caller: CallerPrincipal
) -> dict[str, Any]:
    target = arguments.get("target")
    asset_id = arguments.get("asset_id")
    max_depth = arguments.get("max_depth", 3)
    max_nodes = arguments.get("max_nodes", 200)
    if (not isinstance(target, str) or not 0 < len(target) <= 512
            or type(max_depth) is not int or not 0 <= max_depth <= 8
            or type(max_nodes) is not int or not 1 <= max_nodes <= 200):
        return {"error": "Invalid Product structural target or traversal bounds", "code": "invalid_product_structure"}
    try:
        publication = read_product_structure(
            state.db_pool,
            state.acl_store,
            caller,
            caller.product_id,
            asset_id,
            s3_client=state.s3_client,
            bucket=config.s3_bucket,
            target=target,
            max_nodes=max_nodes,
            max_depth=max_depth,
        )
    except HTTPException as error:
        return {"error": "Product structure not found" if error.status_code == 404 else "Product structure unavailable",
                "code": "product_structure_not_found" if error.status_code == 404 else "product_structure_unavailable"}
    return understand_product_structure(publication, target, max_depth=max_depth, max_nodes=max_nodes)


async def _handle_product_impact(
    arguments: dict[str, Any], caller: CallerPrincipal
) -> dict[str, Any]:
    diff = arguments.get("diff")
    base_revision = arguments.get("base_revision")
    head_revision = arguments.get("head_revision")
    max_depth = arguments.get("max_depth", 3)
    max_nodes = arguments.get("max_nodes", 200)
    if (arguments.get("target") or not isinstance(diff, str) or not diff
            or len(diff.encode("utf-8")) > 32768
            or not isinstance(base_revision, str) or not 0 < len(base_revision) <= 128
            or not isinstance(head_revision, str) or not 0 < len(head_revision) <= 128
            or type(max_depth) is not int or not 0 <= max_depth <= 8
            or type(max_nodes) is not int or not 1 <= max_nodes <= 200):
        return {"error": "Invalid qualified diff or traversal bounds", "code": "invalid_product_impact"}
    try:
        from door.product_diff_impact import parse_diff

        paths = sorted(
            {
                change[key]
                for change in parse_diff(diff)
                for key in ("old_path", "new_path")
                if change[key]
            }
        )
        if len(paths) > 32:
            raise ValueError("Product impact supports at most 32 changed paths per request")
        base, head = read_product_impact_publications(
            state.db_pool,
            state.acl_store,
            caller,
            caller.product_id,
            arguments["source_binding_id"],
            base_revision,
            head_revision,
            s3_client=state.s3_client,
            bucket=config.s3_bucket,
            paths=paths,
            max_nodes=max_nodes,
            max_depth=max_depth,
        )
        changes = resolve_diff_changes(diff, base, head)
        result = recommend_impact(changes, base, head, max_depth=max_depth, max_nodes=max_nodes)
    except ValueError:
        return {"error": "Invalid or unsupported diff", "code": "invalid_product_impact"}
    except HTTPException as error:
        return {"error": "Product impact source not found" if error.status_code == 404 else "Product impact unavailable",
                "code": "product_structure_not_found" if error.status_code == 404 else "product_structure_unavailable"}
    result["source_binding_id"] = arguments["source_binding_id"]
    return result


async def _handle_impact(
    arguments: dict[str, Any],
    caller: CallerPrincipal | None,
    project_scope: ProjectScope | None = None,
) -> dict[str, Any]:
    """Handle the impact verb: call-graph analysis.

    Returns verdict-first response: verdict, per-repo attribution, then details.
    Bounded at 100 results, ranked by distance (closest first).
    """
    target = arguments.get("target", "")
    cross_repo = arguments.get("cross_repo", False)

    if not target:
        return {"verdict": "no_target", "target": "", "affected": [], "blast_radius": 0}

    if state.s3_client is None or not config.s3_bucket:
        return {
            "verdict": "unavailable",
            "target": target,
            "affected": [],
            "blast_radius": 0,
        }

    request = _authorized_structural_request(target, caller)
    if request is None:
        return {"verdict": "no_impact", "target": target, "affected": [], "blast_radius": 0}
    resolved_target, index_prefix = request
    hits = await impact(
        resolved_target,
        resolved_repo=resolved_target.split("::", 1)[0],
        s3_client=state.s3_client,
        bucket=config.s3_bucket,
        prefix=index_prefix,
        cross_repo=cross_repo,
        zoekt_backend=state.zoekt,
    )

    # ACL filter (Step 2: #1721 isolation)
    filtered = _apply_acl(hits, caller)

    # Project filter (Step 3: narrow to project repos)
    filtered = apply_project_filter(filtered, project_scope)

    all_data = [hit.data for hit in filtered]

    # Separate real results from Neptune "no callers" sentinel (Bug #1587 Fix 2).
    # The sentinel carries _neptune_no_callers=True and is used only for source
    # attribution — it's not a real caller and should not be shown to the user.
    affected = [d for d in all_data if not d.get("_neptune_no_callers")]
    has_neptune_sentinel = any(d.get("_neptune_no_callers") for d in all_data)

    # Per-repo attribution: group results by repo
    repos_affected: dict[str, int] = {}
    for item in affected:
        repo = item.get("repo_id", "unknown")
        repos_affected[repo] = repos_affected.get(repo, 0) + 1

    # Determine source (neptune vs code-index-fallback).
    # Bug #1587 Fix 2: use the sentinel to correctly attribute source="neptune"
    # even when no real callers were found (symbol exists, zero callers).
    sources = {item.get("source", "unknown") for item in affected}
    if sources:
        source = "neptune" if "neptune" in sources else "code-index-fallback"
    elif has_neptune_sentinel:
        source = "neptune"
    else:
        source = "none"

    # Verdict: how severe is the blast radius.
    # Bug #1587 Fix 2: distinguish "no_callers" (symbol found, zero callers)
    # from "symbol_not_found" (lookup miss — couldn't resolve target).
    blast_radius = len(affected)
    if blast_radius == 0:
        if source == "none":
            # Couldn't find the symbol in any backend
            verdict = "symbol_not_found"
        else:
            # Backend found the symbol but it has zero callers (true negative)
            verdict = "no_callers"
    elif len(repos_affected) > 1:
        verdict = "cross_repo_impact"
    elif blast_radius > 20:
        verdict = "high_impact"
    else:
        verdict = "contained"

    return {
        "verdict": verdict,
        "target": target,
        "blast_radius": blast_radius,
        "repos_affected": repos_affected,
        "source": source,
        "affected": affected,
    }


async def _handle_browse(
    arguments: dict[str, Any],
    caller: CallerPrincipal | None,
    project_scope: ProjectScope | None = None,
) -> dict[str, Any]:
    """Handle the browse verb: catalog + S3 + Zoekt file listing.

    A resolved project narrows the allowed repositories. Only the legacy path
    without a resolved project treats ``project`` as a repository slug and
    accepts repository-relative URIs.
    """
    action = arguments.get("action", "ls")
    uri = arguments.get("uri", "/")
    depth = arguments.get("depth", 1)
    repo_scope = (arguments.get("project") or None) if project_scope is None else None

    if caller is None or not caller.is_resolved or state.acl_store is None:
        return {"action": action, "uri": uri, "entries": []}
    try:
        allowed_repos = state.acl_store.get_allowed_repos(caller)
    except Exception:
        record_acl_denial(caller=caller, requested=[repo_scope or uri], reason="acl_store_unavailable")
        return {"action": action, "uri": uri, "entries": []}

    if project_scope is not None:
        allowed_repos = allowed_repos.intersection(project_scope.repo_names)

    hits = await browse(
        action,
        uri,
        db_pool=state.db_pool,
        s3_client=state.s3_client,
        bucket=config.s3_bucket,
        content_prefix=config.s3_content_prefix,
        depth=depth,
        zoekt_url=config.zoekt_url,
        repo_scope=repo_scope,
        allowed_repos=allowed_repos,
    )

    # ACL filter (Step 2: #1721 isolation)
    filtered = _apply_acl(hits, caller)

    filtered = apply_project_filter(filtered, project_scope)

    entries = [hit.data for hit in filtered]
    return {"action": action, "uri": uri, "entries": entries}


async def _handle_remember(arguments: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    """Handle the remember verb: session memory persistence."""
    session_id = arguments.get("session_id", "")
    messages = arguments.get("messages", [])
    outcome = arguments.get("outcome", "")

    if not session_id:
        return {"stored": False, "error": "session_id is required"}

    if state.experience_tool is None:
        return {"stored": False, "session_id": session_id, "error": "Experience tool not available"}

    return await remember(
        session_id,
        messages,
        outcome=outcome,
        experience_tool=state.experience_tool,
        headers=headers,
    )


async def _handle_experience(arguments: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    """Handle the experience verb: personal context save/recall/list."""
    if state.experience_tool is None:
        return {"error": "Experience tool not available"}

    try:
        return state.experience_tool.handle(arguments, headers)
    except Exception as e:
        return {"error": str(e)}


async def _handle_secure(
    arguments: dict[str, Any],
    caller: CallerPrincipal | None,
    *,
    acl_store: PostgresACLStore | None,
) -> dict[str, Any]:
    """Handle the secure verb: vulnerability identification, planning, verification.

    Input validation (fail-fast):
    - At least one of cve, repo, package required
    - action=plan requires both cve AND repo
    - action=verify requires cve
    - Unknown action returns validation error

    ACL: fail-closed — unauthenticated caller returns empty findings.
    """
    cve = arguments.get("cve", "")
    repo = arguments.get("repo", "")
    package = arguments.get("package", "")
    action = arguments.get("action", "identify")
    severity_min = arguments.get("severity_min", "")
    reachable_only = arguments.get("reachable_only", False)

    # Input validation: at least one filter required
    if not cve and not repo and not package:
        return {
            "error": "At least one of 'cve', 'repo', or 'package' is required",
            "code": "validation_error",
        }

    # Validate action value
    valid_actions = ("identify", "plan", "verify")
    if action not in valid_actions:
        return {
            "error": f"Unknown action '{action}'. Must be one of: {', '.join(valid_actions)}",
            "code": "validation_error",
        }

    # Action-specific validation
    if action == "plan" and (not cve or not repo):
        return {
            "error": "action='plan' requires both 'cve' and 'repo'",
            "code": "validation_error",
        }

    if action == "verify" and not cve:
        return {
            "error": "action='verify' requires 'cve'",
            "code": "validation_error",
        }

    # ACL fail-closed: no identity → empty results
    if caller is None or not caller.is_resolved:
        return {
            "action": action,
            "findings": [],
            "findings_count": 0,
            "error": "unauthorized",
        }

    # Resolve tenant_id for Neptune scope filtering
    tenant_id = caller.tenant_id if caller else None

    # Dispatch to backend
    from .secure_backend import handle_identify, handle_plan, handle_verify

    if action == "identify":
        return await handle_identify(
            cve=cve,
            repo=repo,
            package=package,
            severity_min=severity_min,
            reachable_only=reachable_only,
            db_pool=state.db_pool,
            acl_store=acl_store,
            caller=caller,
            zoekt_backend=state.zoekt,
            neptune_driver=state.neptune_driver,
            s3_client=state.s3_client,
            s3_bucket=config.s3_bucket or "",
            tenant_id=tenant_id,
        )
    elif action == "plan":
        return await handle_plan(
            cve=cve,
            repo=repo,
            db_pool=state.db_pool,
            acl_store=acl_store,
            caller=caller,
            zoekt_backend=state.zoekt,
            neptune_driver=state.neptune_driver,
            s3_client=state.s3_client,
            s3_bucket=config.s3_bucket or "",
            tenant_id=tenant_id,
        )
    elif action == "verify":
        return await handle_verify(
            cve=cve,
            repo=repo or "",
            db_pool=state.db_pool,
            caller=caller,
            acl_store=acl_store,
        )

    return {"error": f"Unhandled action: {action}", "code": "internal_error"}


# ---------------------------------------------------------------------------
# ACL helper
# ---------------------------------------------------------------------------


def _apply_acl(hits: list[SearchHit], caller: CallerPrincipal | None, *, strict: bool = False) -> list[SearchHit]:
    """The single authorisation step every Door read passes through.

    FAIL-CLOSED on all three of its preconditions (#5658):

    1. No resolved caller identity → no results.
    2. No ACL store → no results. This previously returned ``hits`` unfiltered
       as a "dev mode" convenience, which — because the shipped manifest marked
       the database connection optional — made unfiltered cross-tenant reads the
       as-deployed default rather than a local-only affordance.
    3. A hit with no provenance → denied, unless its storage key is in the
       enumerated shared-platform set. The old rule was the inverse ("no repo
       label means shared content"), which published anything whose origin was
       lost in transit, including personal-context memory.

    The repo identity compared here is the one the producing layer stamped on
    the hit, never a caller-supplied argument.
    """
    # FAIL-CLOSED: no identity headers → empty results regardless of ACL store
    if caller is None:
        log.debug("_apply_acl: no caller principal, returning empty (fail-closed)")
        return []
    if not caller.is_resolved:
        log.debug("_apply_acl: caller unresolved, returning empty (fail-closed)")
        return []

    if state.acl_store is None:
        # No ACL store → nothing can be authorised, so nothing is served.
        # /ready already reports 503 in this state; this is the belt to that
        # brace, so a future regression in startup wiring cannot reopen the
        # unfiltered read path.
        record_acl_denial(
            caller=caller,
            requested=[h.repo_name or "<no-provenance>" for h in hits][:10],
            reason="acl_store_unavailable",
        )
        return []

    if caller.product_id:
        return filter_results(hits, caller, state.acl_store, strict=strict)

    # Split on provenance. Unattributed hits are only served when their storage
    # key is positively identified as shared platform content.
    shared_hits: list[SearchHit] = []
    unattributed: list[SearchHit] = []
    repo_hits: list[SearchHit] = []
    for hit in hits:
        if hit.data.get("product_id") or hit.data.get("visibility") == "product":
            unattributed.append(hit)
        elif hit.data.get("visibility") == "personal":
            repo_hits.append(hit)  # Registration provenance authorizes URL/doc hits too.
        elif hit.repo_name:
            repo_hits.append(hit)
        elif is_shared_content_path(str(hit.data.get("path", ""))):
            shared_hits.append(hit)
        else:
            unattributed.append(hit)

    if unattributed:
        record_acl_denial(
            caller=caller,
            requested=[str(h.data.get("path", "")) or "<no-path>" for h in unattributed][:10],
            reason="no_provenance_not_shared_content",
        )

    filtered_repo = filter_results(repo_hits, caller, state.acl_store, strict=strict)
    return shared_hits + filtered_repo


# ---------------------------------------------------------------------------
# Search ranking helpers
# ---------------------------------------------------------------------------

# Pattern for identifier-shaped queries: CamelCase, PascalCase, snake_case,
# or a single word that looks like a type/class name (starts uppercase, >2 chars).
# Excludes multi-word free-text phrases (e.g., "quick start installation").
_CAMEL_CASE_RE = re.compile(r"^[A-Z][a-zA-Z0-9]+$")
_SNAKE_CASE_RE = re.compile(r"^[a-z][a-z0-9]*(_[a-z0-9]+)+$")


def _is_identifier_query(query: str) -> bool:
    """Detect whether a query looks like a code identifier (symbol name).

    Returns True for:
      - CamelCase / PascalCase: "DataLayerInterface", "BytesScanner", "PsList"
      - snake_case: "create_layer", "get_config"
      - Mixed with numbers: "Layer3D", "sha256_hash"

    Returns False for:
      - Multi-word free-text: "backtest engine base class", "quick start"
      - Very short strings (≤2 chars): too ambiguous
      - Queries that are clearly natural language phrases

    The heuristic: if the query is a single token (no spaces) and matches
    CamelCase or snake_case patterns, it's an identifier. Multi-token queries
    are identifiers only if ALL tokens together form a CamelCase word (no spaces
    in the actual query).
    """
    stripped = query.strip()
    if not stripped or len(stripped) <= 2:
        return False

    # Single token (no spaces) — check patterns
    if " " not in stripped:
        if _CAMEL_CASE_RE.match(stripped):
            return True
        if _SNAKE_CASE_RE.match(stripped):
            return True
        # Also match identifiers with dots/colons (e.g., "module.ClassName")
        # but not pure paths (those are handled by filename relevance)
        if "::" in stripped:
            return True
        return False

    # Multi-word: NOT an identifier (it's a natural-language phrase)
    return False


def _strip_host_prefix(repo: str) -> str:
    """Strip the host segment from a Zoekt repo name if present.

    Zoekt returns repo names as 'github.com/org/repo' (host-prefixed),
    but Neptune and code-index lookups expect 'org/repo'.

    Logic: if the first path segment contains a '.' (indicating a hostname
    like github.com, gitlab.example.com, etc.), drop it.
    Leaves 'org/repo' and bare 'repo' names untouched.

    Examples:
        github.com/org/repo        → org/repo
        gitlab.example.com/org/repo → org/repo
        org/repo                   → org/repo  (no change)
        repo                       → repo      (no change)
    """
    if "/" not in repo:
        return repo
    first, rest = repo.split("/", 1)
    if "." in first:
        return rest
    return repo


async def _resolve_definition_files(
    query: str,
    project_scope: "ProjectScope | None",
    *,
    zoekt_repos: set[str] | None = None,
) -> set[str]:
    """Resolve the definition file(s) for a symbol query.

    Resolution strategies (in order):
    1. Neptune resolve_symbol() — when Neptune is available and repos are known.
    2. Code-index.json from S3 — scope-less fallback that works even when project
       scope doesn't resolve (#3375). Derives candidate repos from the Zoekt hits.

    Best-effort: returns an empty set if resolution fails for any reason.
    This ensures no regression — search falls through to filename-relevance ranking.
    """
    # Determine repo scope: prefer project_scope, fall back to zoekt-derived repos
    repos_to_check: list[str] = []
    if project_scope and project_scope.repo_names:
        repos_to_check = list(project_scope.repo_names)
    elif zoekt_repos:
        # Scope-less path (#3375): use repos derived from Zoekt hits
        repos_to_check = list(zoekt_repos)

    if not repos_to_check:
        return set()

    # Strategy 1: Neptune (when available)
    definition_files = _resolve_via_neptune(query, repos_to_check)
    if definition_files:
        return definition_files

    # Strategy 2: Code-index.json from S3 (scope-less fallback, #3375)
    # Reuses the same load_code_index() that the understand verb's fallback uses.
    definition_files = await _resolve_via_code_index(query, repos_to_check)
    return definition_files


def _resolve_via_neptune(query: str, repos_to_check: list[str]) -> set[str]:
    """Attempt definition resolution via Neptune graph database.

    Returns empty set if Neptune is unavailable or finds nothing.
    """
    from . import neptune_client

    if not neptune_client.neptune_enabled():
        return set()

    if not neptune_client.neptune_available():
        return set()

    definition_files: set[str] = set()
    for repo in repos_to_check:
        resolved_repo = neptune_client.resolve_repo_name(repo)
        try:
            symbols = neptune_client.resolve_symbol(resolved_repo, query)
            for sym in symbols:
                file_path = sym.get("file", "")
                if file_path:
                    definition_files.add(file_path)
        except Exception:
            log.debug("Neptune definition resolution failed for %s in %s", query, repo)

    return definition_files


async def _resolve_via_code_index(query: str, repos_to_check: list[str]) -> set[str]:
    """Resolve definition files using code-index.json from S3.

    Loads each repo's code-index and searches for exact symbol name matches.
    This path works without Neptune and without project scope resolution (#3375).
    """
    from .structural_backend import _normalize_symbol, load_code_index

    if state.s3_client is None or not config.s3_bucket:
        return set()

    # Normalize query for case-insensitive matching
    query_lower = query.lower()

    definition_files: set[str] = set()
    for repo in repos_to_check:
        try:
            index_data = await load_code_index(
                repo,
                s3_client=state.s3_client,
                bucket=config.s3_bucket,
                prefix=config.code_index_s3_prefix,
            )
            if not index_data:
                continue

            # Search definitions (supports both 'definitions' and 'symbols' keys)
            symbols = index_data.get("definitions", []) or index_data.get("symbols", [])
            for defn in symbols:
                normalized = _normalize_symbol(defn)
                symbol_name = normalized.get("symbol", "")
                # Exact match (case-insensitive) for the symbol name
                if symbol_name.lower() == query_lower:
                    file_path = normalized.get("file", "")
                    if file_path:
                        # Prefix with repo name for cross-repo uniqueness
                        # (matches the file format in Zoekt results: "repo/path")
                        full_path = f"{repo}/{file_path}" if "/" not in file_path[:3] else file_path
                        definition_files.add(full_path)
                        # Also add without repo prefix for matching against
                        # deduped results that may use either format
                        definition_files.add(file_path)
        except Exception:
            log.debug("Code-index definition resolution failed for %s in %s", query, repo)

    return definition_files


def _synthesize_definition_entry(
    file_path: str,
    query: str,
    definition_files: set[str],
    zoekt_repos: set[str] | None = None,
) -> dict[str, Any] | None:
    """Synthesize a Zoekt-shaped result entry for a resolved definition file.

    Creates a result dict with the same shape as entries in ``deduped``
    (repo_id, file, line, content, match_type) so downstream consumers
    (scorers, formatters) treat injected results identically to Zoekt hits.

    Returns None if file_path is empty or can't determine a valid entry.
    (#3451: injection for definition files absent from Zoekt candidates)
    """
    if not file_path:
        return None

    # Determine repo_id: if file_path contains a slash with an org prefix
    # (e.g., "volatilityfoundation/volatility3/framework/..."), use the first
    # two segments. Otherwise, use the first zoekt_repo that the path belongs to.
    repo_id = ""
    if zoekt_repos:
        for repo in zoekt_repos:
            if file_path.startswith(f"{repo}/"):
                repo_id = repo
                file_path = file_path[len(repo) + 1 :]
                break
        if not repo_id:
            # Take first available repo (best-effort)
            repo_id = next(iter(sorted(zoekt_repos)), "")

    return {
        "repo_id": repo_id,
        "file": file_path,
        "line": 0,
        "content": f"[definition of {query}]",
        "match_type": "exact",
    }


def _definition_boosted_score(file_path: str, query: str, definition_files: set[str]) -> int:
    """Score a file combining definition-boost with filename relevance.

    If the file is a known definition file for the queried symbol, it gets
    score 200 (above all filename-relevance tiers). Otherwise, delegates to
    _file_relevance_score().
    """
    if definition_files and file_path in definition_files:
        return 200
    return _file_relevance_score(file_path, query)


def _file_relevance_score(file_path: str, query: str) -> int:
    """Score a file's relevance to the query based on filename proximity.

    Higher score = more relevant. Used to re-rank search results so that
    implementation files (whose names match the query) rank above files that
    merely reference the query term in their content.

    Scoring tiers:
      100 — exact filename match (query IS the filename)
       80 — query appears literally in the file path
       70 — query appears in the filename portion
       60 — normalized match (e.g., "ContentRouter" matches "content_router.py")
       50 — path component prefix match (e.g., "humanize" → "human/" dir)
        0 — no filename relevance signal (default)
    """
    query_lower = query.lower()
    file_lower = file_path.lower()

    # Normalize: strip separators for fuzzy matching
    query_normalized = re.sub(r"[-_./]", "", query_lower)
    file_normalized = re.sub(r"[-_./]", "", file_lower)

    # Get just the filename
    filename = file_path.split("/")[-1].lower()
    filename_stem = filename.rsplit(".", 1)[0] if "." in filename else filename

    # Tier 100: exact filename or stem match
    if query_lower == filename or query_lower == filename_stem:
        return 100

    # Tier 80: query appears literally in file path
    if query_lower in file_lower:
        return 80

    # Tier 70: query in filename
    if query_lower in filename:
        return 70

    # Tier 60: normalized match (ContentRouter → contentrouter in contentrouter.py)
    if query_normalized in file_normalized:
        return 60

    # Tier 50: path component prefix match (humanize → human)
    # Require overlap to be at least 60% of query length to avoid false boosts
    path_parts = re.split(r"[-_./]", file_lower)
    for pp in path_parts:
        if pp and len(pp) >= 4:
            if query_lower.startswith(pp) and len(pp) / len(query_lower) >= 0.6:
                return 50
            if pp.startswith(query_lower) and len(query_lower) >= 4:
                return 50

    return 0


# ---------------------------------------------------------------------------
# Mount native MCP (Streamable HTTP) sub-app — Issue #1602
# ---------------------------------------------------------------------------
# Placed at module bottom to avoid circular import: mcp_app imports TOOLS and
# _dispatch_tool from this module, so this module must be fully defined first.

from .mcp_app import get_mcp_app  # noqa: E402

app.mount("/mcp", get_mcp_app())
