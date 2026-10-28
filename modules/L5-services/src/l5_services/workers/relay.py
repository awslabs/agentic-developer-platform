"""Bounded one-minute repair sweep; it never invokes a provider."""

from l5_services.dispatcher import repair_owed_work
from l5_services.adapters.well_architected.results import repair_wa_comparisons
from l5_services.events.recovery import repair_committed_events, repair_pending_events
from l5_services.models.setup import SetupWork
from l5_services.publication.recovery import (activate_wa_publications, repair_due_invalidations,
                                               repair_due_publications)


async def repair_once(service, *, now=None, limit=50):
    now = now or service.clock()
    await repair_committed_events(service.sessions, limit=limit)
    await repair_pending_events(service, now=now, limit=limit)
    comparisons = await repair_wa_comparisons(service, now=now, limit=limit)
    runs = comparisons + await repair_owed_work(service.sessions, service.publish, now=now, limit=limit)
    setups = await repair_owed_work(service.sessions, service.publish, now=now, limit=limit,
                                   work_model=SetupWork)
    context_client = getattr(service, "context_client", None)
    publications = (await repair_due_publications(service.sessions, context_client, now=now, limit=limit)
                    if context_client is not None else 0)
    invalidations = (await repair_due_invalidations(service.sessions, context_client, now=now, limit=limit)
                     if context_client is not None else 0)
    for destination, name in (("product-context", "finops_context_client"),
                              ("engineering-insights", "finops_insights_client")):
        client = getattr(service, name, None)
        if client is not None:
            if not getattr(client, "finops", False) or client.destination != destination:
                raise ValueError("FinOps repair requires a matching qualified consumer client")
            publications += await repair_due_publications(service.sessions, client, now=now, limit=limit)
            invalidations += await repair_due_invalidations(service.sessions, client, now=now, limit=limit)
    for destination, name in (("product-context", "transform_context_client"),
                              ("engineering-insights", "transform_insights_client")):
        client = getattr(service, name, None)
        if client is not None:
            if not getattr(client, "transform", False) or client.destination != destination:
                raise ValueError("Transform repair requires a matching qualified consumer client")
            publications += await repair_due_publications(service.sessions, client, now=now, limit=limit)
            invalidations += await repair_due_invalidations(service.sessions, client, now=now, limit=limit)
    for destination, name in (("product-context", "well_architected_context_client"),
                              ("engineering-insights", "well_architected_insights_client")):
        client = getattr(service, name, None)
        if client is not None:
            if not getattr(client, "well_architected", False) or client.destination != destination:
                raise ValueError("WA repair requires a matching qualified consumer client")
            await activate_wa_publications(service.sessions, client, now=now, limit=limit)
            publications += await repair_due_publications(service.sessions, client, now=now, limit=limit)
            invalidations += await repair_due_invalidations(service.sessions, client, now=now, limit=limit)
    return runs + setups + publications + invalidations
