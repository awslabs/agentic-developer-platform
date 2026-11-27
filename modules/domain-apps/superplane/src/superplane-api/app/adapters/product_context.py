"""Read current Product/project visibility through the existing Gateway API."""

import httpx
from urllib.parse import quote

from app.adapters.product_aws_session import refusal, trusted_origin
from app.config import settings


async def product_context(token, product_id, project_id=None):
    if not isinstance(token, str) or not token.startswith("Bearer "):
        raise refusal(401, "authentication_required", "Bearer login is required")
    if not isinstance(product_id, str) or not 0 < len(product_id) <= 255:
        raise refusal(422, "product_required", "Select a Product")
    if project_id is not None and (
        not isinstance(project_id, str) or not 0 < len(project_id) <= 255
    ):
        raise refusal(422, "project_required", "Select a valid Project")
    origin = trusted_origin(settings.adp_gateway_public_url)
    cursor, seen = None, set()
    try:
        async with httpx.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            timeout=settings.adp_vault_timeout_seconds,
        ) as client:
            if project_id is not None:
                response = await client.get(
                    origin
                    + "/v1/products/"
                    + quote(product_id, safe="")
                    + "/projects/"
                    + quote(project_id, safe=""),
                    headers={"Authorization": token},
                )
                if response.status_code != 200 or len(response.content) > 65536:
                    raise refusal(
                        403 if response.status_code in {401, 403, 404} else 503,
                        "product_access_unavailable",
                        "Current Product access is unavailable",
                    )
                selected = response.json()
                if not isinstance(selected, dict) or (
                    selected.get("product_id"),
                    selected.get("project_id"),
                ) != (product_id, project_id):
                    raise ValueError()
                return {"product_id": product_id, "project_id": project_id}
            for _ in range(20):
                response = await client.get(
                    origin + "/v1/products",
                    params={"cursor": cursor} if cursor else None,
                    headers={"Authorization": token},
                )
                if response.status_code != 200 or len(response.content) > 65536:
                    raise refusal(
                        403 if response.status_code in {401, 403, 404} else 503,
                        "product_access_unavailable",
                        "Current Product access is unavailable",
                    )
                data = response.json()
                if not isinstance(data, dict) or not isinstance(
                    data.get("items"), list
                ):
                    raise ValueError()
                product = next(
                    (
                        item
                        for item in data["items"]
                        if isinstance(item, dict) and item.get("id") == product_id
                    ),
                    None,
                )
                if product is not None:
                    selected = project_id or product.get("base_project_id")
                    if not isinstance(selected, str) or selected not in product.get(
                        "project_ids", []
                    ):
                        raise refusal(
                            404, "project_not_found", "Project is unavailable"
                        )
                    return {"product_id": product_id, "project_id": selected}
                cursor = data.get("next_cursor")
                if not cursor:
                    raise refusal(404, "product_not_found", "Product is unavailable")
                if not isinstance(cursor, str) or cursor in seen:
                    raise ValueError()
                seen.add(cursor)
    except (httpx.HTTPError, ValueError, TypeError):
        raise refusal(
            503, "product_access_unavailable", "Current Product access is unavailable"
        ) from None
    raise refusal(503, "product_access_unavailable", "Product discovery is incomplete")
