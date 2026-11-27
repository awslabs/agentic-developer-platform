"""Crew socket leases enforce the per-owner cap across Redis clients."""

import asyncio
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest

from src.crew import connections
from src.crew.connections import CrewConnectionLimitError, CrewConnectionRegistry, CrewConnectionUnavailableError


async def test_per_user_connection_cap_is_atomic_across_gateway_clients():
    server = fakeredis.FakeServer()

    def registry():
        return CrewConnectionRegistry(fakeredis.aioredis.FakeRedis(server=server), "crew-test", limit=2)

    first = await registry().acquire("tenant-a", "user-a")
    second = await registry().acquire("tenant-a", "user-a")
    other_user = await registry().acquire("tenant-a", "user-b")
    try:
        with pytest.raises(CrewConnectionLimitError):
            await registry().acquire("tenant-a", "user-a")
        assert await first.renew()
        await first.release()
        replacement = await registry().acquire("tenant-a", "user-a")
        await replacement.release()
    finally:
        await first.release()
        await second.release()
        await other_user.release()


async def test_configured_connection_cap_never_exceeds_sixty_four(monkeypatch):
    class Settings:
        redis_url = "redis://localhost/0"
        redis_cache_name = "crew-test"

    monkeypatch.setattr(connections, "get_settings", Settings)
    monkeypatch.setattr(connections, "create_redis_client", lambda *args, **kwargs: fakeredis.aioredis.FakeRedis())
    monkeypatch.setenv("CREW_PROXY_MAX_CONN_PER_USER", "200")
    registry = connections.crew_connection_registry()
    assert registry.limit == 64
    await registry.client.aclose()


@pytest.mark.timeout(5)
@pytest.mark.parametrize("outcome", ["deadline", "cancel", "unavailable"])
async def test_waiting_for_a_connection_is_bounded_and_closes_its_redis_client(outcome):
    server = fakeredis.FakeServer()
    first = await CrewConnectionRegistry(fakeredis.aioredis.FakeRedis(server=server), "bounded-wait", limit=1).acquire("tenant-a", "user-a")
    client = fakeredis.aioredis.FakeRedis(server=server)
    client.aclose = AsyncMock(wraps=client.aclose)
    registry = CrewConnectionRegistry(client, "bounded-wait", limit=1)
    attempted = asyncio.Event()
    evaluate = registry.evaluate

    async def observed_evaluate(*args):
        result = await evaluate(*args)
        attempted.set()
        if outcome == "unavailable":
            raise ConnectionError("Redis unavailable")
        return result

    registry.evaluate = observed_evaluate
    pending = asyncio.create_task(registry.acquire("tenant-a", "user-a", wait_seconds=0.05 if outcome == "deadline" else 5))
    try:
        await asyncio.wait_for(attempted.wait(), 1)
        if outcome == "cancel":
            pending.cancel()
        expected = {"deadline": CrewConnectionLimitError, "cancel": asyncio.CancelledError, "unavailable": CrewConnectionUnavailableError}[outcome]
        with pytest.raises(expected):
            await asyncio.wait_for(pending, 1)
        client.aclose.assert_awaited_once()
        assert await first.registry.client.zcard(first.key) == 1
        assert await first.renew()
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await first.release()
