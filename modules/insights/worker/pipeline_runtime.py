"""Receive bounded sealed exports under current Gateway publication authority."""

import asyncio
import json
import os
import re
import threading
import time
from functools import partial
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request as URLRequest, urlopen

from starlette.concurrency import run_in_threadpool

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response

from insights.pipelines import publisher, reader


def _authorized_read(storage, bucket, secret, parameters, *, gateway_url, opener, authorization, expires_at):
    from registry_runtime import GatewayAuthority

    def bounded_open(request, timeout):
        remaining = expires_at - time.monotonic()
        if remaining <= 0:
            raise reader.ReadError(503, "reader_deadline")
        return opener(request, timeout=min(timeout, remaining))

    # This isolated reader has a shared deadline and a process resource limit.
    # Keep its authority calls serial; ordinary web readers can overlap them.
    authority = GatewayAuthority(gateway_url, opener=bounded_open, concurrent_reads=False)
    try:
        token, actor = authority.authenticate(authorization)
        if actor["org_id"] != parameters["tenant_id"] or not 1 <= len(parameters["sources"]) <= 20:
            raise reader.ReadError(404, "not_found")

        def current():
            selections = []
            for encoded in parameters["sources"]:
                try:
                    selection = json.loads(encoded)
                    if (
                        not isinstance(selection, dict) or not publisher._valid_source_key(encoded, selection.get("CellID"), parameters["tenant_id"], parameters["project_id"])
                        or selection["TenantID"] != parameters["tenant_id"]
                        or selection["ProjectID"] != parameters["project_id"]
                        or selection["Tool"] not in ("gitlab", "jenkins", "github")
                        or selection["Tool"] == "github" and not re.fullmatch(r"[1-9][0-9]*", selection["Scope"])
                        or not authority.grant(
                            token, actor, parameters["tenant_id"], parameters["project_id"],
                            parameters["product_id"], selection["ConnectionID"],
                            {"record_type": "cicd_pipelines", "record_id": selection["Scope"]},
                        )
                    ):
                        return False
                    selections.append(selection)
                except (KeyError, TypeError, ValueError):
                    return False
            return len({(item["Tool"], item["ConnectionID"], item["Scope"]) for item in selections}) == len(selections) and len({item["CellID"] for item in selections}) == 1

        return reader.PipelineReader(storage, bucket, secret).read(
            **parameters, viewer_id=actor["user_id"], authorized=current
        )
    except HTTPException as error:
        raise reader.ReadError(error.status_code, error.detail) from None
    except (TimeoutError, URLError):
        raise reader.ReadError(503, "reader_deadline") from None


def pipeline_router(gateway_url, storage, bucket, opener=urlopen, *, read_gateway_url=None, sink=None, enabled=lambda: False):
    reader.query_limits()
    origin = urlsplit(gateway_url)
    if (
        (origin.scheme != "https" and gateway_url != "http://bedrockgateway.adp-gateway.svc.cluster.local")
        or not origin.netloc
        or origin.username
        or origin.password
        or origin.query
        or origin.fragment
    ):
        raise ValueError("Gateway publication authority requires HTTPS")
    router = APIRouter()

    @router.get("/internal/v1/pipelines/read")
    async def read_pipelines(
        response: Response,
        tenant_id: str,
        project_id: str,
        product_id: str,
        start: str,
        end: str,
        source: list[str] = Query(),
        limit: int = 25,
        cursor: str | None = None,
        authorization: str | None = Header(default=None),
    ):
        expires_at = time.monotonic() + reader.query_limits()["timeout"]
        cancelled = threading.Event()
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    reader.run_isolated,
                    storage,
                    bucket,
                    os.environ["INSIGHTS_PIPELINE_CURSOR_SECRET"],
                    {
                        "tenant_id": tenant_id,
                        "product_id": product_id,
                        "project_id": project_id,
                        "sources": source,
                        "start": start,
                        "end": end,
                        "limit": limit,
                        "cursor": cursor,
                    },
                    expires_at=expires_at,
                    cancelled=cancelled,
                    read_function=partial(
                        _authorized_read, gateway_url=read_gateway_url or gateway_url, opener=opener,
                        authorization=authorization, expires_at=expires_at,
                    ),
                ),
                timeout=max(0, expires_at - time.monotonic()),
            )
            if time.monotonic() >= expires_at:
                raise reader.ReadError(503, "reader_deadline")
        except KeyError:
            raise HTTPException(503, detail="feature_disabled") from None
        except TimeoutError:
            raise HTTPException(503, detail="reader_deadline") from None
        except reader.ReadError as error:
            raise HTTPException(error.status, detail=error.code) from None
        finally:
            cancelled.set()
        response.headers["Cache-Control"] = "no-store"
        return result

    @router.post("/internal/v1/pipelines/publish")
    async def publish(
        request: Request,
        tenant_id: str,
        job_id: str,
        authorization: str | None = Header(default=None),
    ):
        if (
            not authorization
            or not authorization.startswith("Bearer ")
            or len(authorization[7:]) != 43
        ):
            raise HTTPException(401, detail="publication_unauthorized")
        path = "/internal/v1/collection-jobs/{}/{}/publication-authority".format(
            quote(tenant_id, safe=""), quote(job_id, safe="")
        )

        def current():
            check = URLRequest(
                gateway_url.rstrip("/") + path,
                method="POST",
                headers={"Authorization": authorization},
            )
            try:
                with opener(check, timeout=30) as response:
                    return json.load(response)
            except (HTTPError, URLError, ValueError) as error:
                raise PermissionError("publication authority unavailable") from error

        try:
            scope = await run_in_threadpool(current)
            if (
                scope["tenant_id"] != tenant_id
                or not scope["receipt"]["batch_id"]
                or not 1 <= len(scope["source_keys"]) <= 20
            ):
                raise PermissionError("publication scope changed")
            payload = bytearray()
            async for chunk in request.stream():
                payload.extend(chunk)
                if len(payload) > publisher.MAX_BATCH_BYTES + 8192:
                    raise ValueError("sealed export exceeds batch limit")
            def publish_sync():
                body = json.loads(payload)
                pages = body["pages"]
                generation = body["generation"]
                if (
                    not isinstance(pages, list)
                    or not pages
                    or type(generation) is not int
                    or generation < 1
                    or any(
                        page["page"].get("complete") is not (index == len(pages) - 1)
                        for index, page in enumerate(pages)
                    )
                ):
                    raise ValueError("complete sealed export and generation required")
                if any(
                    item.get("observation", {}).get("source_snapshot", {}).get("generation")
                    != generation
                    for page in pages
                    for item in page["page"]["items"]
                    if "observation" in item
                ):
                    raise ValueError("sealed source generation changed")

                def authorized():
                    return current() == scope

                iterator = iter(pages)
                version = publisher.stage_completed_export(
                    fetch_page=lambda cursor, rows, size: next(iterator),
                    confirmed_receipt=lambda: scope["receipt"],
                    current_authority=authorized,
                    storage=storage,
                    bucket=bucket,
                    tenant_id=tenant_id,
                    project_id=scope["project_id"],
                    cell_id=scope["cell_id"],
                    generation=generation,
                    window=scope["window"],
                    observed_at=scope["window"]["end"],
                    source_keys=scope["source_keys"],
                    source_bindings=scope["source_bindings"],
                )
                pending, _ = publisher._document(
                    storage,
                    bucket,
                    publisher.publication_prefix(storage, bucket, tenant_id, scope["project_id"], scope["source_keys"]) + "pending.json",
                )
                if (
                    pending is not None
                    and pending.get("state") == "pending"
                    and pending.get("pointer", {}).get("dataset_version") == version
                ):
                    publisher.reconcile_pending(
                        storage,
                        bucket,
                        tenant_id=tenant_id,
                        project_id=scope["project_id"],
                        authorize=authorized,
                        sources=scope["source_keys"],
                    )
                prefix = f"pipelines/v1/{tenant_id}/{scope['project_id']}/datasets/{version}/manifest.json"
                manifest = json.loads(
                    storage.get_object(Bucket=bucket, Key=prefix)["Body"].read()
                )
                if sink is not None:
                    from pipeline_admission import admit_pipelines

                    admit_pipelines(pages, scope, sink=sink, token=authorization,
                                    authorized=authorized, enabled=enabled)
                pointer = publisher.publish_version(
                    storage, bucket, manifest=manifest, authorize=authorized
                )
                return {"dataset_version": pointer["dataset_version"]}

            return await run_in_threadpool(publish_sync)
        except PermissionError as error:
            raise HTTPException(403, detail="publication_unauthorized") from error
        except (ValueError, KeyError, TypeError, StopIteration) as error:
            raise HTTPException(422, detail="invalid_sealed_export") from error

    return router
