"""GPT-6.1 Sol/Terra pricing coverage preserves historical rates and converges on PostgreSQL."""

import importlib.util
from decimal import Decimal
from pathlib import Path

from pricing_policy import load_snapshot
from tests.migrations.conftest_postgres import upgrade
from tests.migrations.test_pricing_publication import adapter

PATH = Path(__file__).parents[2] / "alembic/versions/190_gpt61_sol_terra_pricing.py"
spec = importlib.util.spec_from_file_location("gpt61_sol_terra_seed", PATH)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def test_frozen_seed_matches_audited_gpt61_snapshot():
    expected = {
        r.variant_key: r
        for r in load_snapshot("2026-11-11.2").rates
        if r.model_id in ("openai.gpt-6.1-sol", "openai.gpt-6.1-terra")
    }
    actual = migration._seed_candidate()
    assert len(actual) == 152 and actual.keys() == expected.keys()
    for key, row in actual.items():
        original = expected[key]
        # Neither card publishes a 1h cache-write price, so this stays None on
        # every row — unlike pricing_page-sourced Claude rows (e.g. Sonnet 5.5),
        # which do carry one.
        assert row["cache_write_1h_price_per_1k_tokens"] is None
        assert original.cache_write_1h_price_per_1k_tokens is None
        for field in (
            "input_price_per_1k_tokens",
            "output_price_per_1k_tokens",
            "cache_read_price_per_1k_tokens",
            "cache_write_price_per_1k_tokens",
        ):
            assert Decimal(row[field]) == getattr(original, field)
        assert row["verified_at"] == original.verified_at
        assert row["source_content_sha256"] == original.source_content_sha256


def test_seed_prices_the_published_rate_not_the_curated_default():
    """The whole point of this migration: stop billing these models at the default."""
    rows = migration._seed_candidate()
    sol_global_short = rows[("openai.gpt-6.1-sol", "global_cris", "standard", "short", "us-east-1")]
    terra_global_short = rows[("openai.gpt-6.1-terra", "global_cris", "standard", "short", "us-east-1")]
    assert Decimal(sol_global_short["input_price_per_1k_tokens"]) == Decimal("0.002")
    assert Decimal(sol_global_short["output_price_per_1k_tokens"]) == Decimal("0.01")
    assert Decimal(sol_global_short["cache_read_price_per_1k_tokens"]) == Decimal("0.0001")
    assert Decimal(terra_global_short["input_price_per_1k_tokens"]) == Decimal("0.001")
    assert Decimal(terra_global_short["output_price_per_1k_tokens"]) == Decimal("0.005")
    assert Decimal(terra_global_short["cache_read_price_per_1k_tokens"]) == Decimal("0.00005")


def test_gpt6_1_sol_ultrafast_tier_is_not_seeded():
    """Ultrafast is not a committed service_tier; only Standard rows land."""
    rows = migration._seed_candidate()
    assert all(row["service_tier"] == "standard" for row in rows.values())
    sol_rows = {k: v for k, v in rows.items() if v["model_id"] == "openai.gpt-6.1-sol"}
    assert len(sol_rows) == 76


def test_upgrade_preserves_existing_prices_and_repeated_seed_is_noop(pg_url, connect):
    import sqlalchemy as sa

    upgrade(pg_url, "189_haiku55_pricing")
    conn = connect()
    before = adapter.read_active(conn)
    upgrade(pg_url, "190_gpt61_sol_terra_pricing")
    after = adapter.read_active(conn)
    assert len(after.rows) == len(before.rows) + 152
    indexed = {r.variant_key: r for r in after.rows}
    for prior in before.rows:
        new = indexed[prior.variant_key]
        assert new.input_price_per_1k_tokens == prior.input_price_per_1k_tokens
        assert new.verified_at == prior.verified_at
    engine = sa.create_engine(pg_url)
    try:
        with engine.begin() as c:
            migration._seed(c)
    finally:
        engine.dispose()
    assert adapter.read_active(conn).revision == after.revision
