"""Consume an accepted campaign forecast without manufacturing billed cost."""

import base64
import hashlib
import json
import re
from decimal import Decimal

import evaluation_contract
import measurement_plan
import measurement_plan_source
import verify_campaign
from provider_profile_source import private_json


KEY = "cost_estimate"
FIELD = "approved_limits_retention_rubric_and_evidence_refs"
SCOPE = "native-accepted-campaign-cost-estimate"
CATEGORIES = {"compute", "storage", "transfer", "provider", "retained"}


def selection(config):
    selected = config.get(KEY)
    if (not isinstance(selected, dict) or set(selected) != {"definition", "config"} or
            any(not isinstance(value, str) or not value.startswith("/") for value in selected.values())):
        raise ValueError("cost estimate requires private accepted-definition and native-source paths")
    return selected


def context(store, campaign_id, revision):
    raw = store._read(campaign_id, revision, "initial")
    initial = store.verify_chain(campaign_id, revision, -1)
    if hashlib.sha256(raw).hexdigest() != initial:
        raise ValueError("cost estimate campaign snapshot differs")
    try:
        snapshot = json.loads(raw)
        documents = {name: json.loads(base64.b64decode(snapshot["files"][name + ".json"], validate=True))
                     for name in ("manifest", "launch", "approved-limits")}
        manifest, launch, limits = (documents[name] for name in ("manifest", "launch", "approved-limits"))
        if (snapshot["campaign_id"] != campaign_id or snapshot["revision"] != revision or
                manifest["campaign_id"] != campaign_id or manifest["source_revision"] != revision or
                launch["campaign_id"] != campaign_id or launch["revision"] != revision or
                limits["approved"] is not True or launch["limits_sha256"] != measurement_plan.digest(limits)):
            raise ValueError
        verify_campaign._instant(launch["planned_start_at"])
        verify_campaign._instant(launch["expires_at"])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("cost estimate requires the sealed launch, approved limits and manifest") from error
    mapping_raw = measurement_plan_source.MAPPING.read_bytes()
    if manifest.get("acceptance_mapping_sha256") != hashlib.sha256(mapping_raw).hexdigest():
        raise ValueError("cost estimate acceptance mapping differs")
    return initial, manifest, launch, limits, json.loads(mapping_raw)


def amount(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,6})?", value):
        raise ValueError("cost estimate requires finite nonnegative decimal USD amounts")
    return Decimal(value)


def validate_estimate(document, manifest, launch, limits):
    if (not isinstance(document, dict) or set(document) != {
            "schema_version", "campaign_id", "source_revision", "starts_at", "through_at", "currency", "items", "total_usd"} or
            document["schema_version"] != "campaign-cost-estimate/1" or document["currency"] != "USD" or
            document["campaign_id"] != manifest["campaign_id"] or document["source_revision"] != manifest["source_revision"] or
            not isinstance(document["items"], dict) or set(document["items"]) != CATEGORIES):
        raise ValueError("cost estimate omits or changes the campaign, currency or cost categories")
    start, end = (verify_campaign._instant(document[field]) for field in ("starts_at", "through_at"))
    if not start <= verify_campaign._instant(launch["planned_start_at"]) < verify_campaign._instant(launch["expires_at"]) <= end:
        raise ValueError("cost estimate does not cover the planned campaign and expiry")
    values = []
    for item in document["items"].values():
        if (not isinstance(item, dict) or set(item) != {"usd", "basis"} or
                not isinstance(item["basis"], str) or not item["basis"].strip() or len(item["basis"]) > 4096):
            raise ValueError("cost estimate requires an explicit basis for every category")
        values.append(amount(item["usd"]))
    total = amount(document["total_usd"])
    if total != sum(values, Decimal(0)):
        raise ValueError("cost estimate total differs from its itemized forecast")
    ceiling = verify_campaign._number(limits["limits"]["total_incremental_budget_usd"])
    frozen_ceiling = json.loads(measurement_plan.CONTRACTS["pilot_bounds"].read_bytes())["limits"]["total_incremental_budget_usd"]
    if ceiling > frozen_ceiling or total > Decimal(str(ceiling)):
        raise ValueError("accepted cost estimate exceeds the approved or frozen campaign ceiling")
    return total


def validate(proof, store, campaign_id, revision):
    initial, manifest, launch, limits, mapping = context(store, campaign_id, revision)
    if (not isinstance(proof, dict) or set(proof) != {"scope", "initial_sha256", "evaluation_receipt", "record"} or
            proof["scope"] != SCOPE or proof["initial_sha256"] != initial):
        raise ValueError("cost estimate differs from the sealed campaign")
    document, native = accepted_document(proof, manifest, mapping)
    total = validate_estimate(document, manifest, launch, limits)
    if "cost_calculation" in native["definition"]:
        import cost_calculation
        cost_calculation.validate_forecast(native["definition"][cost_calculation.KEY], document)
    return {"scope": SCOPE, "source_revision": revision, "currency": "USD",
            "estimate_usd": float(total), "starts_at": document["starts_at"], "through_at": document["through_at"],
            "proof_sha256": measurement_plan.digest(proof), "requirement_revision": native["requirement_revision"]}


def calculation_proof(proof, store, campaign_id, revision):
    if proof is None:
        return None
    validate(proof, store, campaign_id, revision)
    if "cost_calculation" not in proof["evaluation_receipt"]["observations"][evaluation_contract.KEY]["definition"]:
        return None
    initial, _, launch, _, _ = context(store, campaign_id, revision)
    return {"evaluation_receipt": proof["evaluation_receipt"], "initial_sha256": initial,
            "campaign_started_at": launch["planned_start_at"], "campaign_expires_at": launch["expires_at"]}


def accepted_document(proof, manifest, mapping):
    if (not isinstance(proof, dict) or set(proof) != {"scope", "initial_sha256", "evaluation_receipt", "record"} or
            proof["scope"] != SCOPE or not isinstance(proof["initial_sha256"], str) or
            not measurement_plan.DIGEST.fullmatch(proof["initial_sha256"])):
        raise ValueError("cost estimate differs from the sealed campaign")
    row = verify_campaign.required_pilot_criteria(mapping)[evaluation_contract.CRITERION_ID]
    receipt = proof["evaluation_receipt"]
    if (not isinstance(receipt, dict) or receipt.get("criterion_id") != row["criterion_id"] or
            receipt.get("scenario_id") != row["scenario_id"] or
            any(receipt.get(field) != value for field, value in verify_campaign._pilot_pins(manifest).items())):
        raise ValueError("cost estimate receipt differs from selected campaign pins")
    evaluation_contract.validate_receipt(receipt, row, manifest)
    native = receipt["observations"][evaluation_contract.KEY]
    selected = native["definition"]["readiness"][FIELD]
    record = proof["record"]
    if (not isinstance(record, dict) or set(record) != {"field", "state", "details"} or
            record["field"] != FIELD or record["state"] != "recorded" or selected["state"] != "recorded" or
            measurement_plan.digest(record) != selected["record_sha256"] or
            not isinstance(record["details"], dict) or KEY not in record["details"]):
        raise ValueError("cost estimate record is not bound to native acceptance")
    document = record["details"][KEY]
    if not isinstance(document, dict):
        raise ValueError("cost estimate document is invalid")
    if verify_campaign._instant(native["accepted_at"]) > verify_campaign._instant(document.get("starts_at")):
        raise ValueError("cost estimate was accepted after its forecast period started")
    return document, native


def observe(config, store, campaign_id, revision, *, clock, read=None, request=None):
    selected = selection(config)
    initial, manifest, _, _, mapping = context(store, campaign_id, revision)
    definition, source = private_json(selected["definition"]), private_json(selected["config"])
    receipt = measurement_plan_source.observe(
        manifest, mapping, definition, source, read=read, request=request, clock=clock, contract=evaluation_contract)
    record = private_json(source["readiness_records"][FIELD])
    proof = {"scope": SCOPE, "initial_sha256": initial, "evaluation_receipt": receipt, "record": record}
    validate(proof, store, campaign_id, revision)
    return proof


def from_inventory(config, inventory, store, campaign_id, revision):
    proof = inventory.get(KEY)
    if KEY not in config:
        if proof is not None:
            raise ValueError("unselected accepted cost estimate")
        return None
    selection(config)
    return validate(proof, store, campaign_id, revision)


def validate_batch(batch, estimate):
    observed = batch.get("source_observations", {}).get(KEY)
    if observed != estimate:
        raise ValueError("batch cost estimate differs from accepted inventory")
    if estimate is not None:
        cost = batch.get("measurements", {}).get("cost_usd")
        if (not isinstance(cost, dict) or type(cost.get("estimate")) not in (int, float) or
                cost["estimate"] != estimate["estimate_usd"] or cost.get("billed") is not None):
            raise ValueError("batch cost estimate differs from accepted inventory")
