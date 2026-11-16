"""Published GPT-6.1 Sol/Terra rates must price cached developer requests, never fallback.

GPT-6.1 Sol and GPT-6.1 Terra publish a 0.05x cache-read ratio (half of every
other reviewed AWS card's 0.10x), per ``pricing_policy.aws_sources.CACHE_READ_RATIO``.
GPT-6.1 Sol's card also publishes an Ultrafast tier; it is not seeded (Ultrafast
is not a committed ``service_tier`` value in this schema — the same precedent as
the already-merged, also-unseeded GPT-6 Astra Ultrafast tables), so only the
Standard tier's 76 variants are reviewed here, same shape as GPT-6 Sol/Luna.
"""

from decimal import Decimal
from pathlib import Path

import pytest

from pricing_policy import RoutingEvidence, build_pricing_decision, load_snapshot, normalize_usage, verify_pricing_decision
from pricing_policy.aws_sources import CACHE_READ_RATIO, CARD_SLUGS, parse_model_card


@pytest.mark.parametrize("family,slug", [("sol", "gpt-6-1-sol"), ("terra", "gpt-6-1-terra")])
def test_full_aws_card_covers_reviewed_routes(family, slug):
    model = "openai.gpt-6.1-" + family
    snapshot = load_snapshot()
    content = (Path(__file__).parent / f"fixtures/aws/{slug}.md").read_bytes()
    rows = parse_model_card(content, model, snapshot.rates, source_url=snapshot.models[model]["source_url"], verified_at="2026-11-11T00:00:00+00:00")
    assert CARD_SLUGS[model] == slug
    assert {r.variant_key for r in rows} == {r.variant_key for r in snapshot.rows_for_model(model)}
    assert len(rows) == 76
    assert all(r.service_tier == "standard" for r in rows)
    assert not any(r.geography == "in_region" and r.region != "us-east-1" for r in rows)
    # The published, card-stated cache-read ratio, not the established default.
    for row in rows:
        assert row.cache_read_price_per_1k_tokens == row.input_price_per_1k_tokens * CACHE_READ_RATIO[model]


def test_cache_read_ratio_override_is_half_the_established_default():
    assert CACHE_READ_RATIO["openai.gpt-6.1-sol"] == Decimal("0.05")
    assert CACHE_READ_RATIO["openai.gpt-6.1-terra"] == Decimal("0.05")


def test_gpt6_1_sol_ultrafast_table_is_parsed_but_not_seeded():
    """Ultrafast is not a committed service_tier; those rows are silently skipped.

    Matches the already-merged GPT-6 Astra precedent: parse_model_card can
    validate an Ultrafast table, but nothing in this schema's ServiceTier
    vocabulary ever stores one.
    """
    snapshot = load_snapshot()
    content = (Path(__file__).parent / "fixtures/aws/gpt-6-1-sol.md").read_bytes()
    rows = parse_model_card(
        content,
        "openai.gpt-6.1-sol",
        snapshot.rates,
        source_url=snapshot.models["openai.gpt-6.1-sol"]["source_url"],
        verified_at="2026-11-11T00:00:00+00:00",
    )
    assert all(r.service_tier == "standard" for r in rows)
    assert len(rows) == 76


@pytest.mark.parametrize(
    "model,expected",
    [("openai.gpt-6.1-sol", "0.036310"), ("openai.gpt-6.1-terra", "0.018155")],
)
def test_real_cached_developer_usage_cost(model, expected):
    snapshot = load_snapshot()
    usage = normalize_usage(
        {"input_tokens": 201635, "output_tokens": 1169, "input_tokens_details": {"cached_tokens": 201153, "cache_write_tokens": 480}},
        api_format="openai",
    )
    decision = build_pricing_decision(
        request_id="sample",
        org_id="tenant",
        usage=usage,
        evidence=RoutingEvidence(
            original_model_id=model,
            billing_model_id=model,
            forwarded_model_id="us." + model,
            endpoint_region="us-east-1",
            geography="geo_cris",
            served_service_tier_raw="default",
        ),
        rows=snapshot.rates,
        snapshot=snapshot,
        source_kind="bundled_snapshot",
    )
    assert decision.ledger_cost == Decimal(expected)
    assert decision.variant_key[3] == "short"
    assert "unknown_model" not in decision.estimate_reasons
    assert "unpublished_cache_read_rate" not in decision.estimate_reasons
    assert verify_pricing_decision(decision.to_dict(), request_id="sample", org_id="tenant") == Decimal(expected)


@pytest.mark.parametrize("model", ["openai.gpt-6.1-sol", "openai.gpt-6.1-terra"])
@pytest.mark.parametrize("tokens,tier", [(272000, "short"), (272001, "long")])
def test_total_input_including_cache_selects_full_request_tier(model, tokens, tier):
    snapshot = load_snapshot()
    decision = build_pricing_decision(
        request_id="boundary",
        org_id="tenant",
        usage=normalize_usage(
            {"input_tokens": tokens, "output_tokens": 1000, "input_tokens_details": {"cached_tokens": tokens - 1000}}, api_format="openai"
        ),
        evidence=RoutingEvidence(
            original_model_id=model,
            billing_model_id=model,
            forwarded_model_id="us." + model,
            endpoint_region="us-east-1",
            geography="geo_cris",
            served_service_tier_raw="standard",
        ),
        rows=snapshot.rates,
        snapshot=snapshot,
    )
    assert decision.variant_key[3] == tier
