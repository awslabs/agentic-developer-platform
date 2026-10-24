"""Foundation probes only; internal routes deny before reading caller payloads.

The next connection-lifecycle story supplies authenticated observation and
admission consumers. There is no implicit enablement, vendor fallback, generic
proxy or credential lookup in this foundation.
"""

import os
import re

from adp_tools.adapter_contracts import ObserveRequest, contract_metadata
from fastapi import FastAPI, Request
from starlette.responses import JSONResponse

from tool_adapters.config import AdapterConfiguration, ConfigurationError, load_configuration
from tool_adapters.observation import observe


def create_app(configuration: AdapterConfiguration | None = None, *, source_revision: str | None = None) -> FastAPI:
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    metadata = {"service": "adp-tool-adapters", **contract_metadata()}
    valid_source = isinstance(source_revision, str) and re.fullmatch(r"[0-9a-f]{40}", source_revision) is not None
    ready = configuration is not None and valid_source and configuration.release.source_revision == source_revision

    @app.get("/healthz", include_in_schema=False)
    async def health():
        return JSONResponse({"status": "ok", **metadata}, headers={"Cache-Control": "no-store"})

    @app.get("/contract", include_in_schema=False)
    async def contract():
        # Operational metadata only: no provider catalogue, configuration,
        # owner/site references, assertions, or dynamic capability claim.
        return JSONResponse(metadata, headers={"Cache-Control": "no-store"})

    @app.get("/readyz", include_in_schema=False)
    async def readiness():
        return JSONResponse(
            {
                "status": "ready" if ready else "unavailable",
                "mode": configuration.mode if ready else "foundation",
                "execution_enabled": False,
                **metadata,
            },
            status_code=200 if ready else 503,
            headers={"Cache-Control": "no-store"},
        )

    if ready and configuration.mode == "observation":

        @app.post("/internal/v1/tool-adapters/observe")
        async def observe_route(body: ObserveRequest, request: Request):
            result = await observe(body, request, configuration)
            return JSONResponse(result.model_dump(mode="json"), headers={"Cache-Control": "no-store"})

    @app.api_route("/internal/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
    async def refused(path: str):
        return JSONResponse(
            {"error": "adapter_authority_required"}, status_code=403, headers={"Cache-Control": "no-store"}
        )

    return app


def application() -> FastAPI:
    try:
        configuration = load_configuration(os.environ.get("ADP_TOOL_ADAPTER_CONFIG"))
    except ConfigurationError:
        # Keep health available for diagnostics, but never report readiness for
        # malformed/stale protected configuration or echo its contents.
        configuration = None
    return create_app(configuration, source_revision=os.environ.get("ADP_ADAPTER_SOURCE_REVISION"))
