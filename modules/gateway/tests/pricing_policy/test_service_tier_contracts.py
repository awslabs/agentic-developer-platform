"""Provider-documented tiers remain narrow, durable and independently checked."""

import copy
import hashlib
import re
from decimal import Decimal
from pathlib import Path

import pytest

from pricing_policy import RoutingEvidence, build_pricing_decision, load_snapshot, normalize_usage, verify_pricing_decision
from pricing_policy.aws_sources import parse_model_card
from pricing_policy.policy import InvalidPricingDecisionError, _decision_content_hash
from pricing_policy.service_tier_contracts import (
    _GLOBAL_REGIONS,
    _US_GEO_REGIONS,
    GPT6_SOL_CONTRACT,
    GPT6_SOL_SOURCE_SHA256,
    GPT6_SOL_SOURCE_URL,
    resolve_historical_service_tier,
)


def route(**changes):
    return RoutingEvidence(
        **{
            "original_model_id": "openai.gpt-6-sol",
            "billing_model_id": "openai.gpt-6-sol",
            "forwarded_model_id": "us.openai.gpt-6-sol",
            "endpoint_region": "us-east-1",
            "endpoint_host": "bedrock-runtime.us-east-1.amazonaws.com",
            "geography": "geo_cris",
            "served_service_tier_raw": "default",
            **changes,
        }
    )


def decision(evidence=None):
    snapshot = load_snapshot()
    rows = parse_model_card(
        (Path(__file__).parent / "fixtures/aws/gpt-6-sol-tier-contract-20261114.md").read_bytes(),
        "openai.gpt-6-sol",
        snapshot.rates,
        source_url=GPT6_SOL_SOURCE_URL,
        verified_at="2026-11-14T17:30:00+00:00",
    )
    return build_pricing_decision(
        request_id="fixture-turn",
        org_id="fixture-tenant",
        usage=normalize_usage(
            {"input_tokens": 1000, "output_tokens": 100, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 0}, api_format="openai"
        ),
        evidence=evidence or route(),
        rows=rows,
        snapshot=snapshot,
        generation_id=1,
        pointer_revision=1,
    )


def historical():
    payload = decision(route(served_service_tier_raw=None)).to_dict()
    payload["routing"]["served_service_tier_raw"] = "default"
    payload["content_sha256"] = _decision_content_hash(payload)
    return payload


def test_captured_aws_model_and_transport_contract_matches_its_digest():
    body = (Path(__file__).parent / "fixtures/aws/gpt-6-sol-tier-contract-20261114.md").read_bytes()
    assert hashlib.sha256(body).hexdigest() == GPT6_SOL_SOURCE_SHA256
    card = body.decode()
    assert "This model supports only the **Standard** tier in Amazon Bedrock." in card
    assert 'Set `"service_tier": "default"` or omit the field.' in card
    assert "For Responses, use `/openai/v1/responses`." in card
    assert "Use this base URL: `https://bedrock-runtime.{region}.amazonaws.com/openai/v1`." in card
    rows = re.findall(r"^\| ([a-z]+-[a-z]+-\d) \| Not supported \| (Supported|Not supported) \| Supported \|[ \t]*$", card, re.M)
    assert {region for region, _ in rows} == _GLOBAL_REGIONS
    assert {region for region, geo in rows if geo == "Supported"} == _US_GEO_REGIONS


@pytest.mark.parametrize("prefix,geography,amount", [("us", "geo_cris", "0.002904"), ("global", "global_cris", "0.002640")])
def test_documented_default_is_verified_without_changing_raw_evidence(prefix, geography, amount):
    result = decision(route(forwarded_model_id=f"{prefix}.openai.gpt-6-sol", geography=geography))
    assert result.confidence == "verified" and result.estimate_reasons == ()
    assert result.routing["served_service_tier_raw"] == "default"
    assert result.routing["served_service_tier"] == "standard"
    assert result.routing["served_service_tier_contract"] == GPT6_SOL_CONTRACT
    assert verify_pricing_decision(result.to_dict(), request_id="fixture-turn", org_id="fixture-tenant") == Decimal(amount)


@pytest.mark.parametrize(
    "changes",
    [{"served_service_tier_raw": value} for value in (None, "", "auto", "unknown", "conflicting_upstream_tiers")]
    + [
        {"billing_model_id": "openai.gpt-6-astra"},
        {"billing_model_id": "openai.gpt-6-luna"},
        {"billing_model_id": "openai.gpt-oss-120b"},
        {"endpoint_host": None},
        {"endpoint_host": "api.openai.com"},
        {"endpoint_host": "bedrock-runtime.us-east-1.amazonaws.com.example.invalid"},
        {"endpoint_host": "bedrock-mantle.us-east-1.api.aws"},
        {"endpoint_host": "bedrock-runtime.eu-west-1.amazonaws.com"},
        {"endpoint_region": None},
        {"endpoint_region": "us-gov-west-1", "endpoint_host": "bedrock-runtime.us-gov-west-1.amazonaws.com"},
        {"endpoint_region": "eu-west-1", "endpoint_host": "bedrock-runtime.eu-west-1.amazonaws.com"},
        {"forwarded_model_id": None},
        {"forwarded_model_id": "openai.gpt-6-sol"},
        {"forwarded_model_id": "us.openai.gpt-6-astra"},
        {"forwarded_model_id": "global.openai.gpt-6-sol"},
        {"geography": None},
        {"geography": "global_cris"},
        {"served_service_tier_raw": None, "requested_service_tier": "default"},
    ],
)
def test_unproven_default_and_auto_never_gain_standard_evidence(changes):
    evidence = route(**changes)
    assert evidence.served_service_tier is None
    assert "served_service_tier_contract" not in evidence.to_dict()


def test_historical_estimate_remains_replayable_and_resolution_preserves_all_accounting_facts():
    original = historical()
    before = copy.deepcopy(original)
    assert verify_pricing_decision(original, request_id="fixture-turn", org_id="fixture-tenant") == Decimal("0.002904")
    corrected = resolve_historical_service_tier(original, request_id="fixture-turn", org_id="fixture-tenant")
    assert original == before
    assert corrected["confidence"] == "verified" and corrected["estimate_reasons"] == []
    assert corrected["routing"]["served_service_tier"] == "standard"
    assert corrected["routing"]["served_service_tier_raw"] == "default"
    unchanged = set(original) - {"routing", "confidence", "estimate_reasons", "content_sha256"}
    assert {key: corrected[key] for key in unchanged} == {key: original[key] for key in unchanged}
    assert {key: corrected["routing"][key] for key in original["routing"] if key != "served_service_tier"} == {
        key: original["routing"][key] for key in original["routing"] if key != "served_service_tier"
    }
    assert verify_pricing_decision(corrected, request_id="fixture-turn", org_id="fixture-tenant") == Decimal("0.002904")


@pytest.mark.parametrize("change", ["source", "hash", "extra_reason", "auto", "host", "already_verified", "wrong_request", "wrong_tenant"])
def test_historical_resolution_refuses_unproven_or_unrelated_receipts(change):
    original = historical()
    request_id, org_id = "fixture-turn", "fixture-tenant"
    if change == "source":
        original["source_url"] = "https://example.invalid/model-card.md"
    elif change == "hash":
        original["source_content_sha256"] = "0" * 64
    elif change == "extra_reason":
        original["estimate_reasons"].append("stale_rate_source")
    elif change == "auto":
        original["routing"]["served_service_tier_raw"] = "auto"
    elif change == "host":
        original["routing"]["endpoint_host"] = "example.invalid"
    elif change == "already_verified":
        original = decision().to_dict()
    elif change == "wrong_request":
        request_id = "foreign"
    elif change == "wrong_tenant":
        org_id = "foreign"
    original["content_sha256"] = _decision_content_hash(original)
    with pytest.raises(ValueError):
        resolve_historical_service_tier(original, request_id=request_id, org_id=org_id)


@pytest.mark.parametrize("change", ["missing_contract", "foreign_contract", "host", "model", "auto"])
def test_forged_normalized_tier_cannot_pass_settlement_even_with_recomputed_hash(change):
    payload = decision().to_dict()
    if change == "missing_contract":
        payload["routing"].pop("served_service_tier_contract")
    elif change == "foreign_contract":
        payload["routing"]["served_service_tier_contract"] = "unreviewed"
    elif change == "host":
        payload["routing"]["endpoint_host"] = "example.invalid"
    elif change == "model":
        payload["routing"]["forwarded_model_id"] = "us.openai.gpt-6-astra"
    elif change == "auto":
        payload["routing"]["served_service_tier_raw"] = "auto"
    payload["content_sha256"] = _decision_content_hash(payload)
    with pytest.raises(InvalidPricingDecisionError):
        verify_pricing_decision(payload, request_id="fixture-turn", org_id="fixture-tenant")
