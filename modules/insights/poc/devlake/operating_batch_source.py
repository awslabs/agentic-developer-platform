"""Publish an operating batch from independent Product and provider readbacks."""

import argparse
import base64
import hashlib
import json
import math
import os
import re
import sys
import time
from datetime import timedelta
from pathlib import Path

import attributed_billing_source
import billing_source
import checkpoint_store
import collection_result_source
import cost_estimate_source
import native_source
import provider_profile_source
import resume_campaign
import served_result_source
import workload_source
import worker_resource_source
import worker_cpu_source


class PreflightIncomplete(ValueError):
    def __init__(self, report):
        super().__init__("authorized served reads, resource measurements and billed-cost producers are not connected")
        self.report = report


def _selection_digest(sources):
    def without_authorization(value):
        if isinstance(value, dict):
            return {key: without_authorization(item) for key, item in value.items()
                    if key != "authorization"}
        if isinstance(value, list):
            return [without_authorization(item) for item in value]
        return value

    return resume_campaign.campaign._digest(without_authorization(sources))


def _served_receipts(store, campaign_id, revision, window, parent, frozen, source, clock):
    selector = {**source, "gateway": {key: value for key, value in source["gateway"].items()
                                      if key != "authorization"}}
    selection = resume_campaign.campaign._digest(selector)
    frozen_digest = resume_campaign.campaign._digest(frozen)
    updates = {update["update_id"]: update for update in frozen["updates"]}
    def stage(update_id):
        return f"served-{window:02}-{hashlib.sha256(update_id.encode()).hexdigest()}"

    def read(update_id):
        try:
            raw = store._read(campaign_id, revision, stage(update_id))
        except checkpoint_store.MissingSnapshot:
            return None
        try:
            receipt = json.loads(raw)
            observation = receipt["read"]
            seconds = receipt["query_seconds"]
            timestamp = resume_campaign._instant(observation["read_at"])
            if (json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode() != raw or
                    {key: receipt[key] for key in ("campaign_id", "source_revision", "window",
                                                   "parent_sha256", "frozen_sha256", "selection_sha256")} !=
                    {"campaign_id": campaign_id, "source_revision": revision, "window": window,
                     "parent_sha256": parent, "frozen_sha256": frozen_digest,
                     "selection_sha256": selection} or
                    set(receipt) != {"campaign_id", "source_revision", "window", "parent_sha256",
                                     "frozen_sha256", "selection_sha256", "read", "query_seconds"} or
                    not isinstance(observation, dict) or observation.get("update_id") != update_id or
                    observation.get("revision") != updates[update_id]["revision"] or
                    observation.get("authorized") is not True or
                    observation.get("observer") != "authenticated-insights-results-reader" or
                    not isinstance(observation.get("evidence_ref"), str) or
                    not re.fullmatch(r"sha256:[0-9a-f]{64}", observation["evidence_ref"]) or
                    timestamp < resume_campaign._instant(updates[update_id]["source_at"]) or
                    timestamp > clock() or
                    not isinstance(seconds, list) or len(seconds) != 2 or
                    any(type(value) not in (int, float) or not math.isfinite(value) or value < 0
                        for value in seconds)):
                raise ValueError("served read receipt differs from frozen source or predecessor")
        except (TypeError, KeyError, UnicodeError, ValueError) as error:
            raise ValueError("served read receipt is missing or invalid") from error
        return receipt

    def persist(update_id, observation, seconds):
        existing = read(update_id)
        if existing is not None:
            return existing
        if store.verify_chain(campaign_id, revision, window - 1) != parent:
            raise ValueError("served read predecessor changed")
        receipt = {"campaign_id": campaign_id, "source_revision": revision, "window": window,
                   "parent_sha256": parent, "frozen_sha256": frozen_digest,
                   "selection_sha256": selection, "read": observation, "query_seconds": seconds}
        raw = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
        try:
            store.client.put_object(
                Bucket=store.config["bucket"], Key=store._key(campaign_id, revision, stage(update_id)),
                ExpectedBucketOwner=store.config["bucket_owner"], Body=raw, IfNoneMatch="*",
                ServerSideEncryption="aws:kms", SSEKMSKeyId=store.config["kms_key_id"])
        except Exception:
            if read(update_id) is None:
                raise ValueError("served read publication is unavailable") from None
        result = read(update_id)
        if result is None:
            raise ValueError("served read publication lacks readback")
        return result

    return updates, read, persist


def _workload_selection(sources):
    selected = sources.get("workload")
    if selected is not None:
        job = sources["collection"].get("job")
        selected_job = selected.get("job")
        if (not isinstance(job, dict) or not isinstance(selected_job, dict) or
                any(not isinstance(job.get(field), str) or not job[field] or
                    selected_job.get(field) != job[field]
                    for field in ("tenant_id", "product_id", "project_id", "job_id", "url")) or
                type(selected.get("sample_count")) is not int or
                not 1 <= selected["sample_count"] <= 240):
            raise ValueError("selected worker workload differs from Product collection")
        workload_source._selection(selected)
        if worker_resource_source.KEY in selected:
            worker_resource_source.selection(selected[worker_resource_source.KEY])
        if worker_cpu_source.KEY in selected:
            worker_cpu_source.selection(selected)
            if worker_resource_source.KEY not in selected:
                raise ValueError("CPU capacity requires the independently measured worker history")
    return selected


def _inventory_bytes(config, campaign_id, revision):
    windows = config.get("windows") if isinstance(config, dict) else None
    expected = {f"window-{window:02}" for window in range(resume_campaign.WINDOWS)}
    if (not isinstance(config, dict) or config.get("campaign_id") != campaign_id or
            config.get("source_revision") != revision or
            not isinstance(windows, dict) or set(windows) != expected or
            any(not isinstance(sources, dict) or
                not {"collection", "profile"}.issubset(sources) or
                set(sources) - {"collection", "profile", "served", "workload"} or
                any(not isinstance(sources[key], dict) or sources[key].get("source_revision") != revision
                    for key in sources)
                for sources in windows.values())):
        raise ValueError("complete pinned operating source inventory required before fixture effects")
    for sources in windows.values():
        _workload_selection(sources)
    if config.get("billing") is not None:
        billing_source.selection(config["billing"], campaign_id, revision)
    if "shared_state" in config:
        import shared_state_source
        shared_state_source.selection(config["shared_state"])
    if "retained_reads" in config:
        import retained_read_source
        retained_read_source.selection(config["retained_reads"])
    if "disabled_mode" in config:
        import disabled_mode_source
        disabled_mode_source.selection(config["disabled_mode"])
    if cost_estimate_source.KEY in config:
        cost_estimate_source.selection(config)
    return json.dumps({"campaign_id": campaign_id, "source_revision": revision,
                       "selection_sha256": _selection_digest(config)},
                      sort_keys=True, separators=(",", ":")).encode()


def _storage_baseline(config, raw):
    baseline = raw.get("storage_baseline") if isinstance(raw, dict) else None
    database = config.get("storage")
    if database is None:
        if baseline is not None:
            raise ValueError("unselected physical storage baseline")
        return None
    if (not isinstance(baseline, dict) or
            baseline.get("scope") != "independent-physical-database-storage" or
            baseline.get("source_revision") != config["source_revision"] or
            baseline.get("target_sha256") != collection_result_source.storage_target(database) or
            type(baseline.get("physical_bytes")) is not int or baseline["physical_bytes"] < 0):
        raise ValueError("selected physical storage baseline differs")
    resume_campaign._instant(baseline.get("observed_at"))
    return baseline


def publish_inventory(config, store, campaign_id, revision,
                      storage=collection_result_source.observe_storage,
                      estimate=cost_estimate_source.observe, clock=resume_campaign._clock):
    raw = _inventory_bytes(config, campaign_id, revision)
    try:
        existing = store._read(campaign_id, revision, "source-inventory")
    except checkpoint_store.MissingSnapshot:
        existing = None
    if existing is not None:
        verify_inventory(config, store, campaign_id, revision)
        return hashlib.sha256(existing).hexdigest()
    if config.get("storage") is not None:
        baseline = storage(config["storage"], revision)
        _storage_baseline(config, {"storage_baseline": baseline})
        selected = json.loads(raw)
        selected["storage_baseline"] = baseline
        raw = json.dumps(selected, sort_keys=True, separators=(",", ":")).encode()
    if cost_estimate_source.KEY in config:
        selected = json.loads(raw)
        selected[cost_estimate_source.KEY] = estimate(config, store, campaign_id, revision, clock=clock)
        cost_estimate_source.from_inventory(config, selected, store, campaign_id, revision)
        attributed_billing_source.validate_inventory(config, selected[cost_estimate_source.KEY], store, campaign_id, revision)
        raw = json.dumps(selected, sort_keys=True, separators=(",", ":")).encode()
    if len(raw) > checkpoint_store.MAX_SNAPSHOT:
        raise ValueError("source inventory exceeds the private snapshot bound")
    for sources in config["windows"].values():
        history = sources.get("workload", {}).get(worker_resource_source.KEY)
        if history is not None:
            worker_resource_source.policy(config, json.loads(raw), store, campaign_id, revision, history)
    try:
        store.client.put_object(
            Bucket=store.config["bucket"], Key=store._key(campaign_id, revision, "source-inventory"),
            ExpectedBucketOwner=store.config["bucket_owner"], Body=raw, IfNoneMatch="*",
            ServerSideEncryption="aws:kms", SSEKMSKeyId=store.config["kms_key_id"])
    except Exception:
        if store._read(campaign_id, revision, "source-inventory") != raw:
            raise ValueError("conflicting or unavailable source inventory") from None
    verify_inventory(config, store, campaign_id, revision)
    return hashlib.sha256(raw).hexdigest()


def verify_inventory(config, store, campaign_id, revision):
    raw = store._read(campaign_id, revision, "source-inventory")
    try:
        selected = json.loads(raw)
        baseline = _storage_baseline(config, selected)
        if baseline is not None:
            del selected["storage_baseline"]
        estimate = cost_estimate_source.from_inventory(config, selected, store, campaign_id, revision)
        attributed_billing_source.validate_inventory(config, selected.get(cost_estimate_source.KEY), store, campaign_id, revision)
        for sources in config["windows"].values():
            history = sources.get("workload", {}).get(worker_resource_source.KEY)
            if history is not None:
                worker_resource_source.policy(config, selected, store, campaign_id, revision, history)
        if estimate is not None:
            del selected[cost_estimate_source.KEY]
        if (json.dumps(selected, sort_keys=True, separators=(",", ":")).encode() !=
                _inventory_bytes(config, campaign_id, revision) or
                json.dumps(json.loads(raw), sort_keys=True, separators=(",", ":")).encode() != raw):
            raise ValueError("selected source inventory differs from sealed campaign")
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError("selected source inventory differs from sealed campaign") from error


def preflight(config, campaign_id, revision, inventory=None):
    if (not isinstance(campaign_id, str) or not checkpoint_store.CAMPAIGN.fullmatch(campaign_id) or
            not isinstance(revision, str) or not checkpoint_store.SHA.fullmatch(revision)):
        raise ValueError("pinned campaign identity required before source readiness")
    _inventory_bytes(config, campaign_id, revision)
    missing = []
    for name, sources in sorted(config["windows"].items()):
        for field in ("served", "workload"):
            if field not in sources:
                missing.append(name + ":" + field)
        if "workload" in sources and worker_resource_source.KEY not in sources["workload"]:
            missing.append(name + ":" + worker_resource_source.KEY)
    for field in ("storage", "billing", cost_estimate_source.KEY):
        if config.get(field) is None:
            missing.append(field)
    report = {"scope": "campaign-source-readiness", "source_revision": revision,
              "selection_sha256": _selection_digest(config), "status": "incomplete",
              "missing_sources": missing, "missing_pilot": None, "missing_closure": None}
    if missing:
        raise PreflightIncomplete(report)
    for sources in config["windows"].values():
        job, database = collection_result_source.selection(sources["collection"], revision)
        collection_result_source.database_selection(database)
        _, _, profile = provider_profile_source.validate_selection(sources["profile"], revision)
        served, _ = served_result_source.selection(sources["served"], revision)
        if any(job[field] != target.get(field) for target in (profile, served)
               for field in ("tenant_id", "product_id", "project_id")):
            raise ValueError("operating source project scopes differ")
        if collection_result_source.storage_target(database) != collection_result_source.storage_target(config["storage"]):
            raise ValueError("operating storage differs from selected collection database")
    collection_result_source.database_selection(config["storage"])
    for path in cost_estimate_source.selection(config).values():
        provider_profile_source.private_json(path)
    import criterion_inventory
    observed = (inventory or criterion_inventory.pinned_inventory)()
    report.update(criterion_inventory.readiness(observed, revision))
    if report["missing_pilot"] or report["missing_closure"]:
        raise PreflightIncomplete(report)
    report["status"] = "ready"
    return report


def publish(config, store, root, campaign_id, revision, window,
            collection=collection_result_source.collect,
            profile=provider_profile_source.collect_campaign,
            served=served_result_source.collect,
            storage=collection_result_source.observe_storage,
            clock=resume_campaign._clock, sleeper=time.sleep,
            workload_admit=workload_source.admit, workload_sample=workload_source.persist_sample,
            workload_termination=workload_source.observe_termination, read_only=False):
    if type(window) is not int or window not in range(resume_campaign.WINDOWS):
        raise ValueError("bounded observation window required")
    name = f"window-{window:02}"
    windows = config.get("windows") if isinstance(config, dict) else None
    sources = windows.get(name) if isinstance(windows, dict) else None
    if (not isinstance(config, dict) or config.get("campaign_id") != campaign_id or
            config.get("source_revision") != revision or
            not isinstance(sources, dict) or
            not {"collection", "profile"}.issubset(sources) or
            set(sources) - {"collection", "profile", "served", "workload"} or
            any(not isinstance(sources[key], dict) or sources[key].get("source_revision") != revision
                for key in sources)):
        raise ValueError("selected collection and provider sources are unavailable")
    job = sources["collection"].get("job")
    gateway = sources["profile"].get("gateway")
    if (not isinstance(job, dict) or not isinstance(gateway, dict) or
            any(job.get(field) != gateway.get(field) or not isinstance(job.get(field), str)
                for field in ("tenant_id", "product_id", "project_id"))):
        raise ValueError("collection and provider project scopes differ")
    selected_workload = _workload_selection(sources)
    served_gateway = sources.get("served", {}).get("gateway")
    if "served" in sources and (not isinstance(served_gateway, dict) or
                                any(job[field] != served_gateway.get(field)
                                    for field in ("tenant_id", "product_id", "project_id"))):
        raise ValueError("served result project scope differs from collection")
    verify_inventory(config, store, campaign_id, revision)
    accepted_estimate = cost_estimate_source.from_inventory(
        config, json.loads(store._read(campaign_id, revision, "source-inventory")), store, campaign_id, revision)
    selection_digest = _selection_digest(sources)
    parent = store.verify_chain(campaign_id, revision, window - 1)
    try:
        sealed = store._read(campaign_id, revision, checkpoint_store._stage("batch", window))
    except checkpoint_store.MissingSnapshot:
        sealed = None
    if sealed is not None:
        snapshot = json.loads(sealed)
        batch = json.loads(base64.b64decode(snapshot["files"][name + ".json"], validate=True))
        if (snapshot.get("parent_sha256") != parent or batch.get("batch_id") != name or
                batch.get("campaign_id") != campaign_id or batch.get("source_revision") != revision or
                batch.get("selection_sha256") != selection_digest or
                batch.get("producer") != "independent-collection-and-profile" or
                batch.get("reads") != batch.get("source_observations", {}).get("served", {}).get("reads", [])):
            raise ValueError("sealed source batch differs from selected campaign")
        cost_estimate_source.validate_batch(batch, accepted_estimate)
        worker_resource_source.validate_batch(config, selected_workload, batch, store, campaign_id, revision,
                                              window, parent, clock)
        return {"scope": "independent-operating-batch", "status": "incomplete", "replayed": True}

    if read_only:
        raise ValueError("sealed operating source batch is missing")
    predecessor = "initial" if window == 0 else "window"
    prior_window = None if window == 0 else window - 1
    if store.restore(root, campaign_id, revision, predecessor, prior_window,
                     None if window == 0 else store.verify_chain(campaign_id, revision, window - 2)) != parent:
        raise ValueError("source predecessor changed during restore")
    directory, frozen, _, start = resume_campaign.admitted(root, campaign_id, revision, clock())
    manifest = provider_profile_source.private_json(directory / "manifest.json")
    end = start + timedelta(hours=(window + 1) * resume_campaign.WINDOW_HOURS)
    lower = start + timedelta(hours=window * resume_campaign.WINDOW_HOURS)
    deadline = end + timedelta(minutes=resume_campaign.BATCH_GRACE_MINUTES)
    observed_served = None
    receipts = {}
    if "served" in sources:
        updates, read_receipt, persist = _served_receipts(
            store, campaign_id, revision, window, parent, frozen, sources["served"], clock)
        receipts = {update_id: receipt for update_id in sources["served"]["bindings"]
                    if (receipt := read_receipt(update_id)) is not None}

    def observe_served():
        try:
            observed = served(sources["served"], frozen, revision)
        except native_source.ProjectionPending:
            return None
        if (not isinstance(observed, dict) or
                observed.get("scope") != "independent-served-result-measurement" or
                observed.get("source_revision") != revision or
                not isinstance(observed.get("reads"), list) or
                not isinstance(observed.get("query_seconds"), list) or
                len(observed["query_seconds"]) != 2):
            raise ValueError("independent served result source is incomplete")
        lower = start + timedelta(hours=window * resume_campaign.WINDOW_HOURS)
        for read in observed["reads"]:
            update = updates.get(read.get("update_id")) if isinstance(read, dict) else None
            source_time = resume_campaign._instant(update["source_at"]) if update else None
            if (not update or read["update_id"] not in sources["served"]["bindings"] or
                    source_time < lower or (source_time > end if window == 11 else source_time >= end)):
                raise ValueError("served result belongs to a different frozen window")
            if read["update_id"] not in receipts:
                receipts[read["update_id"]] = persist(read["update_id"], read, observed["query_seconds"])
        return observed

    admitted_workload = None
    sample_index = 0
    while clock() < end:
        if selected_workload is not None and clock() >= lower and sample_index < selected_workload["sample_count"]:
            if admitted_workload is None:
                admitted_workload = workload_admit(selected_workload, store, campaign_id, window, parent,
                                                  allow_create=True)
            try:
                workload_sample(selected_workload, admitted_workload, store, campaign_id, window,
                                sample_index, parent)
            except ValueError as error:
                if not isinstance(error, workload_source.MetricsNotReady) and str(error) not in (
                                      "worker attempt is not admitted by Product",
                                      "admitted worker Pod is missing or ambiguous"):
                    raise
            else:
                sample_index += 1
        if "served" in sources and clock() >= start + timedelta(hours=window * resume_campaign.WINDOW_HOURS):
            observed_served = observe_served()
        remaining = (end - clock()).total_seconds()
        if remaining > 0:
            pending_worker = selected_workload is not None and sample_index < selected_workload["sample_count"]
            sleeper(min(5 if pending_worker else 60, remaining))
    if clock() >= deadline:
        raise ValueError("independent source batch missed its window")
    if "served" in sources:
        observed_served = observe_served()
        if observed_served is None:
            raise ValueError("selected served result projection remained pending at window boundary")
        queries = {}
        for update in frozen["updates"]:
            receipt = receipts.get(update["update_id"])
            if receipt is None:
                continue
            read = receipt["read"]
            poll = (read["read_at"], read["evidence_ref"])
            if poll in queries and queries[poll] != receipt["query_seconds"]:
                raise ValueError("served poll durations differ across durable read receipts")
            queries[poll] = receipt["query_seconds"]
        observed_served = {**observed_served,
                           "reads": [receipts[update["update_id"]]["read"] for update in frozen["updates"]
                                     if update["update_id"] in receipts],
                           "query_seconds": [second for durations in queries.values() for second in durations]}
    observed_collection = collection(sources["collection"], revision)
    observed_profile = profile(sources["profile"], manifest, revision)
    observed_storage = None
    if config.get("storage") is not None:
        selected = json.loads(store._read(campaign_id, revision, "source-inventory"))
        baseline = _storage_baseline(config, selected)
        if config["storage"] != sources["collection"].get("database"):
            raise ValueError("selected physical storage database differs from collection")
        observed_storage = storage(config["storage"], revision)
        _storage_baseline(config, {"storage_baseline": observed_storage})
        if (resume_campaign._instant(baseline["observed_at"]) >
                resume_campaign._instant(observed_storage["observed_at"]) or
                observed_storage["physical_bytes"] < baseline["physical_bytes"]):
            raise ValueError("physical storage baseline or current readback differs")
    try:
        created_at = resume_campaign._instant(observed_collection["observations"]["job_created_at"])
        attempt_started_at = resume_campaign._instant(observed_collection["observations"]["attempt_started_at"])
        completed_at = resume_campaign._instant(observed_collection["observations"]["job_completed_at"])
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("independent Product job creation or completion time or attempt start is missing") from error
    if not created_at <= attempt_started_at <= completed_at:
        raise ValueError("independent Product attempt timing differs")
    if (observed_storage is not None and
            (resume_campaign._instant(observed_storage["observed_at"]) < completed_at or
             resume_campaign._instant(observed_storage["observed_at"]) > clock() or
             resume_campaign._instant(baseline["observed_at"]) > created_at)):
        raise ValueError("physical storage observation is stale or outside its selected window")
    if (completed_at < start + timedelta(hours=window * resume_campaign.WINDOW_HOURS) or
            completed_at > clock() or completed_at >= deadline):
        raise ValueError("Product job completed outside its selected window")
    observed_workload = None
    if selected_workload is not None:
        assignment = workload_admit(selected_workload, store, campaign_id, window, parent, allow_create=False)
        samples = [workload_sample(selected_workload, assignment, store, campaign_id, window, index,
                                   parent, read_only=True) for index in range(selected_workload["sample_count"])]
        if any(not isinstance(item, dict) for item in samples):
            raise ValueError("selected worker resource sample is invalid")
        limits = samples[0].get("resource_limits")
        if (not isinstance(limits, dict) or set(limits) != {"vcpu", "memory_mib"} or
                any(type(value) not in (int, float) or not math.isfinite(value) or value <= 0
                    for value in limits.values())):
            raise ValueError("selected worker resource limits are invalid")
        times = [resume_campaign._instant(item.get("sampled_at")) for item in samples]
        if (any(not isinstance(item, dict) or item.get("scope") != "independent-kubernetes-pod-metrics-sample" or
                item.get("source_revision") != revision or item.get("job_uid") != assignment.get("job_uid") or
                item.get("image") != assignment.get("image") or
                item.get("attempt_id_sha256") != samples[0].get("attempt_id_sha256") or
                item.get("pod_uid") != samples[0].get("pod_uid") or
                item.get("container_id_sha256") != samples[0].get("container_id_sha256") or
                item.get("resource_limits") != limits for item in samples) or
                times != sorted(set(times)) or times[0] < lower or times[-1] > completed_at or
                times[-1] >= end):
            raise ValueError("worker resource samples differ from selected Product attempt or window")
        termination = workload_termination(selected_workload, assignment)
        finished, finished_upper = workload_source.termination_finish_interval(
            termination.get("terminated_at") if isinstance(termination, dict) else None)
        if (not isinstance(termination, dict) or
                termination.get("scope") != "independent-worker-pod-termination" or
                termination.get("source_revision") != revision or
                termination.get("job_uid") != assignment.get("job_uid") or
                termination.get("image") != assignment.get("image") or
                termination.get("attempt_id_sha256") != samples[0].get("attempt_id_sha256") or
                termination.get("pod_uid") != samples[0].get("pod_uid") or
                termination.get("container_id_sha256") != samples[0].get("container_id_sha256") or
                termination.get("resource_limits") != limits or
                resume_campaign._instant(termination.get("attempt_started_at")) != attempt_started_at or
                resume_campaign._instant(termination.get("attempt_completed_at")) != completed_at or
                workload_source.termination_precedes_completion(finished, finished_upper, completed_at) or
                not finished <= clock() < deadline or finished >= deadline):
            raise ValueError("selected worker Pod termination differs from Product attempt or samples")
        observed_workload = {"scope": "durable-independent-worker-samples", "source_revision": revision,
                             "samples": samples, "sample_count": len(samples), "resource_limits": limits,
                             "termination": termination}
    if (clock() >= deadline or
            not isinstance(observed_collection, dict) or
            observed_collection.get("scope") != "independent-collection-measurement" or
            observed_collection.get("source_revision") != revision or
            not isinstance(observed_collection.get("observations"), dict) or
            not observed_collection["observations"] or
            not isinstance(observed_profile, dict) or
            observed_profile.get("scope") != "live-source-measurement" or
            observed_profile.get("source_revision") != revision or
            not isinstance(observed_profile.get("observations"), dict) or
            set(observed_profile["observations"]) != {"github", "jira", "profile"} or
            (observed_served is not None and
             (not isinstance(observed_served, dict) or
              observed_served.get("scope") != "independent-served-result-measurement" or
              observed_served.get("source_revision") != revision or
              not isinstance(observed_served.get("reads"), list) or
              not isinstance(observed_served.get("query_seconds"), list)))):
        raise ValueError("independent sources or observation window are incomplete")
    batch = {"batch_id": name, "campaign_id": campaign_id, "source_revision": revision,
             "selection_sha256": selection_digest,
             "producer": "independent-collection-and-profile",
             "reads": observed_served["reads"] if observed_served is not None else [],
             "missing": ["query-and-resource-measurements", "billed-cost"],
             "source_observations": {"collection": observed_collection,
                                     "profile": observed_profile}}
    if observed_storage is not None:
        batch["source_observations"]["storage"] = observed_storage
        batch.setdefault("measurements", {})["storage_gib_per_cell"] = [
            (observed_storage["physical_bytes"] - baseline["physical_bytes"]) / 1073741824]
    if observed_workload is not None:
        batch["source_observations"]["workload"] = observed_workload
        if worker_resource_source.KEY in selected_workload:
            resources = worker_resource_source.persist(
                config, selected_workload, store, campaign_id, revision, window, parent,
                observed_workload["termination"], clock=clock)
            batch["source_observations"][worker_resource_source.KEY] = resources
            batch.setdefault("measurements", {})["jobs"] = worker_resource_source.job_measurements(resources)
    if config.get("billing") is not None:
        batch["source_observations"]["billing"] = billing_source.pending(
            config["billing"], campaign_id, revision, lower, end)
        batch.setdefault("measurements", {})["cost_usd"] = {
            "estimate": None, "billed": None,
            "basis": "pending daily billing; no attributable estimate or bill"}
    if cost_estimate_source.KEY in config:
        batch["source_observations"][cost_estimate_source.KEY] = accepted_estimate
        batch.setdefault("measurements", {})["cost_usd"] = {
            "estimate": accepted_estimate["estimate_usd"], "billed": None,
            "basis": "native accepted forecast; attributable actual bill remains unavailable"}
    if observed_served is not None:
        batch["source_observations"]["served"] = observed_served
        batch.setdefault("measurements", {})["query_seconds"] = observed_served["query_seconds"]
        batch["missing"][0] = "job-measurements" if observed_storage is not None else "job-and-storage-measurements"
    if len(batch["reads"]) != len(frozen["updates"]):
        batch["missing"].insert(0, "first-authorized-served-read")
    if _selection_digest(sources) != selection_digest:
        raise ValueError("selected operating sources changed before publication")
    cost_estimate_source.validate_batch(batch, accepted_estimate)
    worker_resource_source.validate_batch(config, selected_workload, batch, store, campaign_id, revision,
                                          window, parent, clock)
    resume_campaign.campaign.campaign_schema.validate(batch, "batch")
    with (directory / (name + ".json")).open("x") as output:
        os.fchmod(output.fileno(), 0o600)
        json.dump(batch, output, sort_keys=True)
        output.flush()
        os.fsync(output.fileno())
    store.publish(root, campaign_id, revision, "batch", window, parent_digest=parent)
    return {"scope": "independent-operating-batch", "status": "incomplete", "replayed": False}


def reconcile_billing(config, store, root, campaign_id, revision,
                      clock=resume_campaign._clock, billing=billing_source.observe,
                      attribution=attributed_billing_source.observe):
    if not isinstance(config, dict) or config.get("billing") is None:
        raise ValueError("selected cumulative billing source is required")
    verify_inventory(config, store, campaign_id, revision)
    parent = store.verify_final_chain(campaign_id, revision)
    stage = "billing-reconciliation"
    try:
        raw = store._read(campaign_id, revision, stage)
    except checkpoint_store.MissingSnapshot:
        raw = None
    previous = hashlib.sha256(store._read(campaign_id, revision, "window-10")).hexdigest()
    if store.restore(root, campaign_id, revision, "window", resume_campaign.WINDOWS - 1,
                     previous, allow_expired=True, clock=clock) != parent:
        raise ValueError("final window changed during billing restore")
    directory, _, limits, start = resume_campaign.admitted(
        root, campaign_id, revision, clock(), allow_expired=True)
    end = start + timedelta(hours=resume_campaign.WINDOWS * resume_campaign.WINDOW_HOURS)
    selected = config["billing"]
    inventory = json.loads(store._read(campaign_id, revision, "source-inventory"))
    estimate = cost_estimate_source.from_inventory(config, inventory, store, campaign_id, revision)
    estimated_usd = estimate["estimate_usd"] if estimate is not None else None
    accepted = inventory.get(cost_estimate_source.KEY)
    attributable = attributed_billing_source.selected(accepted)
    manifest = cost_estimate_source.context(store, campaign_id, revision)[1] if attributable else None
    billing_start, billing_end = (attributed_billing_source.observation_period(
        config, accepted, store, campaign_id, revision) if attributable else (start, end))
    for window in range(resume_campaign.WINDOWS):
        batch = resume_campaign._read_private(directory / f"window-{window:02}.json", "batch")
        cost = batch.get("measurements", {}).get("cost_usd")
        lower = start + timedelta(hours=window * resume_campaign.WINDOW_HOURS)
        upper = lower + timedelta(hours=resume_campaign.WINDOW_HOURS)
        if (batch.get("batch_id") != f"window-{window:02}" or
                batch.get("source_revision") != revision or
                batch.get("source_observations", {}).get("billing") !=
                billing_source.pending(selected, campaign_id, revision, lower, upper) or
                batch.get("source_observations", {}).get(cost_estimate_source.KEY) != estimate or
                not isinstance(cost, dict) or cost.get("estimate") != estimated_usd or
                cost.get("billed") is not None or
                "billed-cost" not in batch.get("missing", [])):
            raise ValueError("sealed billing window differs from pending selection")
    if raw is None:
        try:
            observation = billing(selected, campaign_id, revision, billing_start, billing_end, clock)
            billing_source.validate_observation(selected, campaign_id, revision, billing_start, billing_end, observation, clock())
            attributed = attribution(selected, accepted, observation, manifest, limits, clock=clock) if attributable else None
        except billing_source.BillingPending:
            verify_inventory(config, store, campaign_id, revision)
            if store.verify_final_chain(campaign_id, revision) != parent:
                raise ValueError("billing final predecessor changed while pending")
            resume_campaign.admitted(root, campaign_id, revision, clock(), allow_expired=True)
            return {"scope": "independent-cumulative-billing", "status": "pending", "replayed": False}
        billing_source.validate_observation(selected, campaign_id, revision, billing_start, billing_end, observation, clock())
        verify_inventory(config, store, campaign_id, revision)
        resume_campaign.admitted(root, campaign_id, revision, clock(), allow_expired=True)
        receipt = {"campaign_id": campaign_id, "source_revision": revision,
                   "parent_sha256": parent, "observation": observation}
        if attributable:
            attributed_billing_source.inventory_cost(observation, attributed, accepted, manifest, limits)
            receipt["attribution"] = attributed
        raw = json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()
        if len(raw) > checkpoint_store.MAX_SNAPSHOT:
            raise ValueError("cumulative billing receipt exceeds private bound")
        if store.verify_final_chain(campaign_id, revision) != parent:
            raise ValueError("billing final predecessor changed")
        try:
            store.client.put_object(
                Bucket=store.config["bucket"], Key=store._key(campaign_id, revision, stage),
                ExpectedBucketOwner=store.config["bucket_owner"], Body=raw, IfNoneMatch="*",
                ServerSideEncryption="aws:kms", SSEKMSKeyId=store.config["kms_key_id"])
        except Exception:
            if store._read(campaign_id, revision, stage) != raw:
                raise ValueError("conflicting or unavailable billing receipt") from None
        replayed = False
    else:
        replayed = True
    if store._read(campaign_id, revision, stage) != raw:
        raise ValueError("cumulative billing receipt changed during readback")
    resume_campaign.admitted(root, campaign_id, revision, clock(), allow_expired=True)
    receipt = json.loads(raw)
    if (set(receipt) != {"campaign_id", "source_revision", "parent_sha256", "observation"} | ({"attribution"} if attributable else set()) or
            receipt["campaign_id"] != campaign_id or receipt["source_revision"] != revision or
            receipt["parent_sha256"] != parent or
            json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode() != raw):
        raise ValueError("cumulative billing receipt differs from final campaign")
    observed = billing_source.validate_observation(
        selected, campaign_id, revision, billing_start, billing_end, receipt["observation"], clock())
    verify_inventory(config, store, campaign_id, revision)
    if store.verify_final_chain(campaign_id, revision) != parent:
        raise ValueError("cumulative billing predecessor changed during readback")
    state = resume_campaign._read_private(directory / "checkpoint.json", "checkpoint")
    cost = (attributed_billing_source.inventory_cost(observed, receipt["attribution"], accepted, manifest, limits) if attributable else
            billing_source.cost_measurement(observed, estimated_usd))
    bounds = resume_campaign.campaign.verify_campaign.operating_bounds(
        {**state, "cost_usd": cost}, limits)
    if bounds["status"] not in ("unavailable", "fail") or bounds["cost_usd"] != cost:
        raise ValueError("tagged daily billing cannot qualify cumulative cost")
    return {"scope": "independent-cumulative-billing", "status": bounds["status"],
            "receipt_sha256": hashlib.sha256(raw).hexdigest(), "replayed": replayed}


def read_billing(config, store, campaign_id, revision, parent, start, end, clock):
    verify_inventory(config, store, campaign_id, revision)
    if store.verify_final_chain(campaign_id, revision) != parent:
        raise ValueError("cumulative billing predecessor differs from operating criterion")
    try:
        raw = store._read(campaign_id, revision, "billing-reconciliation")
    except checkpoint_store.MissingSnapshot:
        return None
    receipt = json.loads(raw)
    if (not isinstance(receipt, dict) or
            set(receipt) - {"attribution"} != {"campaign_id", "source_revision", "parent_sha256", "observation"} or
            receipt["campaign_id"] != campaign_id or receipt["source_revision"] != revision or
            receipt["parent_sha256"] != parent or "billing" not in config or
            json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode() != raw):
        raise ValueError("cumulative billing receipt differs from operating criterion")
    accepted = json.loads(store._read(campaign_id, revision, "source-inventory")).get(cost_estimate_source.KEY)
    if attributed_billing_source.selected(accepted) != ("attribution" in receipt):
        raise ValueError("cumulative billing attribution differs from accepted inventory")
    if "attribution" in receipt:
        start, end = attributed_billing_source.observation_period(config, accepted, store, campaign_id, revision)
        _, manifest, _, limits, _ = cost_estimate_source.context(store, campaign_id, revision)
        attributed_billing_source.inventory_cost(receipt["observation"], receipt["attribution"], accepted, manifest, limits)
    billing_source.validate_observation(config["billing"], campaign_id, revision, start, end,
                                         receipt["observation"], clock())
    verify_inventory(config, store, campaign_id, revision)
    if (store._read(campaign_id, revision, "billing-reconciliation") != raw or
            store.verify_final_chain(campaign_id, revision) != parent):
        raise ValueError("cumulative billing changed during criterion readback")
    return {"receipt_sha256": hashlib.sha256(raw).hexdigest(), "receipt": receipt}


def reconcile_billing_due(config, store, root, campaign_id, revision,
                          clock=resume_campaign._clock, billing=billing_source.observe):
    if not isinstance(config, dict) or config.get("billing") is None:
        raise ValueError("selected cumulative billing source is required")
    verify_inventory(config, store, campaign_id, revision)
    latest = -1
    missing = False
    for window in range(resume_campaign.WINDOWS):
        try:
            store._read(campaign_id, revision, f"window-{window:02}")
        except checkpoint_store.MissingSnapshot:
            missing = True
        else:
            if missing:
                raise ValueError("checkpoint chain has a gap")
            latest = window
    if latest == resume_campaign.WINDOWS - 1:
        return reconcile_billing(config, store, root, campaign_id, revision, clock=clock, billing=billing)
    try:
        store._read(campaign_id, revision, "billing-reconciliation")
    except checkpoint_store.MissingSnapshot:
        pass
    else:
        raise ValueError("billing receipt requires final checkpoint")
    digest = store.verify_chain(campaign_id, revision, latest)
    predecessor = None if latest == -1 else store.verify_chain(campaign_id, revision, latest - 1)
    stage = "initial" if latest == -1 else "window"
    if store.restore(root, campaign_id, revision, stage, window=None if latest == -1 else latest,
                     parent_digest=predecessor, clock=clock) != digest:
        raise ValueError("billing campaign changed during restore")
    verify_inventory(config, store, campaign_id, revision)
    if store.verify_chain(campaign_id, revision, latest) != digest:
        raise ValueError("billing checkpoint changed during readback")
    resume_campaign.admitted(root, campaign_id, revision, clock())
    return {"scope": "independent-cumulative-billing", "status": "not-ready", "replayed": False}


def main(argv=None, *, clock=resume_campaign._clock):
    parser = argparse.ArgumentParser(description="Read independent Product and provider sources for a sealed window")
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--store-config", type=Path)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--campaign-id", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--window", type=int)
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--reconcile-billing", action="store_true")
    parser.add_argument("--reconcile-billing-due", action="store_true")
    parser.add_argument("--pin-inventory", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = provider_profile_source.private_json(args.config)
        if args.preflight:
            if (args.pin_inventory or args.reconcile_billing or args.reconcile_billing_due or
                    args.window is not None or args.store_config is not None or args.root is not None):
                raise ValueError("preflight must run without a campaign effect action")
            result = preflight(config, args.campaign_id, args.revision)
            print(json.dumps(result, sort_keys=True))
            return 0
        if args.pin_inventory:
            _inventory_bytes(config, args.campaign_id, args.revision)
            if args.store_config is None:
                raise ValueError("private source inventory store required")
            result = {"scope": "independent-source-inventory", "sha256": publish_inventory(
                config, checkpoint_store.Store(args.store_config), args.campaign_id, args.revision, clock=clock)}
            print(json.dumps(result, sort_keys=True))
            return 0
        if (args.store_config is None or args.root is None or
                (not (args.reconcile_billing or args.reconcile_billing_due) and args.window is None) or
                ((args.reconcile_billing or args.reconcile_billing_due) and
                 (args.window is not None or args.preflight or args.pin_inventory)) or
                (args.reconcile_billing and args.reconcile_billing_due)):
            raise ValueError("selected store, root and bounded action are required")
        store = checkpoint_store.Store(args.store_config)
        if args.reconcile_billing:
            result = reconcile_billing(config, store, args.root, args.campaign_id, args.revision)
        elif args.reconcile_billing_due:
            result = reconcile_billing_due(config, store, args.root, args.campaign_id, args.revision)
        else:
            result = publish(config, store, args.root, args.campaign_id, args.revision, args.window)
    except PreflightIncomplete as error:
        print(json.dumps(error.report, sort_keys=True))
        print("FAIL independent operating source: source or sealed checkpoint unavailable", file=sys.stderr)
        return 1
    except (ValueError, OSError, KeyError, TypeError):
        print("FAIL independent operating source: source or sealed checkpoint unavailable", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
