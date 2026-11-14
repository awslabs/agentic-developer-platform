"""Reviewed provider contracts for otherwise ambiguous upstream tier spellings.

These are evidence about a specific provider/model route, not aliases for every
OpenAI-compatible service. Adding a contract requires retaining its AWS source.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

GPT6_SOL_CONTRACT = "aws-bedrock-gpt-6-sol-default-standard-20261114"
GPT6_SOL_SOURCE_URL = "https://docs.aws.amazon.com/bedrock/latest/userguide/model-card-openai-gpt-6-sol.md"
GPT6_SOL_SOURCE_SHA256 = "320c1cb132e2c80809880c09c51185c02e6d9caacaca510e6c086010f24d56b5"

# Captured 2026-11-14; see fixtures/aws/gpt-6-sol-tier-contract-20261114.md.
# The card says Standard only, with service_tier=default, and separately lists
# these runtime source Regions and the two cross-Region inference profile IDs.
_US_GEO_REGIONS = frozenset({"us-east-1", "us-east-2", "us-west-1", "us-west-2", "ca-central-1", "ca-west-1"})
_GLOBAL_REGIONS = _US_GEO_REGIONS | frozenset(
    {
        "eu-central-1",
        "eu-central-2",
        "eu-north-1",
        "eu-south-1",
        "eu-south-2",
        "eu-west-1",
        "eu-west-2",
        "eu-west-3",
        "ap-east-2",
        "ap-northeast-1",
        "ap-northeast-2",
        "ap-northeast-3",
        "ap-south-1",
        "ap-south-2",
        "ap-southeast-1",
        "ap-southeast-2",
        "ap-southeast-3",
        "ap-southeast-4",
        "ap-southeast-5",
        "ap-southeast-6",
        "ap-southeast-7",
        "il-central-1",
        "af-south-1",
        "sa-east-1",
        "mx-central-1",
    }
)


def documented_default_tier_contract(routing: Any) -> str | None:
    """Recognize the captured AWS contract only for a matching observed route.

    Missing tier, auto, custom endpoints, unrelated models, and contradictory route
    facts stay unconfirmed. The requested tier never supplies served-tier evidence.
    """
    if routing.served_service_tier_raw != "default" or routing.billing_model_id != "openai.gpt-6-sol":
        return None
    region = routing.endpoint_region
    if region not in _GLOBAL_REGIONS or routing.endpoint_host != f"bedrock-runtime.{region}.amazonaws.com":
        return None
    if routing.forwarded_model_id == "us.openai.gpt-6-sol" and routing.geography == "geo_cris" and region in _US_GEO_REGIONS:
        return GPT6_SOL_CONTRACT
    if routing.forwarded_model_id == "global.openai.gpt-6-sol" and routing.geography == "global_cris":
        return GPT6_SOL_CONTRACT
    return None


def resolve_historical_service_tier(payload: dict[str, Any], *, request_id: str, org_id: str) -> dict[str, Any]:
    """Prepare an unchanged-cost correction from retained evidence, without I/O.

    The caller must separately audit and settle an unlogged operation through its
    native accounting path. This does not mutate a receipt, settle a reservation,
    rewrite settled history, or authorize another provider call. Current prices and
    model routing preferences are deliberately never consulted.
    """
    from .policy import Confidence, EstimateReason, RoutingEvidence, _decision_content_hash, verify_pricing_decision

    amount = verify_pricing_decision(payload, request_id=request_id, org_id=org_id)
    route = payload["routing"]
    evidence = RoutingEvidence(**{key: route.get(key) for key in RoutingEvidence.__dataclass_fields__})
    if (
        payload["confidence"] != Confidence.ESTIMATED
        or payload["estimate_reasons"] != [EstimateReason.UNCONFIRMED_SERVICE_TIER]
        or route["served_service_tier"] is not None
        or documented_default_tier_contract(evidence) != GPT6_SOL_CONTRACT
        or payload["source"] != "model_card"
        or payload["source_kind"] != "database"
        or payload["source_url"] != GPT6_SOL_SOURCE_URL
        or payload["source_content_sha256"] != GPT6_SOL_SOURCE_SHA256
        or payload["usage"]["api_format"] != "openai"
        or payload["variant_key"][2] != "standard"
    ):
        raise ValueError("historical decision does not match the captured service-tier contract")
    corrected = deepcopy(payload)
    corrected["routing"]["served_service_tier"] = "standard"
    corrected["routing"]["served_service_tier_contract"] = GPT6_SOL_CONTRACT
    corrected["confidence"] = Confidence.VERIFIED
    corrected["estimate_reasons"] = []
    corrected["content_sha256"] = _decision_content_hash(corrected)
    if verify_pricing_decision(corrected, request_id=request_id, org_id=org_id) != amount:
        raise ValueError("service-tier resolution must not change the historical amount")
    return corrected
