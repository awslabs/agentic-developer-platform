"""Bounded one-minute repair sweep; it never invokes a provider."""

from l5_services.dispatcher import repair_owed_work
from l5_services.events.recovery import repair_committed_events, repair_pending_events
from l5_services.models.setup import SetupWork


async def repair_once(service, *, now=None, limit=50):
    now = now or service.clock()
    await repair_committed_events(service.sessions, limit=limit)
    await repair_pending_events(service, now=now, limit=limit)
    runs = await repair_owed_work(service.sessions, service.publish, now=now, limit=limit)
    setups = await repair_owed_work(service.sessions, service.publish, now=now, limit=limit,
                                   work_model=SetupWork)
    return runs + setups
