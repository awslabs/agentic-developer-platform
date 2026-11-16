"""Check an explicitly accepted estimate without turning it into an actual bill."""

import hashlib
import json
import re
from datetime import timedelta
from decimal import Decimal, ROUND_CEILING, localcontext

import verify_campaign


KEY = "cost_calculation"
SCOPE = "accepted-campaign-cost-calculation/1"
UNITS = {
    "compute": {"instance-hour", "vcpu-hour", "gib-hour"},
    "storage": {"gib-month", "request"},
    "transfer": {"gib"},
    "provider": {"request", "user-month"},
    "retained": {"gib-month", "request"},
}


def amount(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,6})?", value):
        raise ValueError("cost calculation requires bounded nonnegative decimal quantities and rates")
    return Decimal(value)


def validate(document):
    if (not isinstance(document, dict) or set(document) != {
            "scope", "campaign_id", "source_revision", "starts_at", "through_at", "currency", "items", "total_usd"} or
            document["scope"] != SCOPE or document["currency"] != "USD" or
            not isinstance(document["campaign_id"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", document["campaign_id"]) or
            not isinstance(document["source_revision"], str) or not re.fullmatch(r"[a-f0-9]{40}", document["source_revision"]) or
            not isinstance(document["items"], dict) or set(document["items"]) != set(UNITS)):
        raise ValueError("cost calculation requires every campaign cost category and exact pins")
    lower, upper = (verify_campaign._instant(document[field]) for field in ("starts_at", "through_at"))
    if not timedelta(hours=48) <= upper - lower <= timedelta(days=16):
        raise ValueError("cost calculation requires a bounded complete forecast period")
    subtotals = {}
    with localcontext() as context:
        context.prec = 128
        for category, rows in document["items"].items():
            if not isinstance(rows, list) or not 1 <= len(rows) <= 64:
                raise ValueError("cost calculation category has no bounded rate inventory")
            subtotal = Decimal(0)
            for row in rows:
                if (not isinstance(row, dict) or set(row) != {"unit", "quantity", "unit_rate_usd", "basis_sha256"} or
                        not isinstance(row["unit"], str) or row["unit"] not in UNITS[category] or
                        not isinstance(row["basis_sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", row["basis_sha256"])):
                    raise ValueError("cost calculation omits units or pinned pricing assumptions")
                subtotal += amount(row["quantity"]) * amount(row["unit_rate_usd"])
            subtotals[category] = subtotal.quantize(Decimal("0.000001"), rounding=ROUND_CEILING)
        if sum(subtotals.values(), Decimal(0)) != amount(document["total_usd"]):
            raise ValueError("cost calculation total differs from independently recomputed rates")
    return subtotals


def validate_forecast(document, forecast):
    subtotals = validate(document)
    if (any(document[field] != forecast[field] for field in (
            "campaign_id", "source_revision", "starts_at", "through_at", "currency", "total_usd")) or
            any(subtotals[category] != amount(forecast["items"][category]["usd"]) or
                any(row["basis_sha256"] != hashlib.sha256(forecast["items"][category]["basis"].encode()).hexdigest()
                    for row in rows) for category, rows in document["items"].items())):
        raise ValueError("cost calculation differs from the complete accepted forecast")


def verify(proof, manifest, limits, updates):
    import cost_estimate_source
    import evaluation_contract

    if (not isinstance(proof, dict) or set(proof) != {
            "evaluation_receipt", "campaign_started_at", "campaign_expires_at", "initial_sha256"} or
            not isinstance(proof["initial_sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", proof["initial_sha256"])):
        raise ValueError("calculated estimate lacks sealed launch and native acceptance")
    mapping = json.loads(cost_estimate_source.measurement_plan_source.MAPPING.read_bytes())
    row = verify_campaign.required_pilot_criteria(mapping)[evaluation_contract.CRITERION_ID]
    receipt = proof["evaluation_receipt"]
    if (not isinstance(receipt, dict) or any(receipt.get(field) != value
            for field, value in verify_campaign._pilot_pins(manifest).items())):
        raise ValueError("calculated estimate differs from campaign pins")
    evaluation_contract.validate_receipt(receipt, row, manifest)
    native = receipt["observations"][evaluation_contract.KEY]
    document = native["definition"].get(KEY)
    validate(document)
    ceilings = json.loads(evaluation_contract.CONTRACTS["pilot_bounds"].read_bytes())["limits"]
    for field in ("worker_vcpu_per_job", "worker_memory_mib_per_job", "incremental_storage_gib_per_cell",
                  "total_incremental_budget_usd"):
        if verify_campaign._number(limits["limits"][field]) > ceilings[field]:
            raise ValueError("calculated estimate cannot widen the frozen operating ceilings")
    lower, upper = (verify_campaign._instant(document[field]) for field in ("starts_at", "through_at"))
    start, expiry = (verify_campaign._instant(proof[field]) for field in ("campaign_started_at", "campaign_expires_at"))
    if (document["campaign_id"] != manifest.get("campaign_id") or document["source_revision"] != manifest["source_revision"] or
            verify_campaign._instant(native["accepted_at"]) > lower or
            not lower <= start < start + timedelta(hours=48) <= expiry <= upper or
            any(not start <= verify_campaign._instant(update["source_at"]) <= start + timedelta(hours=48)
                for update in updates) or limits.get("approved") is not True or
            amount(document["total_usd"]) > Decimal(str(limits["limits"]["total_incremental_budget_usd"]))):
        raise ValueError("calculated estimate does not cover the approved campaign and expiry")
    return float(amount(document["total_usd"]))
