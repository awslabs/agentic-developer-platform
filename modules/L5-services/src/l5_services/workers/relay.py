"""Bounded one-minute repair sweep; it never invokes a provider."""

from l5_services.dispatcher import repair_owed_work


async def repair_once(service, *, now=None, limit=50):
    return await repair_owed_work(service.sessions, service.publish, now=now or service.clock(), limit=limit)
