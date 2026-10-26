"""Bounded one-minute repair sweep; it never invokes a provider."""

from l5_services.dispatcher import repair_owed_work
from l5_services.events.recovery import repair_committed_events, repair_pending_events


async def repair_once(service, *, now=None, limit=50):
    await repair_committed_events(service.sessions, limit=limit)
    await repair_pending_events(service, now=now or service.clock(), limit=limit)
    return await repair_owed_work(service.sessions, service.publish, now=now or service.clock(), limit=limit)
