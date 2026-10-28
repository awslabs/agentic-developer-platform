"""Use the proposed peer Context receipt API without assuming delivery on HTTP success."""

from urllib.parse import quote

from l5_services.publication.contributions import contribution_pages, validate_receipt
from l5_services.publication.invalidation import validate_invalidation_receipt


class ContextClient:
    def __init__(self, transport, delegation_id, *, private_read_fencing=False, scope=None):
        if not delegation_id:
            raise ValueError("Context publication requires a delegation")
        if scope is not None and any(not isinstance(scope.get(field), str) or not scope[field]
                                     for field in ("tenant_id", "product_id", "project_id")):
            raise ValueError("Context delegation requires a complete scope")
        self.transport = transport
        self.delegation_id = delegation_id
        self.private_read_fencing = private_read_fencing
        self.scope = dict(scope) if scope is not None else None

    def can_publish(self, publication):
        if publication.destination != "product-context" or publication.payload.get("kind") is not None:
            return False
        return self.private_read_fencing or (publication.payload["classification"] == "public"
                                             and not publication.payload["source_refs"])

    def _headers(self, publication):
        if self.scope is not None and any(publication.payload["scope"][field] != self.scope[field]
                                          for field in ("tenant_id", "product_id", "project_id")):
            raise ValueError("Context delegation does not cover this publication")
        return {"X-L5-Delegation-ID": self.delegation_id,
                "Idempotency-Key": f"{publication.tenant_id}/{publication.result_id}/"
                                   f"{publication.result_version}/{publication.destination}/"
                                   f"{publication.schema_version}"}

    async def publish(self, publication):
        if not self.can_publish(publication):
            raise ValueError("private Context read fencing is not qualified")
        if publication.state not in {"pending", "publishing", "retry_wait"}:
            raise ValueError("publication is not eligible for delivery")
        pages = contribution_pages(publication)
        for index, payload in enumerate(pages):
            headers = self._headers(publication)
            if len(pages) > 1:
                headers["Idempotency-Key"] += f"/pages/{index}"
            response = await self.transport.post("/internal/v1/context/l5-contributions",
                                                 json=payload, headers=headers, follow_redirects=False)
            response.raise_for_status()
            if response.status_code != 202:
                return validate_receipt(publication, response.json())
        raise ValueError("Context has not admitted every claim page")

    async def read_receipt(self, publication):
        if not self.can_publish(publication):
            raise ValueError("private Context read fencing is not qualified")
        response = await self.transport.get(
            f"/internal/v1/context/l5-contributions/{quote(publication.publication_id, safe='')}",
            headers=self._headers(publication), follow_redirects=False)
        response.raise_for_status()
        return validate_receipt(publication, response.json())

    async def invalidate(self, publication):
        if publication.state != "invalidation_pending" or publication.invalidation is None:
            raise ValueError("no scoped Context invalidation is owed")
        response = await self.transport.post(
            f"/internal/v1/context/l5-contributions/{quote(publication.publication_id, safe='')}/invalidate",
            json={**publication.invalidation,
                  "invalidation_watermark": publication.invalidation_watermark},
            headers=self._headers(publication), follow_redirects=False)
        response.raise_for_status()
        return validate_invalidation_receipt(publication, response.json())


class FinopsConsumerClient:
    """A separately qualified, scoped peer for cost-only contribution delivery."""

    finops = True
    _paths = {"product-context": "/internal/v1/context/l5-cost-contributions",
              "engineering-insights": "/internal/v1/insights/l5-cost-contributions"}

    def __init__(self, transport, delegation_id, *, scope, destination, private_read_fencing=False):
        if (destination not in self._paths or not delegation_id
                or not isinstance(scope, dict)
                or any(not isinstance(scope.get(field), str) or not scope[field]
                       for field in ("tenant_id", "product_id", "project_id"))):
            raise ValueError("FinOps consumer requires a verified destination and scope")
        self.transport = transport
        self.delegation_id = delegation_id
        self.scope = dict(scope)
        self.destination = destination
        self.private_read_fencing = private_read_fencing

    def can_publish(self, publication):
        return (self.private_read_fencing and publication.destination == self.destination
                and publication.payload.get("kind") == "finops_cost_result"
                and all(publication.payload["scope"].get(field) == self.scope[field]
                        for field in ("tenant_id", "product_id", "project_id")))

    def _headers(self, publication):
        if not self.can_publish(publication):
            raise ValueError("FinOps consumer read fencing or delegation is not qualified")
        return {"X-L5-Delegation-ID": self.delegation_id,
                "Idempotency-Key": f"{publication.tenant_id}/{publication.result_id}/"
                                   f"{publication.result_version}/{publication.destination}/"
                                   f"{publication.schema_version}"}

    async def _read_projection(self, publication, headers):
        response = await self.transport.get(
            f"{self._paths[self.destination]}/{quote(publication.publication_id, safe='')}/projection",
            headers=headers, follow_redirects=False)
        if response.status_code in {404, 202}:
            raise ValueError("FinOps consumer projection is not yet readable")
        response.raise_for_status()
        projection = response.json()
        if (not isinstance(projection, dict)
                or projection.get("contribution_id") != publication.publication_id
                or projection.get("contribution_hash") != publication.contribution_hash
                or projection.get("scope") != publication.payload["scope"]
                or projection.get("result_ref") != publication.payload["result_ref"]
                or projection.get("cost") != publication.payload["cost"]
                or projection.get("evidence_refs") != publication.payload["evidence_refs"]):
            raise ValueError("FinOps consumer projection differs from the immutable result")

    async def read_receipt(self, publication):
        headers = self._headers(publication)
        response = await self.transport.get(
            f"{self._paths[self.destination]}/{quote(publication.publication_id, safe='')}",
            headers=headers, follow_redirects=False)
        response.raise_for_status()
        receipt = validate_receipt(publication, response.json())
        await self._read_projection(publication, headers)
        return receipt

    async def publish(self, publication):
        if publication.state not in {"pending", "publishing", "retry_wait"}:
            raise ValueError("publication is not eligible for delivery")
        response = await self.transport.post(
            self._paths[self.destination], json=publication.payload,
            headers=self._headers(publication), follow_redirects=False)
        response.raise_for_status()
        if response.status_code == 202:
            raise ValueError("FinOps contribution admission is pending")
        validate_receipt(publication, response.json())
        return await self.read_receipt(publication)

    async def invalidate(self, publication):
        if publication.state != "invalidation_pending" or publication.invalidation is None:
            raise ValueError("no scoped FinOps invalidation is owed")
        response = await self.transport.post(
            f"{self._paths[self.destination]}/{quote(publication.publication_id, safe='')}/invalidate",
            json={**publication.invalidation,
                  "invalidation_watermark": publication.invalidation_watermark},
            headers=self._headers(publication), follow_redirects=False)
        response.raise_for_status()
        return validate_invalidation_receipt(publication, response.json())


class TransformConsumerClient(FinopsConsumerClient):
    """Transform-only delivery, enabled only with a qualified scoped peer binding."""

    finops = False
    transform = True
    _paths = {"product-context": "/internal/v1/context/l5-transform-contributions",
              "engineering-insights": "/internal/v1/insights/l5-transform-contributions"}

    def can_publish(self, publication):
        return (self.private_read_fencing and publication.destination == self.destination
                and publication.payload.get("kind") == "transform_result"
                and all(publication.payload["scope"].get(field) == self.scope[field]
                        for field in ("tenant_id", "product_id", "project_id")))

    async def _read_projection(self, publication, headers):
        response = await self.transport.get(
            f"{self._paths[self.destination]}/{quote(publication.publication_id, safe='')}/projection",
            headers=headers, follow_redirects=False)
        if response.status_code in {404, 202}:
            raise ValueError("Transform consumer projection is not yet readable")
        response.raise_for_status()
        projection = response.json()
        if (not isinstance(projection, dict)
                or projection.get("contribution_id") != publication.publication_id
                or projection.get("contribution_hash") != publication.contribution_hash
                or any(projection.get(field) != publication.payload[field] for field in (
                    "scope", "result_ref", "result", "goal", "source_refs", "evidence_refs"))):
            raise ValueError("Transform consumer projection differs from the immutable result")
