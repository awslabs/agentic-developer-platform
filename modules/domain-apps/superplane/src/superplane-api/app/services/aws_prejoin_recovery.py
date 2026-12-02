"""Fresh claim-bound AWS reads through SkyPilot's refreshable provider identity."""

import httpx
from superplane_executor.aws_hybrid_backend import COLLECTIONS, AWSHybridBackend
from superplane_executor.aws_prejoin_recovery import read, require
from superplane_executor.skypilot import SkyPilot

from app.config import settings


async def inventory(request, body):
    from app.routers.controller_recovery import claim_context, composition, permitted
    from app.routers.heartbeat import _authenticated_submitter

    owner = composition(request)

    async def current():
        permitted(await _authenticated_submitter(request), body.claim.org_id)
        operation, _, _ = await claim_context(request, body.claim)
        require(operation.request.parameters["allocation_id"] == body.allocation_id)
        return await read(
            operation_id=body.claim.operation_id,
            org_id=body.claim.org_id,
            workspace_id=body.claim.workspace_id,
            operation_connect=owner.operation_connect,
            domain_connect=owner.domain_connect,
        )

    original = await current()

    async def authorize():
        require(await current() == original)

    # The backend owns its ordinary renewable web-identity credentials. Recovery
    # obtains observations only: no issue execution token, Product broker session,
    # environment credentials or devbox role is forwarded to it.
    sky = SkyPilot(
        settings.superplane_direct_skypilot_url,
        settings.superplane_direct_skypilot_token_file,
        client=httpx.AsyncClient(timeout=10, trust_env=False, follow_redirects=False),
    )
    backend = AWSHybridBackend.from_plan(sky, original["plan"], authorize)
    try:
        await backend.identity()
        await authorize()
        status = await backend.hybrid_action_status(
            original["metadata"]["steps"]["wireguard-node-0"]["handle"]
        )
        require(status["status"] == "FAILED")
        await authorize()
        require(await sky.status(original["journal"][2]["request_id"]) == "FAILED")
        await authorize()
        result = await backend.inventory(
            original["scope"], original["metadata"]["retention"]
        )
        require(result["retention"] == original["metadata"]["retention"])
        observation = result["observation"]
        # This narrow closure supports only complete exact original absence.
        # Present/unknown/new handles retain the original operation and budget.
        require(all(not observation[collection] for collection in COLLECTIONS))
        await authorize()
        return {
            "complete": True,
            "resources": [
                {
                    **{
                        key: row[key]
                        for key in (
                            "resource_id",
                            "provider",
                            "provider_reference",
                            "kind",
                            "operation_keys",
                        )
                    },
                    "presence": "absent",
                    "provider_state": None,
                    "detail": "fresh exact AWS allocation absence",
                }
                for row in original["resources"]
            ],
        }
    finally:
        await sky.aclose()
