"""Temporary, bearer-bound Product AWS sessions through the existing Gateway."""

import asyncio
import json as json_module
import re
from urllib.parse import quote, urlsplit

import httpx
from fastapi import HTTPException

from app.config import settings


def refusal(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {"code": code, "message": message, "checks": []})


def trusted_origin(value: str) -> str:
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme == "https"
            and parsed.hostname
            and parsed.port != 0
            and parsed.username is None
            and parsed.password is None
            and parsed.path in {"", "/", "/api", "/api/"}
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        raise refusal(
            503, "gateway_unavailable", "Trusted Gateway origin is unavailable"
        )
    return value.rstrip("/")


async def product_session(token, body):
    if (
        not isinstance(token, str)
        or not token.startswith("Bearer ")
        or not token[7:].strip()
    ):
        raise refusal(401, "authentication_required", "Bearer login is required")
    if not settings.adp_gateway_public_url:
        raise refusal(
            503, "gateway_unavailable", "Trusted Gateway origin is unavailable"
        )
    origin = trusted_origin(settings.adp_gateway_public_url)
    deadline = (
        asyncio.get_running_loop().time()
        + settings.superplane_registration_timeout_seconds
    )
    product_path = quote(body.product_id, safe="")

    async with httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        timeout=settings.adp_vault_timeout_seconds,
    ) as client:

        async def call(method, path, *, params=None, json=None):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise refusal(503, "gateway_unavailable", "Gateway request timed out")
            try:
                async with client.stream(
                    method,
                    origin + path,
                    params=params,
                    json=json,
                    headers={"Authorization": token},
                    timeout=min(remaining, settings.adp_vault_timeout_seconds),
                ) as response:
                    if response.is_redirect:
                        raise refusal(
                            503, "gateway_unavailable", "Gateway response is unusable"
                        )
                    if response.status_code != 200:
                        status = (
                            response.status_code
                            if response.status_code in {401, 403, 404, 409, 422}
                            else 503
                        )
                        code = {
                            401: "authentication_required",
                            403: "product_access_denied",
                            404: "product_not_found",
                            409: "connection_conflict",
                            422: "connection_permission_denied",
                        }.get(status, "gateway_unavailable")
                        raise refusal(
                            status, code, "Product credential request was refused"
                        )
                    content = bytearray()
                    async for chunk in response.aiter_bytes():
                        content.extend(chunk)
                        if (
                            len(content) > 65536
                            or asyncio.get_running_loop().time() > deadline
                        ):
                            raise refusal(
                                503,
                                "gateway_unavailable",
                                "Gateway response is unusable",
                            )
            except httpx.HTTPError:
                raise refusal(
                    503, "gateway_unavailable", "Gateway request failed"
                ) from None
            try:
                return json_module.loads(content)
            except ValueError:
                raise refusal(
                    503, "gateway_unavailable", "Gateway response is unusable"
                ) from None

        cursor = None
        for _ in range(20):
            listing = await call(
                "GET", "/v1/products", params={"cursor": cursor} if cursor else None
            )
            if not isinstance(listing, dict) or not isinstance(
                listing.get("items"), list
            ):
                raise refusal(503, "gateway_unavailable", "Product list is unusable")
            product = next(
                (
                    item
                    for item in listing["items"]
                    if isinstance(item, dict) and item.get("id") == body.product_id
                ),
                None,
            )
            if product is not None:
                break
            cursor = listing.get("next_cursor")
            if not cursor:
                raise refusal(404, "product_not_found", "Product is unavailable")
        else:
            raise refusal(
                503, "gateway_unavailable", "Product list exceeds registration limit"
            )

        project_id = body.project_id or product.get("base_project_id")
        if (
            not isinstance(product.get("project_ids"), list)
            or not isinstance(project_id, str)
            or not 0 < len(project_id) <= 255
            or project_id not in product["project_ids"]
        ):
            raise refusal(404, "project_not_found", "Project is unavailable")
        connections = await call(
            "GET", f"/auth/credentials/aws/product/{product_path}/connections"
        )
        if not isinstance(connections, list):
            raise refusal(503, "gateway_unavailable", "Connection list is unusable")
        selected_reference = body.credential_reference_id
        if selected_reference is None:
            # Management placement already supplies its installed account/cluster;
            # reuse the Product's existing connection instead of another setup map.
            candidates = [
                item
                for item in connections
                if isinstance(item, dict)
                and isinstance(item.get("scopes"), dict)
                and item["scopes"].get("account_id") == body.aws_account_id
                and item.get("service") == "aws"
                and item.get("credential_type") == "aws_role"
            ]
            exact = [
                item
                for item in candidates
                if item["scopes"].get("purpose") == "superplane"
                and item["scopes"].get("superplane_cluster_name") == body.cluster_name
                and item["scopes"].get("superplane_region") == body.region
            ]
            candidates = exact or [
                item
                for item in candidates
                if item["scopes"].get("purpose", "general") == "general"
            ]
            if len(candidates) != 1:
                raise refusal(
                    409,
                    "management_connection_selection_required",
                    "Select one Product AWS connection for the management cluster",
                )
            selected_reference = candidates[0].get("id")
        connection_path = quote(str(selected_reference), safe="")
        connection = next(
            (
                item
                for item in connections
                if isinstance(item, dict) and item.get("id") == str(selected_reference)
            ),
            None,
        )
        if connection is None:
            raise refusal(404, "connection_not_found", "Connection is unavailable")
        scopes = connection.get("scopes")
        if (
            connection.get("service") != "aws"
            or connection.get("credential_type") != "aws_role"
            or connection.get("scope") != "product"
            or connection.get("product_id") != body.product_id
            or not isinstance(scopes, dict)
            or scopes.get("account_id") != body.aws_account_id
            or not isinstance(scopes.get("role_arn"), str)
            or not re.fullmatch(
                rf"arn:aws:iam::{body.aws_account_id}:role/"
                r"(?:[A-Za-z0-9+=,.@_-]+/)*[A-Za-z0-9+=,.@_-]+",
                scopes["role_arn"],
            )
        ):
            raise refusal(
                422,
                "unsupported_connection",
                "Product AWS role connection does not match the target account",
            )
        session = await call(
            "POST",
            f"/auth/credentials/aws/product/{product_path}/connections/{connection_path}/session",
            json={"project_id": project_id},
        )
        if not isinstance(session, dict) or not all(
            isinstance(session.get(key), str) and session[key]
            for key in (
                "access_key_id",
                "secret_access_key",
                "session_token",
                "expiration",
            )
        ):
            raise refusal(503, "gateway_unavailable", "Product session is unusable")
        return project_id, connection, session
