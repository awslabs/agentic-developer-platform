"""Cross-worker structural reads are versioned, isolated and bounded."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fakeredis._basefakesocket
import fakeredis.aioredis
import pytest
from fastapi import HTTPException

from src.orchestration import read_cache
from src.orchestration.read_cache import FlowReadCache


@pytest.fixture
async def caches():
    server = fakeredis.FakeServer()
    instances = [FlowReadCache(fakeredis.aioredis.FakeRedis(server=server), "database-one") for _ in range(12)]
    yield instances
    await asyncio.gather(*(cache.close() for cache in instances))


async def read(cache, load, *, org="org-one", revision="revision-one", parameters=None):
    return await cache.get(org_id=org, revision=revision, operation="list", parameters=parameters or [], load=load)


@pytest.fixture
def protocol_clock(monkeypatch):
    # Advance protocol time explicitly. CI scheduling must not expire Redis
    # leases/cache entries or trigger unrelated I/O, admission or load limits.
    position = SimpleNamespace(now=1000.0)
    clock = SimpleNamespace(time=lambda: position.now, monotonic=lambda: position.now)
    monkeypatch.setattr(read_cache, "time", clock)
    monkeypatch.setattr(fakeredis._basefakesocket, "time", clock)
    monkeypatch.setattr(
        read_cache,
        "asyncio",
        SimpleNamespace(
            timeout=lambda _: asyncio.timeout(None),
            sleep=asyncio.sleep,
            Semaphore=asyncio.Semaphore,
        ),
    )
    return position


async def test_hundred_readers_across_twelve_replicas_share_one_projection(caches, protocol_clock):
    calls = 0

    async def load():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.03)
        return {"flows": [{"id": "one", "status": "running"}]}

    # Retain a test-level hang guard while the protocol clock is controlled.
    async with asyncio.timeout(10):
        results = await asyncio.gather(*(read(caches[i % 12], load) for i in range(100)))
    assert all(result == results[0] for result in results)
    assert calls == 1


async def test_refresh_wait_deadline_does_not_duplicate_load_or_release_owner_lease(caches, protocol_clock, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def load():
        entered.set()
        await release.wait()
        return {"flows": ["shared"]}

    async def deadline_sleep(_delay):
        protocol_clock.now += read_cache.WAIT_SECONDS
        await asyncio.sleep(0)

    monkeypatch.setattr(read_cache.asyncio, "sleep", deadline_sleep)
    owner = asyncio.create_task(read(caches[0], load))
    try:
        async with asyncio.timeout(10):
            await entered.wait()
            leases = await caches[0].client.keys("*:refresh")
            assert len(leases) == 1
            token = await caches[0].client.get(leases[0])
            duplicate = AsyncMock()
            with pytest.raises(HTTPException) as error:
                await read(caches[1], duplicate)
            assert error.value.status_code == 503
            assert error.value.detail == "Flow summary refresh busy"
            assert error.value.headers == {"Retry-After": "1"}
            duplicate.assert_not_awaited()
            assert await caches[0].client.get(leases[0]) == token
            release.set()
            assert await owner == {"flows": ["shared"]}
            assert await caches[0].client.keys("*:refresh") == []
    finally:
        if not owner.done():
            owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)


async def test_changed_revision_tenant_filters_and_database_cannot_reuse_data(caches):
    original = AsyncMock(return_value={"flows": ["old"]})
    changed = AsyncMock(return_value={"flows": ["new"]})
    assert await read(caches[0], original) == original.return_value
    for kwargs in ({"revision": "revision-two"}, {"org": "org-two"}, {"parameters": ["stalled"]}):
        assert await read(caches[1], changed, **kwargs) == changed.return_value
    other = FlowReadCache(caches[2].client, "another-database")
    assert await read(other, changed) == changed.return_value
    assert changed.await_count == 4
    assert await read(caches[3], changed) == original.return_value


async def test_failed_or_cancelled_load_does_not_publish_or_strand_lease(caches):
    broken = AsyncMock(side_effect=OSError("SQL unavailable"))
    with pytest.raises(OSError):
        await read(caches[0], broken)
    entered = asyncio.Event()

    async def blocked():
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(read(caches[1], blocked))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    healthy = AsyncMock(return_value={"flows": []})
    assert await read(caches[2], healthy) == {"flows": []}
    healthy.assert_awaited_once()


async def test_redis_outage_bounds_concurrent_database_work():
    cache = FlowReadCache(None, "database")
    active = peak = 0

    async def load():
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return {}

    await asyncio.gather(*(read(cache, load, parameters=[i]) for i in range(40)))
    assert peak == 4


async def test_expired_or_corrupt_entry_is_recomputed(caches):
    load = AsyncMock(return_value={"flows": ["original"]})
    await read(caches[0], load)
    keys = await caches[0].client.keys("flow-projection:*")
    assert len(keys) == 1
    key = keys[0]
    stale = json.loads(await caches[0].client.get(key))
    stale["observed_at"] = time.time() - 6
    await caches[0].client.set(key, json.dumps(stale))
    load.return_value = {"flows": ["fresh"]}
    assert await read(caches[1], load) == load.return_value
    await caches[0].client.set(key, "broken JSON")
    assert await read(caches[2], load) == load.return_value
    assert load.await_count == 3


async def test_lost_lease_cannot_publish_over_new_owner(caches):
    async def superseded():
        leases = await caches[0].client.keys("*:refresh")
        assert len(leases) == 1
        await caches[0].client.set(leases[0], "replacement-owner")
        return {"flows": ["old"]}

    assert await read(caches[0], superseded) == {"flows": ["old"]}
    keys = await caches[0].client.keys("flow-projection:*")
    assert len(keys) == 1 and keys[0].endswith(b":refresh")
    assert await caches[0].client.get(keys[0]) == b"replacement-owner"


async def test_lease_miss_race_reuses_just_published_entry(caches, monkeypatch):
    load = AsyncMock(return_value={"flows": ["shared"]})
    original_set = caches[0].client.set

    async def publish_before_lease(*args, **kwargs):
        await read(caches[1], load)
        return await original_set(*args, **kwargs)

    monkeypatch.setattr(caches[0].client, "set", publish_before_lease)
    assert await read(caches[0], load) == load.return_value
    load.assert_awaited_once()


async def test_redis_timeout_keeps_fallback_database_work_bounded(caches, monkeypatch):
    cache = caches[0]
    started = asyncio.Event()
    release = asyncio.Event()
    active = peak = calls = 0

    async def stalled_get(*_args):
        await asyncio.Event().wait()

    async def load():
        nonlocal active, peak, calls
        calls += 1
        active += 1
        peak = max(peak, active)
        if active == 4:
            started.set()
        try:
            await release.wait()
            return {"flows": ["fresh"]}
        finally:
            active -= 1

    monkeypatch.setattr(cache.client, "get", stalled_get)
    readers = [asyncio.create_task(read(cache, load)) for _ in range(100)]
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        assert cache.unavailable_until > time.monotonic()
        assert calls == peak == 4
        release.set()
        results = await asyncio.gather(*readers)
        assert results == [{"flows": ["fresh"]}] * 100
        assert calls == 100 and peak == 4
        assert await cache.client.keys("flow-projection:*") == []
    finally:
        for reader in readers:
            if not reader.done():
                reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
