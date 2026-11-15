"""Recording one request must preserve unrelated budget obligations and TTLs."""

from decimal import Decimal

import fakeredis.aioredis
import pytest

from src.budget.project_budget import project_target
from src.budget.reservations import ReservationStore, ReservationTarget


@pytest.mark.parametrize("initial_ttl", [None, -1, 30, 300])
async def test_observation_and_settlement_preserve_existing_retention(initial_ttl):
    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as client:
        store = ReservationStore(None, 120, client=client, clock=lambda: 1000)
        target = ReservationTarget("tenant", "user", "owner", "daily", "2026-11-15", Decimal(10))
        original = {"earlier": "3.25:2000", "unbounded:earlier": "0:1000"}
        if initial_ttl is not None:
            await client.hset(target.key(), mapping=original)
            if initial_ttl > 0:
                await client.expire(target.key(), initial_ttl)
        assert await store.observe("new", [target])
        await store.reconcile("new", Decimal("0.25"), [target])
        fields = await client.hgetall(target.key())
        assert fields["new"] == "0.25:1120"
        assert "unbounded:new" not in fields
        if initial_ttl is not None:
            assert {k: fields[k] for k in original} == original
        ttl = await client.ttl(target.key())
        if initial_ttl == -1:
            assert ttl == -1
        else:
            expected = max(initial_ttl or 0, 120)
            assert expected - 1 <= ttl <= expected


async def test_existing_retained_obligation_survives_other_request_settlement():
    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as client:
        store = ReservationStore(None, 120, client=client, clock=lambda: 1000)
        target = ReservationTarget("tenant", "user", "owner", "daily", "2026-11-15", Decimal(10))
        # Retained admission always makes the key persistent, including legacy
        # holders on ordinary targets. Neither operation may add expiry to it.
        original = {"earlier": "2:2000", "retained:earlier": "0:1000", "unbounded:earlier": "0:1000"}
        await client.hset(target.key(), mapping=original)
        assert await store.observe("new", [target])
        await store.reconcile("new", Decimal("0.25"), [target])
        assert await client.ttl(target.key()) == -1
        fields = await client.hgetall(target.key())
        assert {k: fields[k] for k in original} == original
        assert await store.snapshot(target) is None


async def test_project_holds_remain_persistent_and_need_project_receipt():
    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as client:
        store = ReservationStore(None, 120, client=client, clock=lambda: 1000)
        target = project_target("tenant", "project")
        await store.initialize_project_meter(target, Decimal(7))
        assert await store.observe("first", [target])
        assert await store.observe("other", [target])
        before = await client.hgetall(target.key())
        assert not await store.observe("first", [target])
        await store.reconcile("first", Decimal("0.25"), [target])
        assert await client.hgetall(target.key()) == before
        assert await client.ttl(target.key()) == -1
        await store.release_project_receipt("first", Decimal("0.25"), target)
        assert not await store.observe("first", [target])
        assert await client.ttl(target.key()) == -1
        assert await client.hget(target.key(), "__settled__") == "7.25:1000000000000000"
        assert await client.hget(target.key(), "retained:other") == before["retained:other"]
        assert await store.snapshot(target) is None
