"""Private worker entry point for committed, grant-checked dataset publication."""

import re
from concurrent.futures import ThreadPoolExecutor

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from insights.datasets import catalog, publisher, story_trace
from publication_refresh import refresh
from story_trace import source_grants


class Publication(BaseModel):
    tenant_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    product_id: str = Field(min_length=1)
    admission_ids: list[str] = Field(min_length=1, max_length=100)
    generation: int = Field(ge=1)
    include_history: bool = False


class RefreshScope(BaseModel):
    tenant_id: str = Field(min_length=1)
    project_id: str = Field(min_length=1)
    product_id: str = Field(min_length=1)


def dataset_router(authority, sink, *, enabled):
    router = APIRouter()

    def authorizers(scope, token, actor):
        def authorize_admissions(admission_ids):
            sources = set()
            def load(admission_id):
                return (admission_id, sink.upload_session(scope.tenant_id, scope.project_id, admission_id),
                        sink.upload_manifest(scope.tenant_id, scope.project_id, admission_id))
            with ThreadPoolExecutor(max_workers=8) as executor:
                loaded = list(executor.map(load, admission_ids))
            for admission_id, session, committed in loaded:
                if (not session or not committed or session[0].get("product_id") != scope.product_id
                        or any(document.get("tenant_id") != scope.tenant_id
                               or document.get("project_id") != scope.project_id
                               for document in (session[0], committed[0]))
                        or committed[0].get("receipt", {}).get("state") != "admitted"
                        or committed[0]["receipt"].get("admission_id") != admission_id):
                    raise ValueError("committed admission for product required")
                sources.update(committed[0]["sources"])
            return bool(sources) and not sources.intersection(("adp.profile", "adp.catalog")) and source_grants(
                authority, token, actor, scope.tenant_id, scope.project_id, scope.product_id, sources)

        def authorized(manifest):
            if any(manifest[field] != getattr(scope, field)
                   for field in ("tenant_id", "project_id", "product_id")):
                return False
            return authorize_admissions([item["admission_id"] for item in manifest["inputs"]])

        return authorize_admissions, authorized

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
            authorize_admissions, authorized = authorizers(payload, token, actor)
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
        except publisher.CapacityError:
            raise HTTPException(503, detail="dataset_refresh_pending") from None
        except ValueError:
            raise HTTPException(422, detail="invalid_dataset") from None

    @router.post("/internal/v2/datasets/refresh")
    def refresh_dataset(scope: RefreshScope, authorization: str | None = Header(default=None)):
        if not enabled():
            raise HTTPException(403, detail="dataset_publication_disabled")
        try:
            token, actor = authority.authenticate(authorization)
            if (actor["org_id"] != scope.tenant_id or not authority.grant(
                    token, actor, scope.tenant_id, scope.project_id, scope.product_id, "adp.profile")):
                raise PermissionError("dataset scope denied")
            _, authorized = authorizers(scope, token, actor)
            return refresh(sink, tenant_id=scope.tenant_id, project_id=scope.project_id,
                           product_id=scope.product_id, authorized=authorized)
        except PermissionError:
            raise HTTPException(403, detail="access_denied") from None
        except publisher.CapacityError:
            raise HTTPException(503, detail="dataset_refresh_pending") from None
        except ValueError:
            raise HTTPException(422, detail="invalid_dataset") from None

    return router
