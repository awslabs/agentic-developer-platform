"""SkyPilot 0.14.3 REST transport; no SDK pickle decoding or launch retries."""

import asyncio
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from harness_jobs.identity import OperationRefused

from .authority import read_token

REQUEST_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class SkyPilot:
    def __init__(self, origin, token_file, client=None):
        url = urlsplit(origin)
        if (
            url.username
            or url.password
            or url.query
            or url.fragment
            or url.path not in ("", "/")
            or not url.hostname
            or not (
                url.scheme == "https"
                or (
                    url.scheme == "http" and url.hostname.endswith(".svc.cluster.local")
                )
            )
        ):
            raise ValueError("explicit private SkyPilot origin required")
        self.origin = origin.rstrip("/")
        self.token_file = Path(token_file)
        self.client = client or httpx.AsyncClient(
            timeout=60, follow_redirects=False, trust_env=False
        )

    async def request(self, method, path, **kwargs):
        try:
            response = await self.client.request(
                method,
                self.origin + path,
                headers={"Authorization": "Bearer " + read_token(self.token_file)},
                **kwargs,
            )
            if response.status_code != 200 or len(response.content) > 2**20:
                raise ValueError("provider refused or uncertain")
            return response
        except (ValueError, httpx.HTTPError):
            raise OperationRefused("SkyPilot response unavailable or refused") from None

    async def identity(self):
        return (await self.request("GET", "/internal/provider-identity")).json()

    async def submit(self, path, body):
        if path not in ("/launch", "/down", "/status"):
            raise OperationRefused("unsupported SkyPilot action")
        response = await self.request("POST", path, json=body)
        # Pinned upstream server.py middleware publishes this header. The response
        # body is JSON null; it is not the older {'request_id': ...} shape.
        request_id = response.headers.get("X-Skypilot-Request-ID", "")
        if not REQUEST_ID.fullmatch(request_id):
            raise OperationRefused("SkyPilot request handle unavailable")
        return request_id

    async def status(self, request_id):
        status = await self.status_observation(request_id)
        if status is None:
            raise OperationRefused("SkyPilot request identity unavailable")
        return status

    async def status_observation(self, request_id):
        """Read an exact request, distinguishing absent history from bad transport.

        Absence is not success or resource cleanup. Ordinary execution continues
        to use status(), which refuses it; fenced owner recovery can combine this
        observation with separate fresh, complete allocation inventory.
        """
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            raise OperationRefused("invalid SkyPilot request handle")
        try:
            results = (
                await self.request(
                    "GET",
                    "/api/status",
                    params={"request_ids": request_id, "all_status": "true"},
                )
            ).json()
        except ValueError:
            raise OperationRefused("SkyPilot request status unavailable") from None
        if results == []:
            return None
        # Prefix queries may match several requests. Require the exact full ID.
        if (
            not isinstance(results, list)
            or len(results) != 1
            or not isinstance(results[0], dict)
            or results[0].get("request_id") != request_id
        ):
            raise OperationRefused("SkyPilot request identity unavailable")
        status = results[0].get("status")
        if status not in {
            "PENDING",
            "WAITING",
            "RUNNING",
            "SUCCEEDED",
            "FAILED",
            "CANCELLED",
        }:
            raise OperationRefused("SkyPilot request status unavailable")
        return status

    async def cluster_requests_absent(self, cluster_name):
        """Observe complete exact-capacity request absence after a lost handle.

        Recovery must separately prove native cancellation, expired authority and
        fresh allocation absence. No request ID, completion or cleanup is inferred.
        """
        if not isinstance(cluster_name, str) or not re.fullmatch(
            r"sp-[0-9a-f]{31,32}", cluster_name
        ):
            raise OperationRefused("Invalid original capacity name")
        try:
            results = (
                await self.request(
                    "GET",
                    "/api/status",
                    params={"cluster_name": cluster_name, "all_status": "true"},
                )
            ).json()
        except ValueError:
            raise OperationRefused(
                "SkyPilot capacity request history unavailable"
            ) from None
        if results != []:
            raise OperationRefused("Original capacity request absence is unconfirmed")
        return True

    async def complete(self, request_id, authorize):
        # /api/get blocks behind the proxy timeout. Poll the pinned status API
        # using the durable handle, rechecking revocation before every read.
        try:
            async with asyncio.timeout(800):
                while True:
                    await authorize()
                    status = await self.status(request_id)
                    if status not in {"PENDING", "WAITING", "RUNNING"}:
                        return status == "SUCCEEDED"
                    await asyncio.sleep(5)
        except TimeoutError:
            raise OperationRefused("SkyPilot request observation timed out") from None

    async def aclose(self):
        await self.client.aclose()
