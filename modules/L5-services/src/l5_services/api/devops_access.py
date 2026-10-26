"""Browser-only native DevOps access on the shared binding API."""

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field


class BrowserLaunchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    configuration_revision: int = Field(ge=1)


def create_devops_access_router(backend_dependency):
    router = APIRouter()

    @router.post("/bindings/{binding_id}/browser-launch", operation_id="launchNativeBrowser")
    async def launch_native_browser(product_id: str, project_id: str, service_id: str,
                                    binding_id: str, request: Request, response: Response,
                                    authorization: str | None = Header(None),
                                    backend=Depends(backend_dependency)):
        response.headers["Cache-Control"] = "no-store"
        response.headers["Referrer-Policy"] = "no-referrer"
        if service_id != "devops":
            raise HTTPException(404, detail={"code": "not_found"})
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, detail={"code": "session_required"})
        payload = bytearray()
        async for chunk in request.stream():
            payload.extend(chunk)
            if len(payload) > 256:
                raise HTTPException(413, detail={"code": "request_too_large"})
        try:
            body = BrowserLaunchInput.model_validate_json(bytes(payload))
        except ValueError:
            raise HTTPException(422, detail={"code": "validation_error"}) from None
        return await backend.launch_browser(product_id, project_id, binding_id, body.configuration_revision, request)

    return router
