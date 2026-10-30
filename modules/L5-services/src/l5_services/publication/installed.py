"""Installed consumers resolve authority from each durable run, never a global tenant."""

import json
import os

from l5_services.models.publication import Publication
from l5_services.models.run import Run
from l5_services.publication.client import (
    ContextClient,
    DevopsConsumerClient,
    FinopsConsumerClient,
    TransformConsumerClient,
)

KINDS = {"security": None, "devops": "devops_result", "finops": "finops_cost_result",
         "transform": "transform_result"}
CLIENTS = {"security": ContextClient, "devops": DevopsConsumerClient,
           "finops": FinopsConsumerClient, "transform": TransformConsumerClient}


class InstalledPublicationClient:
    """A consumer binding is installed separately from native execution qualification."""

    def __init__(self, *, service_kind, destination, transport, sessions, contract):
        if service_kind not in KINDS or destination not in {
                "product-context", "engineering-insights"}:
            raise ValueError("unsupported installed publication consumer")
        expected_path = ("/internal/v1/context/l5-contributions" if service_kind == "security"
                         else CLIENTS[service_kind]._paths[destination])
        if (service_kind == "security" and destination != "product-context"
                or not isinstance(contract, dict)
                or contract.get("kind") != (KINDS[service_kind] or "security_result")
                or contract.get("schema_version") != "1.0"
                or contract.get("path") != expected_path
                or contract.get("private_read_fencing") is not True
                or not isinstance(contract.get("qualification_ref"), str)
                or not contract["qualification_ref"].strip()
                or set(contract) != {"kind", "schema_version", "path", "private_read_fencing", "qualification_ref"}):
            raise ValueError("installed consumer lacks a qualified exact peer contract")
        self.service_kind, self.destination = service_kind, destination
        self.transport, self.sessions = transport, sessions
        self.contract = dict(contract)
        self.finops = service_kind == "finops"
        self.transform = service_kind == "transform"
        self.devops = service_kind == "devops"

    def scope_conditions(self):
        kind = Publication.payload["kind"].as_string()
        return (Publication.destination == self.destination,
                kind.is_(None) if self.service_kind == "security" else kind == KINDS[self.service_kind])

    def can_invalidate(self, publication):
        scope = publication.payload.get("scope") or {}
        return (publication.destination == self.destination and publication.schema_version == "1.0"
                and publication.payload.get("kind") == KINDS[self.service_kind]
                and publication.payload.get("result_ref", {}).get("record_type") == (
                    KINDS[self.service_kind] or "security_result")
                and scope.get("tenant_id") == publication.tenant_id
                and all(isinstance(scope.get(field), str) and scope[field]
                        for field in ("tenant_id", "product_id", "project_id")))

    def can_publish(self, publication):
        return self.can_invalidate(publication) and publication.invalidation_watermark == 0

    async def _client(self, publication):
        if not self.can_invalidate(publication):
            raise ValueError("publication belongs to another service or destination")
        async with self.sessions() as session:
            run = await session.get(Run, (publication.tenant_id, publication.payload["run_id"]))
            scope = publication.payload["scope"]
            expected_sources = ((run.manifest or {}).get("sources")
                                if run is not None and self.service_kind == "devops"
                                and run.input.get("capability") == "release_readiness"
                                else run.input.get("sources", []) if run is not None else None)
            if (run is None or run.service_id != self.service_kind
                    or any(scope[field] != getattr(run, field)
                           for field in ("tenant_id", "product_id", "project_id"))
                    or not isinstance(run.admission, dict) or run.admission.get("scope") != scope
                    or not run.admission.get("delegation_id")
                    or ("source_refs" in publication.payload
                        and expected_sources != publication.payload["source_refs"])):
                raise ValueError("publication does not match durable Product work")
            delegation = run.admission["delegation_id"]
        kwargs = {"scope": {key: scope[key] for key in ("tenant_id", "product_id", "project_id")},
                  "private_read_fencing": True}
        if self.service_kind != "security":
            kwargs["destination"] = self.destination
        return CLIENTS[self.service_kind](self.transport, delegation, **kwargs)

    async def publish(self, publication):
        return await (await self._client(publication)).publish(publication)

    async def read_receipt(self, publication):
        return await (await self._client(publication)).read_receipt(publication)

    async def invalidate(self, publication):
        return await (await self._client(publication)).invalidate(publication)


def installed_publication_client(*, service_kind, destination, transport, sessions, contracts=None):
    """Absent configuration disables only publication, leaving native workers usable."""
    if contracts is None:
        raw = os.environ.get("L5_CONSUMER_CONTRACTS")
        if not raw:
            return None
        contracts = json.loads(raw)
    if not isinstance(contracts, dict):
        raise ValueError("invalid installed consumer contracts")
    selected = contracts.get(service_kind, {})
    if not isinstance(selected, dict):
        raise ValueError("invalid service consumer contracts")
    if destination not in selected:
        return None
    return InstalledPublicationClient(service_kind=service_kind, destination=destination,
        transport=transport, sessions=sessions, contract=selected[destination])
