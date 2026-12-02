"""Read native, tagged AWS billing without treating a daily slice as a campaign bill."""

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext

import finalize
from verify_campaign import billing_amount as amount


MAX_BILLING_DAYS = 16


class BillingPending(ValueError):
    pass


def selection(config, campaign_id, revision):
    if (not isinstance(config, dict) or config.get("campaign_id") != campaign_id or
            config.get("source_revision") != revision or
            not isinstance(config.get("account"), str) or
            not re.fullmatch(r"[0-9]{12}", config["account"]) or
            not isinstance(config.get("role"), str) or
            not re.fullmatch(r"[A-Za-z0-9_+=,.@-]{1,64}", config["role"]) or
            not isinstance(config.get("label"), str) or not config["label"].strip() or
            config.get("region") != "us-east-1"):
        raise ValueError("selected billing account, role and campaign are required")
    return hashlib.sha256(json.dumps(
        {key: config[key] for key in ("campaign_id", "source_revision", "account", "role", "label", "region")},
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def billing_period(lower, end):
    """Bound read-only daily billing, including setup and the fourteen-day expiry."""
    if (not all(isinstance(value, datetime) and value.tzinfo is not None for value in (lower, end)) or
            not lower < end or end - lower > timedelta(days=MAX_BILLING_DAYS)):
        raise ValueError("bounded billing observation period required")
    start_day = lower.astimezone(timezone.utc).date()
    end_day = end.astimezone(timezone.utc).date()
    if end.astimezone(timezone.utc).time() != datetime.min.time():
        end_day += timedelta(days=1)
    if (end_day - start_day).days not in range(1, MAX_BILLING_DAYS + 2):
        raise ValueError("bounded billing observation period required")
    return {"Start": start_day.isoformat(), "End": end_day.isoformat()}


def pending(config, campaign_id, revision, lower, end):
    return {"scope": "pending-cumulative-daily-billing", "source_revision": revision,
            "selection_sha256": selection(config, campaign_id, revision),
            "period": billing_period(lower, end), "window_started_at": lower.isoformat(),
            "window_ended_at": end.isoformat()}


def daily_amounts(observed):
    rows = observed.get("daily_actual_usd")
    if rows is None:
        return None
    start = datetime.fromisoformat(observed["period"]["Start"]).replace(tzinfo=timezone.utc)
    end = datetime.fromisoformat(observed["period"]["End"]).replace(tzinfo=timezone.utc)
    if not isinstance(rows, list) or len(rows) != (end - start).days:
        raise ValueError("daily billing breakdown is incomplete")
    values = []
    for index, row in enumerate(rows):
        lower = start + timedelta(days=index)
        upper = lower + timedelta(days=1)
        if (not isinstance(row, dict) or set(row) != {"period", "usd"} or
                row["period"] != {"Start": lower.date().isoformat(), "End": upper.date().isoformat()}):
            raise ValueError("daily billing breakdown changes or repeats a billing day")
        values.append((lower, upper, amount(row["usd"])))
    with localcontext() as context:
        context.prec = 128
        if sum((value for _, _, value in values), Decimal(0)) != amount(observed["tagged_actual_usd"]):
            raise ValueError("daily billing breakdown differs from the tagged total")
    return values


def cost_measurement(observed, estimate):
    result = {"estimate": estimate, "billed": None, "basis": "tagged daily actual, incomplete attribution",
              "tagged_actual_usd": observed["tagged_actual_usd"]}
    days = daily_amounts(observed)
    if days is not None:
        lower = datetime.fromisoformat(observed["window_started_at"])
        upper = datetime.fromisoformat(observed["window_ended_at"])
        values = [value for start, end, value in days if lower <= start and end <= upper]
        if values:
            with localcontext() as context:
                context.prec = 128
                result["billed_lower_bound_usd"] = str(sum(values, Decimal(0)))
    return result


def validate_measurement(revision, lower, end, observed, now):
    required = {"scope", "source_revision", "selection_sha256", "currency", "period",
                "window_started_at", "window_ended_at", "read_at", "source", "attribution",
                "tagged_actual_usd", "estimate_usd", "campaign_billed_usd"}
    if (not isinstance(observed, dict) or set(observed) not in (required, required | {"daily_actual_usd"}) or
            observed["scope"] != "independent-tagged-daily-billing" or
            observed["source_revision"] != revision or
            not isinstance(observed["selection_sha256"], str) or
            not re.fullmatch(r"[a-f0-9]{64}", observed["selection_sha256"]) or
            observed["currency"] != "USD" or observed["period"] != billing_period(lower, end) or
            not isinstance(now, datetime) or now.tzinfo is None or
            datetime.fromisoformat(observed["period"]["End"]).date() > now.astimezone(timezone.utc).date() or
            observed["window_started_at"] != lower.isoformat() or
            observed["window_ended_at"] != end.isoformat() or
            observed["source"] != "aws-cost-explorer-unblended-cost" or
            observed["attribution"] != "campaign-tagged-account-daily-only" or
            observed["estimate_usd"] is not None or observed["campaign_billed_usd"] is not None or
            not isinstance(observed["tagged_actual_usd"], str)):
        raise ValueError("selected billing evidence is not attributable to campaign window")
    try:
        amount(observed["tagged_actual_usd"])
        read_at = datetime.fromisoformat(observed["read_at"])
        if (read_at.tzinfo is None or not end <= read_at <= now or
                datetime.fromisoformat(observed["period"]["End"]).date() >
                read_at.astimezone(timezone.utc).date()):
            raise ValueError("selected billing evidence differs from native readback")
    except (TypeError, InvalidOperation, ValueError) as error:
        raise ValueError("selected billing evidence is invalid") from error
    if "daily_actual_usd" in observed and observed["daily_actual_usd"] is None:
        raise ValueError("daily billing breakdown is incomplete")
    daily_amounts(observed)
    return observed


def validate_observation(config, campaign_id, revision, lower, end, observed, now):
    validate_measurement(revision, lower, end, observed, now)
    if observed["selection_sha256"] != selection(config, campaign_id, revision):
        raise ValueError("selected billing evidence is not attributable to campaign window")
    return observed


def observe(config, campaign_id, revision, lower, end, clock, read=finalize.aws):
    digest = selection(config, campaign_id, revision)
    now = clock()
    period = billing_period(lower, end)
    if not isinstance(now, datetime) or now.tzinfo is None or end > now:
        raise ValueError("bounded billing observation period required")
    start_day = datetime.fromisoformat(period["Start"]).date()
    end_day = datetime.fromisoformat(period["End"]).date()
    try:
        identity = read(config["label"], "sts", "get-caller-identity")
        if (not isinstance(identity, dict) or identity.get("Account") != config["account"] or
                not isinstance(identity.get("Arn"), str) or
                not identity["Arn"].startswith(
                    f"arn:aws:sts::{config['account']}:assumed-role/{config['role']}/")):
            raise ValueError("selected billing account or role differs")
    except (OSError, TypeError, KeyError, ValueError) as error:
        raise ValueError("independent billing readback is unavailable or has wrong authority") from error
    if end_day > now.astimezone(timezone.utc).date():
        raise BillingPending("billing UTC day is unfinished")
    try:
        tags = read(config["label"], "ce", "list-cost-allocation-tags", "--region", config["region"],
                    "--status", "Active", "--type", "UserDefined", "--tag-keys", "adp-campaign",
                    "--max-results", "1")
        entries = tags["CostAllocationTags"]
        if (not isinstance(entries, list) or len(entries) != 1 or tags.get("NextToken") or
                len(json.dumps(tags)) > 16384 or
                entries[0].get("TagKey") != "adp-campaign" or
                entries[0].get("Type") != "UserDefined" or entries[0].get("Status") != "Active"):
            raise ValueError("selected campaign cost allocation tag is not active")
        activated_at = datetime.fromisoformat(entries[0]["LastUpdatedDate"])
        if activated_at.tzinfo is None or activated_at > lower:
            raise ValueError("selected campaign cost allocation tag was not active before window")
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as error:
        raise ValueError("selected campaign cost allocation tag readback is unavailable") from error
    try:
        response = read(
            config["label"], "ce", "get-cost-and-usage", "--region", config["region"],
            "--time-period", json.dumps(period, separators=(",", ":")), "--granularity", "DAILY",
            "--metrics", "UnblendedCost", "--filter", json.dumps({"And": [
                {"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [config["account"]]}},
                {"Tags": {"Key": "adp-campaign", "Values": [campaign_id], "MatchOptions": ["EQUALS"]}},
            ]}, separators=(",", ":")))
    except (OSError, TypeError, KeyError, ValueError) as error:
        raise ValueError("independent billing readback is unavailable or has wrong authority") from error
    days = (end_day - start_day).days
    rows = response.get("ResultsByTime") if isinstance(response, dict) else None
    if (not isinstance(rows, list) or len(rows) != days or response.get("NextPageToken") or
            len(json.dumps(response)) > 65536):
        raise ValueError("independent billing readback is incomplete")
    amounts = []
    pending_days = False
    for index, row in enumerate(rows):
        expected = {"Start": (start_day + timedelta(days=index)).isoformat(),
                    "End": (start_day + timedelta(days=index + 1)).isoformat()}
        try:
            if (row["TimePeriod"] != expected or row.get("Groups", []) or
                    row["Total"]["UnblendedCost"]["Unit"] != "USD"):
                raise ValueError("unfinalized or foreign billing day")
            if row["Estimated"] is not False and row["Estimated"] is not True:
                raise ValueError("billing finality is missing")
            native_amount = row["Total"]["UnblendedCost"]["Amount"]
            if not isinstance(native_amount, str):
                raise ValueError("non-native billing amount")
            value = amount(native_amount)
            if not value.is_finite() or value < 0 or value > 10 ** 9:
                raise ValueError("invalid billing amount")
        except (KeyError, TypeError, InvalidOperation, ValueError) as error:
            raise ValueError("independent billing day is estimated, unbounded or incomplete") from error
        pending_days |= row["Estimated"] is True
        amounts.append(value)
    if pending_days:
        raise BillingPending("billing UTC day is not final")
    observed_at = clock()
    if observed_at.tzinfo is None or observed_at < now:
        raise ValueError("independent billing readback clock changed")
    with localcontext() as context:
        context.prec = 128
        total = str(sum(amounts, Decimal(0)))
    return {"scope": "independent-tagged-daily-billing", "source_revision": revision,
            "selection_sha256": digest, "currency": "USD", "period": period,
            "window_started_at": lower.isoformat(), "window_ended_at": end.isoformat(),
            "read_at": observed_at.isoformat(),
            "source": "aws-cost-explorer-unblended-cost", "attribution": "campaign-tagged-account-daily-only",
            "tagged_actual_usd": total, "estimate_usd": None,
            "daily_actual_usd": [{"period": row["TimePeriod"], "usd": str(value)}
                                 for row, value in zip(rows, amounts)],
            "campaign_billed_usd": None}
