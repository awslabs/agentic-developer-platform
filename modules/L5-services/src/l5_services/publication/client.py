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
