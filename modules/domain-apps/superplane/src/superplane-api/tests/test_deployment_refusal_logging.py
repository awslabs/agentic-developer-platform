"""Native deployment refusals retain their reason without logging request bodies."""

import logging

from fastapi import APIRouter, FastAPI, Request
from fastapi.testclient import TestClient

from app.routers.proxy import DeploymentRoute
from app.services.provisioning import ProvisioningRefused


def test_refusal_status_is_unchanged_and_reason_is_logged(caplog):
    app = FastAPI()
    router = APIRouter(route_class=DeploymentRoute)

    @router.post("/deployments")
    async def refused(request: Request):
        raise ProvisioningRefused("original request does not match its approval")

    app.include_router(router)
    with caplog.at_level(logging.WARNING, logger="app.routers.proxy"):
        response = TestClient(app).post(
            "/deployments", json={"private": "DO-NOT-LOG-BODY"}
        )
    assert response.status_code == 409
    assert response.json()["detail"] == "original request does not match its approval"
    assert "original request does not match its approval" in caplog.text
    assert "path=/deployments" in caplog.text
    assert "DO-NOT-LOG-BODY" not in caplog.text
