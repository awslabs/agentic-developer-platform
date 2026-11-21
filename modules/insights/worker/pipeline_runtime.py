"""Receive bounded sealed exports under current Gateway publication authority."""

import json
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request as URLRequest, urlopen

from fastapi import APIRouter, Header, HTTPException, Request

from insights.pipelines import publisher


def pipeline_router(gateway_url, storage, bucket, opener=urlopen):
    origin = urlsplit(gateway_url)
    if (
        origin.scheme != "https"
        or not origin.netloc
        or origin.username
        or origin.password
        or origin.query
        or origin.fragment
    ):
        raise ValueError("Gateway publication authority requires HTTPS")
    router = APIRouter()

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
            scope = current()
            if (
                scope["tenant_id"] != tenant_id
                or not scope["receipt"]["batch_id"]
                or len(scope["source_keys"]) != 2
            ):
                raise PermissionError("publication scope changed")
            payload = bytearray()
            async for chunk in request.stream():
                payload.extend(chunk)
                if len(payload) > publisher.MAX_BATCH_BYTES + 8192:
                    raise ValueError("sealed export exceeds batch limit")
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
            )
            pending, _ = publisher._document(
                storage,
                bucket,
                f"pipelines/v1/{tenant_id}/{scope['project_id']}/pending.json",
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
                )
            prefix = f"pipelines/v1/{tenant_id}/{scope['project_id']}/datasets/{version}/manifest.json"
            manifest = json.loads(
                storage.get_object(Bucket=bucket, Key=prefix)["Body"].read()
            )
            pointer = publisher.publish_version(
                storage, bucket, manifest=manifest, authorize=authorized
            )
            return {"dataset_version": pointer["dataset_version"]}
        except PermissionError as error:
            raise HTTPException(403, detail="publication_unauthorized") from error
        except (ValueError, KeyError, TypeError, StopIteration) as error:
            raise HTTPException(422, detail="invalid_sealed_export") from error

    return router
