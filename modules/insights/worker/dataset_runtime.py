"""Private worker entry point for committed, grant-checked dataset publication."""

import re

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from insights.datasets import catalog, publisher, story_trace


class Publication(BaseModel):
    tenant_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    product_id: str = Field(min_length=1)
    admission_ids: list[str] = Field(min_length=1, max_length=100)
    generation: int = Field(ge=1)
    include_history: bool = False


def dataset_router(authority, sink, *, enabled):
    router = APIRouter()

    @router.post("/internal/v2/datasets/publish")
    def publish_dataset(payload: Publication, authorization: str | None = Header(default=None)):
        if not enabled():
            raise HTTPException(403, detail="dataset_publication_disabled")
        try:
            token, actor = authority.authenticate(authorization)
            if (actor["org_id"] != payload.tenant_id or
                    any(not re.fullmatch(r"[0-9a-f]{64}", admission_id)
                        for admission_id in payload.admission_ids)):
                raise PermissionError("dataset scope denied")
            def authorize_admissions(admission_ids):
                sources = set()
                for admission_id in admission_ids:
                    session = sink.upload_session(payload.tenant_id, payload.project_id, admission_id)
                    committed = sink.upload_manifest(payload.tenant_id, payload.project_id, admission_id)
                    if (not session or not committed or session[0].get("product_id") != payload.product_id
                            or any(document.get("tenant_id") != payload.tenant_id
                                   or document.get("project_id") != payload.project_id
                                   for document in (session[0], committed[0]))
                            or committed[0].get("receipt", {}).get("state") != "admitted"
                            or committed[0]["receipt"].get("admission_id") != admission_id):
                        raise ValueError("committed admission for product required")
                    sources.update(committed[0]["sources"])
                return bool(sources) and all(
                    source not in ("adp.profile", "adp.catalog") and authority.grant(
                        token, actor, payload.tenant_id, payload.project_id, payload.product_id, source)
                    for source in sources)

            def authorized(manifest):
                if any(manifest[field] != getattr(payload, field)
                       for field in ("tenant_id", "project_id", "product_id")):
                    return False
                return authorize_admissions([item["admission_id"] for item in manifest["inputs"]])

            if not authorize_admissions(payload.admission_ids):
                raise PermissionError("dataset source grant denied")
            publisher.reconcile(sink.client, sink.bucket, sink,
                                tenant_id=payload.tenant_id, project_id=payload.project_id,
                                product_id=payload.product_id, authorize=authorized)
            builder = story_trace if payload.include_history else catalog
            content, manifest = builder.build(
                sink.client, sink.bucket, sink, tenant_id=payload.tenant_id,
                project_id=payload.project_id, product_id=payload.product_id,
                admission_ids=payload.admission_ids, generation=payload.generation)
            publisher.store_dataset(sink.client, sink.bucket, sink, content=content, manifest=manifest)
            return publisher.publish(sink.client, sink.bucket, sink, manifest=manifest, authorize=authorized)
        except PermissionError:
            raise HTTPException(403, detail="access_denied") from None
        except ValueError:
            raise HTTPException(422, detail="invalid_dataset") from None

    return router
