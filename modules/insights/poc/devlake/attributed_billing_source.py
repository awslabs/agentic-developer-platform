"""Verify an accepted exclusive-account billing perimeter against native charges."""

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext

import billing_source
import cost_estimate_source
import evaluation_contract
import finalize
import measurement_plan
import verify_campaign


KEY = "billing_attribution"
SCOPE = "accepted-exclusive-account-daily-billing/1"
CHARGES = {"Usage", "DiscountedUsage", "Fee", "RIFee", "Tax", "SavingsPlanCoveredUsage",
           "SavingsPlanRecurringFee", "SavingsPlanUpfrontFee"}


def selected(accepted):
    return accepted is not None and KEY in accepted["evaluation_receipt"]["observations"][evaluation_contract.KEY]["definition"]


def validate_inventory(config, accepted, store, campaign_id, revision):
    if not selected(accepted):
        return
    observation_period(config, accepted, store, campaign_id, revision)


def observation_period(config, accepted, store, campaign_id, revision):
    _, manifest, launch, limits, mapping = cost_estimate_source.context(store, campaign_id, revision)
    document, native = cost_estimate_source.accepted_document(accepted, manifest, mapping)
    policy = native["definition"].get(KEY)
    validate_policy(policy)
    lower, upper = (verify_campaign._instant(policy[field]) for field in ("starts_at", "ends_at"))
    start = verify_campaign._instant(launch["planned_start_at"])
    forecast = tuple(verify_campaign._instant(document[field]) for field in ("starts_at", "through_at"))
    if (lower, upper) not in ((start, start + timedelta(hours=48)), forecast):
        raise ValueError("billing period must match the sealed soak or complete accepted forecast")
    pending = billing_source.pending(config.get("billing"), campaign_id, revision, lower, upper)
    estimate = contract(accepted["evaluation_receipt"], manifest, limits, pending)
    if cost_estimate_source.validate_estimate(document, manifest, launch, limits) != estimate:
        raise ValueError("attributable billing forecast differs from accepted estimate")
    return lower, upper


def validate_policy(policy):
    if (not isinstance(policy, dict) or set(policy) != {
            "scope", "campaign_id", "source_revision", "selection_sha256", "starts_at", "ends_at", "categories", "estimate_usd"} or
            policy["scope"] != SCOPE or not isinstance(policy["campaign_id"], str) or
            not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", policy["campaign_id"]) or
            not isinstance(policy["source_revision"], str) or not re.fullmatch(r"[a-f0-9]{40}", policy["source_revision"]) or
            not isinstance(policy["selection_sha256"], str) or not measurement_plan.DIGEST.fullmatch(policy["selection_sha256"]) or
            policy["categories"] != {category: "selected-aws-account-only" for category in cost_estimate_source.CATEGORIES}):
        raise ValueError("billing requires a complete accepted account perimeter")
    lower, upper = (verify_campaign._instant(policy[field]) for field in ("starts_at", "ends_at"))
    billing_source.billing_period(lower, upper)
    if (lower.astimezone(timezone.utc).time() != datetime.min.time() or
            upper.astimezone(timezone.utc).time() != datetime.min.time()):
        raise ValueError("attributable billing requires exact UTC days")
    return cost_estimate_source.amount(policy["estimate_usd"])


def contract(receipt, manifest, limits, observation):
    mapping_raw = cost_estimate_source.measurement_plan_source.MAPPING.read_bytes()
    if manifest.get("acceptance_mapping_sha256") != hashlib.sha256(mapping_raw).hexdigest():
        raise ValueError("billing acceptance mapping differs")
    row = verify_campaign.required_pilot_criteria(json.loads(mapping_raw))[evaluation_contract.CRITERION_ID]
    if (not isinstance(receipt, dict) or receipt.get("criterion_id") != row["criterion_id"] or
            receipt.get("scenario_id") != row["scenario_id"] or
            any(receipt.get(key) != value for key, value in verify_campaign._pilot_pins(manifest).items())):
        raise ValueError("billing acceptance differs from pinned campaign")
    evaluation_contract.validate_receipt(receipt, row, manifest)
    native = receipt["observations"][evaluation_contract.KEY]
    policy = native["definition"].get(KEY)
    estimate = validate_policy(policy)
    lower = verify_campaign._instant(observation["window_started_at"])
    upper = verify_campaign._instant(observation["window_ended_at"])
    ceiling = Decimal(str(verify_campaign._number(limits["limits"]["total_incremental_budget_usd"])))
    if (policy["campaign_id"] != manifest["campaign_id"] or
            policy["source_revision"] != manifest["source_revision"] or
            policy["selection_sha256"] != observation["selection_sha256"] or
            policy["starts_at"] != lower.isoformat() or policy["ends_at"] != upper.isoformat() or
            verify_campaign._instant(native["accepted_at"]) > lower or limits.get("approved") is not True or
            estimate > ceiling):
        raise ValueError("billing requires a preaccepted complete account perimeter and exact UTC days")
    return estimate


def account_days(response, period):
    start, end = (datetime.fromisoformat(period[key]) for key in ("Start", "End"))
    rows = response.get("ResultsByTime") if isinstance(response, dict) else None
    if (not isinstance(rows, list) or len(rows) != (end - start).days or response.get("NextPageToken") or
            response.get("GroupDefinitions") != [{"Type": "DIMENSION", "Key": "RECORD_TYPE"}] or
            len(json.dumps(response)) > 65536):
        raise ValueError("native account billing is incomplete")
    result = []
    for index, row in enumerate(rows):
        period = {"Start": (start + timedelta(days=index)).date().isoformat(),
                  "End": (start + timedelta(days=index + 1)).date().isoformat()}
        groups = row.get("Groups") if isinstance(row, dict) else None
        if (not isinstance(row, dict) or row.get("TimePeriod") != period or row.get("Total") != {} or
                type(row.get("Estimated")) is not bool or not isinstance(groups, list) or len(groups) > len(CHARGES)):
            raise ValueError("native account billing day is incomplete")
        if row["Estimated"]:
            raise billing_source.BillingPending("native account billing day is not final")
        charges = {}
        for group in groups:
            keys = group.get("Keys") if isinstance(group, dict) else None
            metrics = group.get("Metrics") if isinstance(group, dict) else None
            metric = metrics.get("UnblendedCost") if isinstance(metrics, dict) else None
            if (not isinstance(keys, list) or len(keys) != 1 or not isinstance(keys[0], str) or
                    keys[0] not in CHARGES or keys[0] in charges or not isinstance(metric, dict) or
                    metric.get("Unit") != "USD"):
                raise ValueError("native account billing contains adjustments or ambiguous charges")
            charges[keys[0]] = str(billing_source.amount(metric.get("Amount")))
        result.append({"period": period, "charges_usd": charges})
    return result


def cost(observation, proof, manifest, limits):
    if (not isinstance(proof, dict) or set(proof) != {"evaluation_receipt", "account_days", "read_at"}):
        raise ValueError("attributable billing proof is incomplete")
    lower = verify_campaign._instant(observation["window_started_at"])
    upper = verify_campaign._instant(observation["window_ended_at"])
    read_at = verify_campaign._instant(proof["read_at"])
    billing_source.validate_measurement(manifest["source_revision"], lower, upper, observation, read_at)
    estimate = contract(proof["evaluation_receipt"], manifest, limits, observation)
    days = billing_source.daily_amounts(observation)
    account = proof["account_days"]
    if days is None or not isinstance(account, list) or len(account) != len(days):
        raise ValueError("attributable billing requires every finalized native day")
    for (start, end, tagged), row in zip(days, account):
        if (not isinstance(row, dict) or set(row) != {"period", "charges_usd"} or
                row["period"] != {"Start": start.date().isoformat(), "End": end.date().isoformat()} or
                not isinstance(row["charges_usd"], dict) or set(row["charges_usd"]) - CHARGES):
            raise ValueError("attributable billing day differs from selected period")
        with localcontext() as context:
            context.prec = 128
            total = sum((billing_source.amount(value) for value in row["charges_usd"].values()), Decimal(0))
        if total != tagged:
            raise ValueError("account charges are not completely attributable to campaign")
    result = billing_source.cost_measurement(observation, float(estimate))
    result.update(attributed_period_usd=observation["tagged_actual_usd"],
                  basis=SCOPE + "; retention and cleanup charges remain unverified")
    return result


def inventory_cost(observation, proof, accepted, manifest, limits):
    if (not isinstance(proof, dict) or not selected(accepted) or
            proof.get("evaluation_receipt") != accepted["evaluation_receipt"]):
        raise ValueError("billing attribution differs from accepted inventory")
    return cost(observation, proof, manifest, limits)


def observe(config, accepted, observation, manifest, limits, *, clock, read=finalize.aws):
    document, _ = cost_estimate_source.accepted_document(
        accepted, manifest, json.loads(cost_estimate_source.measurement_plan_source.MAPPING.read_bytes()))
    estimate = contract(accepted["evaluation_receipt"], manifest, limits, observation)
    lower = verify_campaign._instant(observation["window_started_at"])
    upper = verify_campaign._instant(observation["window_ended_at"])
    if cost_estimate_source.validate_estimate(document, manifest, {
            "planned_start_at": lower.isoformat(), "expires_at": upper.isoformat()}, limits) != estimate:
        raise ValueError("attributable billing forecast differs from accepted estimate")
    before = billing_source.observe(config, manifest["campaign_id"], manifest["source_revision"], lower, upper, clock, read)
    comparable = lambda value: {key: item for key, item in value.items() if key != "read_at"}
    if comparable(before) != comparable(observation):
        raise ValueError("tagged billing changed before account readback")
    try:
        response = read(config["label"], "ce", "get-cost-and-usage", "--region", config["region"],
                        "--time-period", json.dumps(observation["period"], separators=(",", ":")),
                        "--granularity", "DAILY", "--metrics", "UnblendedCost", "--group-by", "Type=DIMENSION,Key=RECORD_TYPE",
                        "--filter", json.dumps({"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [config["account"]]}},
                                               separators=(",", ":")))
    except (OSError, TypeError, KeyError, ValueError):
        raise ValueError("independent account billing readback is unavailable") from None
    days = account_days(response, observation["period"])
    after = billing_source.observe(config, manifest["campaign_id"], manifest["source_revision"], lower, upper, clock, read)
    if comparable(after) != comparable(observation):
        raise ValueError("tagged billing changed during account readback")
    proof = {"evaluation_receipt": accepted["evaluation_receipt"], "account_days": days, "read_at": clock().isoformat()}
    cost(observation, proof, manifest, limits)
    return proof
