"""Haiku 5.5 pricing coverage preserves historical rates and converges on PostgreSQL."""

import importlib.util
from decimal import Decimal
from pathlib import Path

from pricing_policy import load_snapshot
from tests.migrations.conftest_postgres import upgrade
from tests.migrations.test_pricing_publication import adapter

PATH = Path(__file__).parents[2] / "alembic/versions/189_haiku55_pricing.py"
spec = importlib.util.spec_from_file_location("haiku55_seed", PATH)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


def test_frozen_seed_matches_audited_haiku_snapshot():
    expected = {r.variant_key: r for r in load_snapshot("2026-11-11.1").rates if r.model_id == "anthropic.claude-haiku-5-5"}
    actual = migration._seed_candidate()
    assert len(actual) == 53 and actual.keys() == expected.keys()
    for key, row in actual.items():
        original = expected[key]
        for field in (
            "input_price_per_1k_tokens",
            "output_price_per_1k_tokens",
            "cache_read_price_per_1k_tokens",
            "cache_write_price_per_1k_tokens",
            "cache_write_1h_price_per_1k_tokens",
        ):
            assert Decimal(row[field]) == getattr(original, field)
        assert row["verified_at"] == original.verified_at
        assert row["source_content_sha256"] == original.source_content_sha256


def test_seed_prices_the_published_rate_not_the_curated_default():
    """A Sonnet-tier default would overcharge Haiku 5.5 by roughly 30x on input."""
    snapshot = load_snapshot("2026-11-11.1")
    default = snapshot.curated_non_openai["rates"]["default"]
    rows = migration._seed_candidate()
    us_global = rows[("anthropic.claude-haiku-5-5", "global_cris", "standard", "flat", "us-east-1")]
    assert Decimal(us_global["input_price_per_1k_tokens"]) == Decimal("0.0001")
    assert Decimal(us_global["output_price_per_1k_tokens"]) == Decimal("0.0005")
    assert Decimal(default["input"]) / Decimal(us_global["input_price_per_1k_tokens"]) == Decimal("30")
    assert Decimal(default["output"]) / Decimal(us_global["output_price_per_1k_tokens"]) == Decimal("30")


def test_upgrade_preserves_existing_prices_and_repeated_seed_is_noop(pg_url, connect):
    import sqlalchemy as sa

    upgrade(pg_url, "188_sonnet55_pricing")
    conn = connect()
    before = adapter.read_active(conn)
    upgrade(pg_url, "189_haiku55_pricing")
    after = adapter.read_active(conn)
    assert len(after.rows) == len(before.rows) + 53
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
