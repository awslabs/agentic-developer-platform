"""Product API for native custom SRE review setup and bounded schedules."""

import re

from fastapi import APIRouter, Depends, Header, HTTPException, Response

from l5_services.devops.operational_reviews import OperationalReviewDefinition, OperationalReviewSchedule


def create_operational_review_router(backend_dependency):
    router = APIRouter()
    prefix = "/bindings/{binding_id}/operational-reviews"

    def check(service_id, response, *, key=None, etag=None, write=False):
        response.headers["Cache-Control"] = "no-store"
        if service_id != "devops":
            raise HTTPException(404, detail={"code": "not_found"})
        if write and (not key or not etag):
            raise HTTPException(428, detail={"code": "precondition_required"})
        if key is not None and re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key) is None:
            raise HTTPException(422, detail={"code": "validation_error"})

    @router.get(prefix)
    async def list_reviews(product_id: str, project_id: str, service_id: str, binding_id: str,
                           response: Response, backend=Depends(backend_dependency)):
        check(service_id, response)
        return await backend.devops_operational_reviews("list", product_id, project_id, binding_id)

    @router.post(prefix)
    async def create_review(product_id: str, project_id: str, service_id: str, binding_id: str,
                            body: OperationalReviewDefinition, response: Response,
                            idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
                            if_match: str | None = Header(None, alias="If-Match"), backend=Depends(backend_dependency)):
        check(service_id, response, key=idempotency_key, etag=if_match, write=True)
        return await backend.devops_operational_reviews("create", product_id, project_id, binding_id,
                                                        body.model_dump(), idempotency_key, if_match)

    @router.post(prefix + "/{review_id}/reconcile")
    async def reconcile_review(product_id: str, project_id: str, service_id: str, binding_id: str,
                               review_id: str, response: Response, backend=Depends(backend_dependency)):
        check(service_id, response)
        return await backend.devops_operational_reviews("reconcile_definition", product_id, project_id, binding_id, review_id)

    @router.post(prefix + "/{review_id}/runs")
    async def schedule_review(product_id: str, project_id: str, service_id: str, binding_id: str,
                              review_id: str, body: OperationalReviewSchedule, response: Response,
                              idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
                              if_match: str | None = Header(None, alias="If-Match"), backend=Depends(backend_dependency)):
        check(service_id, response, key=idempotency_key, etag=if_match, write=True)
        return await backend.devops_operational_reviews("schedule", product_id, project_id, binding_id, review_id,
                                                        body.model_dump(mode="json"), idempotency_key, if_match)

    @router.post(prefix + "/{review_id}/runs/{run_id}/reconcile")
    async def reconcile_run(product_id: str, project_id: str, service_id: str, binding_id: str,
                            review_id: str, run_id: str, response: Response, backend=Depends(backend_dependency)):
        check(service_id, response)
        return await backend.devops_operational_reviews("reconcile_run", product_id, project_id, binding_id, review_id, run_id)

    return router
