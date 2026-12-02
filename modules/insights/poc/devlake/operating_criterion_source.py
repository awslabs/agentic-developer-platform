"""Consume sealed operating sources without starting or repairing a campaign."""

import argparse
import hashlib
import json
import os
import re
import subprocess
from datetime import timedelta
from pathlib import Path

import attributed_billing_source
import billing_source
import campaign
import checkpoint_store
import cost_calculation
import cost_estimate_source
import criterion_producers
import operating_batch_source
import provider_profile_source
import resume_campaign
import source_reader
import verify_campaign
import worker_resource_source
import worker_cpu_source


ROOT = Path(__file__).resolve().parents[4]
MAPPING = ROOT / criterion_producers.MAPPING_PATH
OBSERVER = "independent-operating-criterion-source"
CRITERION = "S07-AC-01"
SCENARIO = "modules/insights/tests/devlake_poc/test_s07.py::test_freshness_and_bounds"
MEASUREMENTS = ("query_seconds", "jobs", "storage_gib_per_cell", "cost_usd")
LIMITS = ("controlled_updates", "minimum_observation_hours", "freshness_p95_minutes", "worker_vcpu_per_job",
          "worker_memory_mib_per_job", "incremental_storage_gib_per_cell", "total_incremental_budget_usd")


def opaque(value):
    return hashlib.sha256(value.encode()).hexdigest()


def evaluate(proof, manifest=None):
    campaign.campaign_schema.validate(proof["frozen"], "frozen")
    campaign.campaign_schema.validate(proof["limits"], "limits")
    state = {"reads": [], "query_seconds": [], "jobs": [], "storage_gib_per_cell": [], "cost_usd": None}
    complete_windows = True
    if not isinstance(proof["windows"], list) or len(proof["windows"]) != resume_campaign.WINDOWS:
        raise ValueError("operating criterion requires every sealed window")
    for index, window in enumerate(proof["windows"]):
        if (not isinstance(window, dict) or set(window) != {"batch_id", "batch_sha256", "reads", "measurements"} or
                window["batch_id"] != f"window-{index:02}" or
                not isinstance(window["batch_sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", window["batch_sha256"])):
            raise ValueError("operating criterion window identity is invalid")
        campaign.campaign_schema.validate(window, "batch")
        measured = window["measurements"]
        if not isinstance(measured, dict) or set(measured) - set(MEASUREMENTS):
            raise ValueError("operating criterion contains unsupported measurements")
        complete_windows = complete_windows and all(measured.get(field) for field in MEASUREMENTS)
        for job in measured.get("jobs", []):
            if (set(job) - {"vcpu", "memory_mib", "vcpu_lower_bound", "cpu_capacity"} or
                    job["vcpu"] is not None):
                raise ValueError("operating criterion cannot invent a CPU peak")
            if "cpu_capacity" in job:
                worker_cpu_source.validate_measurement(job["cpu_capacity"])
        cost = measured.get("cost_usd")
        if cost is not None and cost.get("billed") is not None:
            raise ValueError("operating criterion cannot promote incomplete billing")
        if cost is not None and ("billed_lower_bound_usd" in cost or "tagged_actual_usd" in cost):
            raise ValueError("operating windows cannot substitute for cumulative billing")
        state["reads"].extend(window["reads"])
        for field in MEASUREMENTS[:-1]:
            state[field].extend(measured.get(field, []))
        if "cost_usd" in measured:
            state["cost_usd"] = cost
    if "billing" in proof:
        billing = proof["billing"]
        if not isinstance(billing, dict) or set(billing) != {"receipt_sha256", "receipt"}:
            raise ValueError("operating criterion billing proof is invalid")
        receipt = billing["receipt"]
        if (not isinstance(receipt, dict) or
                set(receipt) - {"attribution"} != {"campaign_id", "source_revision", "parent_sha256", "observation"} or
                receipt["campaign_id"] != proof["campaign_id"] or receipt["parent_sha256"] != proof["checkpoint_sha256"] or
                not isinstance(receipt["source_revision"], str) or not re.fullmatch(r"[a-f0-9]{40}", receipt["source_revision"]) or
                billing["receipt_sha256"] != hashlib.sha256(json.dumps(
                    receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest() or
                not isinstance(receipt["observation"], dict)):
            raise ValueError("operating criterion billing differs from sealed campaign")
        observation = receipt["observation"]
        lower = verify_campaign._instant(observation.get("window_started_at"))
        upper = verify_campaign._instant(observation.get("window_ended_at"))
        duration = timedelta(hours=resume_campaign.WINDOWS * resume_campaign.WINDOW_HOURS)
        if (upper - lower < duration or "attribution" not in receipt and upper - lower != duration or
                any(not lower <= verify_campaign._instant(update["source_at"]) <= upper
                    for update in proof["frozen"]["updates"])):
            raise ValueError("operating criterion billing does not cover the frozen campaign")
        billing_source.validate_measurement(receipt["source_revision"], lower, upper, observation,
                                              verify_campaign._instant(observation.get("read_at")))
        estimated = state["cost_usd"].get("estimate") if isinstance(state["cost_usd"], dict) else None
        state["cost_usd"] = billing_source.cost_measurement(observation, estimated)
        if "attribution" in receipt:
            if manifest is None:
                raise ValueError("attributable operating billing requires the pinned manifest")
            state["cost_usd"] = attributed_billing_source.cost(observation, receipt["attribution"], manifest, proof["limits"])
            if any(window["measurements"].get("cost_usd", {}).get("estimate") != state["cost_usd"]["estimate"]
                   for window in proof["windows"]):
                raise ValueError("operating estimate differs from accepted billing perimeter")
    verified_estimate = None
    if cost_calculation.KEY in proof:
        if manifest is None:
            raise ValueError("calculated operating estimate requires the pinned manifest")
        verified_estimate = cost_calculation.verify(
            proof[cost_calculation.KEY], manifest, proof["limits"], proof["frozen"]["updates"])
        for window in proof["windows"]:
            cost = window["measurements"].get("cost_usd")
            if cost is not None and cost.get("estimate") != verified_estimate:
                raise ValueError("operating estimate differs from accepted calculation")
        if state["cost_usd"] is not None:
            state["cost_usd"] = {**state["cost_usd"], "qualification_basis": "accepted-calculated-estimate"}
        else:
            verified_estimate = None
    freshness = verify_campaign.freshness(proof["frozen"]["updates"], state["reads"], proof["limits"]["limits"])
    bounds = verify_campaign.operating_bounds(state, proof["limits"], verified_estimate=verified_estimate)
    outcome = ("fail" if "fail" in (freshness["status"], bounds["status"]) else
               "pass" if complete_windows and freshness["status"] == bounds["status"] == "pass" else "not-run")
    return {"freshness": freshness, "bounds": bounds}, outcome


def validate_receipt(receipt, row, manifest):
    pins = verify_campaign._pilot_pins(manifest)
    proof = receipt.get("observations") if isinstance(receipt, dict) else None
    if (not isinstance(receipt, dict) or receipt.get("criterion_id") != CRITERION or
            receipt.get("observer") != OBSERVER or receipt.get("scenario_id") != "SCN-01" or
            receipt.get("evidence_ref") != SCENARIO or row.get("criterion_id") != CRITERION or
            row.get("scenario_id") != "SCN-01" or row.get("scenario_reference") != SCENARIO or
            any(receipt.get(field) != value for field, value in pins.items()) or
            not isinstance(proof, dict) or set(proof) - {"billing", cost_calculation.KEY} != {
                "campaign_id", "checkpoint_sha256", "inventory_sha256", "frozen_sha256", "limits_sha256",
                "frozen", "limits", "windows", "checks"} or
            not isinstance(proof["campaign_id"], str) or not proof["campaign_id"] or
            manifest.get("campaign_id", proof["campaign_id"]) != proof["campaign_id"] or
            any(not isinstance(proof[field], str) or not re.fullmatch(r"[a-f0-9]{64}", proof[field])
                for field in ("checkpoint_sha256", "inventory_sha256", "frozen_sha256", "limits_sha256"))):
        raise ValueError("operating criterion differs from pinned source and scenario")
    checks, outcome = evaluate(proof, manifest)
    if "billing" in proof and proof["billing"]["receipt"]["source_revision"] != pins["source_revision"]:
        raise ValueError("operating billing differs from pinned revision")
    if any(job.get("cpu_capacity", {}).get("source_revision", pins["source_revision"]) != pins["source_revision"]
           for window in proof["windows"] for job in window["measurements"].get("jobs", [])):
        raise ValueError("operating CPU capacity differs from pinned revision")
    if proof["checks"] != checks or receipt.get("outcome") != outcome:
        raise ValueError("operating criterion differs from independently evaluated observations")


def measurements(config, store, campaign_id, revision, window, batch, frozen, inventory, clock):
    sources = config["windows"][f"window-{window:02}"]
    observed = batch["source_observations"]
    expected = {}
    if "served" in sources:
        parent = store.verify_chain(campaign_id, revision, window - 1)
        _, read_receipt, _ = operating_batch_source._served_receipts(
            store, campaign_id, revision, window, parent, frozen, sources["served"], clock)
        receipts = [receipt for update in frozen["updates"]
                    if update["update_id"] in sources["served"]["bindings"] and
                    (receipt := read_receipt(update["update_id"])) is not None]
        reads = [receipt["read"] for receipt in receipts]
        queries = {}
        for receipt in receipts:
            observation = receipt["read"]
            poll = (observation["read_at"], observation["evidence_ref"])
            if poll in queries and queries[poll] != receipt["query_seconds"]:
                raise ValueError("sealed served poll durations differ")
            queries[poll] = receipt["query_seconds"]
        expected["query_seconds"] = [duration for durations in queries.values() for duration in durations]
        if (batch["reads"] != reads or observed.get("served", {}).get("reads") != reads or
                observed.get("served", {}).get("query_seconds") != expected["query_seconds"]):
            raise ValueError("operating criterion differs from sealed served reads")
    elif batch["reads"] or "served" in observed:
        raise ValueError("operating criterion has unselected served reads")
    if "storage" in config:
        baseline = operating_batch_source._storage_baseline(config, inventory)
        current = operating_batch_source._storage_baseline(config, {"storage_baseline": observed.get("storage")})
        if (current["physical_bytes"] < baseline["physical_bytes"] or
                resume_campaign._instant(current["observed_at"]) < resume_campaign._instant(baseline["observed_at"])):
            raise ValueError("operating criterion storage differs from baseline")
        expected["storage_gib_per_cell"] = [(current["physical_bytes"] - baseline["physical_bytes"]) / 1073741824]
    if worker_resource_source.KEY in sources.get("workload", {}):
        expected["jobs"] = worker_resource_source.job_measurements(observed[worker_resource_source.KEY])
    if "billing" in config:
        expected["cost_usd"] = {"estimate": None, "billed": None,
                                "basis": "pending daily billing; no attributable estimate or bill"}
    if cost_estimate_source.KEY in config:
        accepted = cost_estimate_source.from_inventory(config, inventory, store, campaign_id, revision)
        expected["cost_usd"] = {"estimate": accepted["estimate_usd"], "billed": None,
                                "basis": "native accepted forecast; attributable actual bill remains unavailable"}
    if batch.get("measurements", {}) != expected:
        raise ValueError("operating criterion measurements differ from selected source readbacks")
    return expected


def observe(config, store, root, campaign_id, revision, clock=resume_campaign._clock):
    operating_batch_source.verify_inventory(config, store, campaign_id, revision)
    inventory_raw = store._read(campaign_id, revision, "source-inventory")
    inventory = json.loads(inventory_raw)
    final_digest = store.verify_final_chain(campaign_id, revision)
    previous = store.verify_chain(campaign_id, revision, resume_campaign.WINDOWS - 2)
    if store.restore(root, campaign_id, revision, "window", resume_campaign.WINDOWS - 1,
                     previous, allow_expired=True, clock=clock) != final_digest:
        raise ValueError("operating criterion checkpoint changed during restore")
    directory, frozen, limits, start = resume_campaign.admitted(root, campaign_id, revision, clock(), allow_expired=True)
    manifest = provider_profile_source.private_json(directory / "manifest.json")
    mapping_raw = MAPPING.read_bytes()
    if (manifest.get("campaign_id") != campaign_id or manifest.get("source_revision") != revision or
            manifest.get("acceptance_mapping_sha256") != hashlib.sha256(mapping_raw).hexdigest()):
        raise ValueError("operating criterion differs from accepted campaign inventory")
    row = verify_campaign.required_pilot_criteria(json.loads(mapping_raw))[CRITERION]
    state = resume_campaign._read_private(directory / "checkpoint.json", "checkpoint")
    if state["frozen_sha256"] != campaign._digest(frozen) or state["limits_sha256"] != campaign._digest(limits):
        raise ValueError("operating criterion sample or limits differ from checkpoint")
    windows = []
    for window in range(resume_campaign.WINDOWS):
        operating_batch_source.publish(config, store, root, campaign_id, revision, window, clock=clock, read_only=True)
        batch = resume_campaign._read_private(directory / f"window-{window:02}.json", "batch")
        measured = measurements(config, store, campaign_id, revision, window, batch, frozen, inventory, clock)
        windows.append({"batch_id": batch["batch_id"], "batch_sha256": campaign._digest(batch),
                        "reads": [{"update_id": opaque(read["update_id"]), "revision": opaque(read["revision"]),
                                   **{field: read[field] for field in ("authorized", "read_at", "observer", "evidence_ref")}}
                                  for read in batch["reads"]], "measurements": measured})
    proof = {"campaign_id": campaign_id, "checkpoint_sha256": final_digest,
             "inventory_sha256": hashlib.sha256(inventory_raw).hexdigest(),
             "frozen_sha256": campaign._digest(frozen), "limits_sha256": campaign._digest(limits),
             "frozen": {"sample_revision": opaque(frozen["sample_revision"]),
                        "updates": [{**{field: opaque(update[field]) for field in ("update_id", "revision", "provider")},
                                     "source_at": update["source_at"]} for update in frozen["updates"]]},
             "limits": {"approved": limits["approved"], "limits": {field: limits["limits"][field] for field in LIMITS}},
             "windows": windows}
    calculation = cost_estimate_source.calculation_proof(
        inventory.get(cost_estimate_source.KEY), store, campaign_id, revision)
    if calculation is not None:
        proof[cost_calculation.KEY] = calculation
    billing = operating_batch_source.read_billing(
        config, store, campaign_id, revision, final_digest, start,
        start + timedelta(hours=resume_campaign.WINDOWS * resume_campaign.WINDOW_HOURS), clock)
    if billing is not None:
        proof["billing"] = billing
    proof["checks"], outcome = evaluate(proof, manifest)
    receipt = {**verify_campaign._pilot_pins(manifest), "criterion_id": CRITERION, "scenario_id": "SCN-01",
               "observer": OBSERVER, "evidence_ref": SCENARIO, "outcome": outcome, "observations": proof}
    validate_receipt(receipt, row, manifest)
    operating_batch_source.verify_inventory(config, store, campaign_id, revision)
    if (store._read(campaign_id, revision, "source-inventory") != inventory_raw or
            store.verify_final_chain(campaign_id, revision) != final_digest):
        raise ValueError("operating criterion sources changed during observation")
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read sealed operating evidence without campaign effects")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--store-config", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--campaign-id", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get("GITHUB_REPOSITORY") != source_reader.REPOSITORY:
        raise ValueError("protected operating source workflow context is required")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, timeout=15).strip()
    if (not re.fullmatch(r"[a-f0-9]{40}", revision) or args.revision != revision or
            os.environ.get("SOURCE_REVISION") != revision or MAPPING.read_bytes() != subprocess.check_output(
                ["git", "show", "HEAD:" + criterion_producers.MAPPING_PATH], cwd=ROOT, timeout=15)):
        raise ValueError("operating source or mapping differs from accepted checkout")
    config = provider_profile_source.private_json(args.config)
    receipt = observe(config, checkpoint_store.Store(args.store_config), args.root, args.campaign_id, revision)
    raw = json.dumps(receipt, sort_keys=True, allow_nan=False).encode()
    if len(raw) > source_reader.MAX_RECEIPT_BYTES:
        raise ValueError("operating criterion exceeds the protected artifact bound")
    descriptor = os.open(args.output, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        output.write(raw)


if __name__ == "__main__":
    main()
