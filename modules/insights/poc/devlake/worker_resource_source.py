"""Read pinned cAdvisor histories without treating sampled CPU as a job peak."""

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from urllib.parse import urlencode, urlsplit

import checkpoint_store
import cost_estimate_source
import measurement_plan
import native_source
import workload_cleanup
import workload_source
import worker_cpu_source


KEY = "resource_history"
POLICY = "worker_resource_policy"
METRICS = ("container_cpu_usage_seconds_total", "container_memory_max_usage_bytes",
           "container_start_time_seconds", "container_last_seen")
MAX_POINTS = 20000
HISTORY_VERSION = "worker-resource-history/2"


def selection(selected):
    if (not isinstance(selected, dict) or set(selected) != {"url", "allowed_hosts", "authorization", "cluster"} or
            not isinstance(selected["allowed_hosts"], list) or not selected["allowed_hosts"] or
            any(not isinstance(host, str) or not host for host in selected["allowed_hosts"]) or
            not isinstance(selected["authorization"], str) or not selected["authorization"].startswith("Bearer ") or
            not selected["authorization"][7:] or not isinstance(selected["cluster"], str) or
            not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", selected["cluster"]) or not isinstance(selected["url"], str)):
        raise ValueError("worker history requires an explicit authenticated metrics source")
    endpoint = urlsplit(selected["url"])
    if (endpoint.scheme != "https" or endpoint.hostname not in selected["allowed_hosts"] or
            endpoint.port not in (None, 443) or endpoint.username or endpoint.password or endpoint.query or
            endpoint.fragment or endpoint.path != "/api/v1/query"):
        raise ValueError("worker history requires the selected HTTPS Prometheus query endpoint")
    return measurement_plan.digest({key: value for key, value in selected.items() if key != "authorization"})


def policy(config, inventory, store, campaign_id, revision, history):
    proof = inventory.get(cost_estimate_source.KEY)
    cost_estimate_source.validate(proof, store, campaign_id, revision)
    selected = proof["record"]["details"].get(POLICY)
    if (cost_estimate_source.KEY not in config or not isinstance(selected, dict) or set(selected) != {
            "schema_version", "source_sha256", "cpu_statistic", "memory_statistic", "maximum_sample_gap_seconds"} or
            selected["schema_version"] != "worker-resource-policy/1" or
            selected["source_sha256"] != selection(history) or
            selected["cpu_statistic"] != "maximum-adjacent-sample-rate" or
            selected["memory_statistic"] != "lifetime-high-water-bytes" or
            type(selected["maximum_sample_gap_seconds"]) not in (int, float) or
            not math.isfinite(selected["maximum_sample_gap_seconds"]) or
            not 0 < selected["maximum_sample_gap_seconds"] <= 1):
        raise ValueError("worker resource statistics and coverage lack exact native acceptance")
    return selected


def number(value):
    if type(value) not in (int, float, str):
        raise ValueError("worker history contains an invalid numeric sample")
    try:
        result = float(value)
    except (ValueError, OverflowError) as error:
        raise ValueError("worker history contains an invalid numeric sample") from error
    if not math.isfinite(result) or result < 0:
        raise ValueError("worker history contains a negative or nonfinite sample")
    return result


def boundaries(termination, clock):
    try:
        start = workload_source._instant(termination["container_started_at"]).timestamp()
        end = workload_source._instant(termination["terminated_before"]).timestamp()
        moment = clock()
        observed = moment.timestamp()
        finished, upper = workload_source.termination_finish_interval(termination["terminated_at"])
        completed = workload_source._instant(termination["attempt_completed_at"])
        if (termination["scope"] != "independent-worker-pod-termination" or not start < end <= observed or
                end != upper.timestamp() or
                moment.utcoffset() is None or
                observed - start > 5 * 3600 or
                not start <= workload_source._instant(termination["attempt_started_at"]).timestamp() <=
                completed.timestamp() or workload_source.termination_precedes_completion(finished, upper, completed)):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise ValueError("worker history requires bounded independent container lifetime and attempt readback") from error
    return start, end, observed


def series(document, metric, workload, termination, observed):
    try:
        entries = document["data"]["result"]
        if (document["status"] != "success" or document.get("warnings") or document.get("infos") or
                document["data"]["resultType"] != "matrix" or not isinstance(entries, list) or len(entries) != 1):
            raise ValueError("worker history is missing, ambiguous or partial")
        labels, values = entries[0]["metric"], entries[0]["values"]
        if (not isinstance(labels, dict) or any(labels.get(key) != value for key, value in {
                "__name__": metric, "namespace": workload["namespace"], "pod": termination["pod_name"],
                "container": "worker", "cluster": workload[KEY]["cluster"]}.items()) or
                metric == METRICS[0] and labels.get("cpu") != "total"):
            raise ValueError("worker history differs from the selected container or cluster")
        cgroup = labels["id"]
        container = re.search(r"(?:/|cri-containerd-|crio-|docker-)([0-9a-f]{64})(?:\.scope)?$", cgroup)
        pod_uid = termination["pod_uid"]
        if (container is None or not any(re.search(r"(?:/|-)pod" + re.escape(identifier) + r"(?:/|\.slice/)", cgroup)
                                        for identifier in (pod_uid, pod_uid.replace("-", "_"))) or
                not any(hashlib.sha256((runtime + "://" + container[1]).encode()).hexdigest() ==
                        termination["container_id_sha256"] for runtime in ("containerd", "cri-o", "docker"))):
            raise ValueError("worker history cgroup differs from the independently read Pod and container")
        if not isinstance(values, list) or not 2 <= len(values) <= MAX_POINTS:
            raise ValueError("worker history lacks a bounded full-attempt sample population")
        result = []
        for point in values:
            if not isinstance(point, list) or len(point) != 2 or not isinstance(point[1], str):
                raise ValueError("worker history sample is malformed")
            timestamp, value = number(point[0]), number(point[1])
            if timestamp > observed or result and timestamp <= result[-1][0]:
                raise ValueError("worker history timestamps are repeated, unordered or future")
            result.append((timestamp, value))
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("worker history response is invalid") from error
    return cgroup, result


def exact_sample(value):
    if not isinstance(value, str) or len(value) > 128:
        raise ValueError("worker history exact sample is invalid or unbounded")
    try:
        decimal = Decimal(value)
        if (not decimal.is_finite() or decimal < 0 or
                decimal and not -400 <= decimal.adjusted() <= 400):
            raise ValueError("worker history exact sample is invalid or unbounded")
        return Fraction(decimal) if decimal else Fraction(0)
    except InvalidOperation as error:
        raise ValueError("worker history exact sample is invalid") from error


def cpu_peak_lower_bound(documents, count):
    """An interval average bounds the peak from below, never from above."""
    previous_time = exact_sample(documents[METRICS[2]]["data"]["result"][0]["values"][0][1])
    previous_cpu = Fraction(0)
    maximum = Fraction(0)
    cpu = documents[METRICS[0]]["data"]["result"][0]["values"][:count]
    seen = documents[METRICS[3]]["data"]["result"][0]["values"][:count]
    for index, (cpu_point, seen_point) in enumerate(zip(cpu, seen)):
        consumed, last_seen = exact_sample(cpu_point[1]), exact_sample(seen_point[1])
        if index == 0 and last_seen == previous_time and consumed == 0:
            continue
        if last_seen <= previous_time or consumed < previous_cpu:
            raise ValueError("worker history exact counters reset or timestamps do not advance")
        maximum = max(maximum, (consumed - previous_cpu) / (last_seen - previous_time))
        previous_time, previous_cpu = last_seen, consumed
    try:
        result = float(maximum)
    except OverflowError as error:
        raise ValueError("worker history contains an unrepresentable CPU lower bound") from error
    if Fraction.from_float(result) > maximum:
        result = math.nextafter(result, 0)
    return result


def evaluate(documents, workload, termination, accepted, clock, *, include_cpu_lower_bound=True):
    start, end, observed = boundaries(termination, clock)
    if not isinstance(documents, dict) or set(documents) != set(METRICS):
        raise ValueError("worker history requires all CPU, high-water memory, start and last-seen series")
    parsed = {metric: series(documents[metric], metric, workload, termination, observed) for metric in METRICS}
    cgroup, cpu = parsed[METRICS[0]]
    timestamps = [point[0] for point in cpu]
    if any(identity != cgroup or [point[0] for point in points] != timestamps for identity, points in parsed.values()):
        raise ValueError("worker resource series do not describe the same native sample population")
    memory, starts, seen = (parsed[metric][1] for metric in METRICS[1:])
    native_start = starts[0][1]
    if (not start <= native_start < start + 1 or any(point[1] != native_start for point in starts) or
            not any(point[1] >= end for point in seen)):
        raise ValueError("worker history does not cover this container through independent termination")
    count = next(index + 1 for index, point in enumerate(seen) if point[1] >= end)
    cpu, memory, seen = cpu[:count], memory[:count], seen[:count]
    previous_time, previous_cpu, previous_memory = native_start, 0, 0
    rates = []
    for index, (timestamp, consumed) in enumerate(cpu):
        last_seen = seen[index][1]
        if index == 0 and last_seen == native_start and timestamp == native_start and consumed == 0:
            previous_memory = memory[index][1]
            continue
        if (not previous_time < last_seen <= timestamp or timestamp - last_seen > accepted["maximum_sample_gap_seconds"] or
                last_seen - previous_time > accepted["maximum_sample_gap_seconds"] or
                consumed < previous_cpu or memory[index][1] < previous_memory):
            raise ValueError("worker history has a scrape gap, stale value, reset or decreasing high-water mark")
        rate = (consumed - previous_cpu) / (last_seen - previous_time)
        if not math.isfinite(rate):
            raise ValueError("worker history contains an unrepresentable CPU rate")
        rates.append(rate)
        previous_time, previous_cpu, previous_memory = last_seen, consumed, memory[index][1]
    result = {"scope": "accepted-container-resource-history", "status": "partial",
            "source_revision": workload["source_revision"],
            "policy_sha256": measurement_plan.digest(accepted), "termination_sha256": measurement_plan.digest(termination),
            "history_sha256": measurement_plan.digest(documents), "maximum_sampled_vcpu": max(rates),
            "cpu_statistic": accepted["cpu_statistic"], "observed_memory_high_water_mib": memory[-1][1] / 1048576,
            "cpu_seconds": cpu[-1][1], "sample_count": len(cpu)}
    if include_cpu_lower_bound:
        result["vcpu_peak_lower_bound"] = cpu_peak_lower_bound(documents, count)
    return result


def persist(config, workload, store, campaign_id, revision, window, parent, termination, *, clock,
            read=native_source.gateway_read, read_only=False):
    if (type(window) is not int or window not in range(12) or
            not isinstance(parent, str) or not re.fullmatch(r"[0-9a-f]{64}", parent) or
            workload.get("source_revision") != revision or termination.get("source_revision") != revision or
            termination.get("image") != workload.get("image")):
        raise ValueError("worker resource history differs from the pinned workload or window")
    history = workload[KEY]
    accepted = policy(config, json.loads(store._read(campaign_id, revision, "source-inventory")),
                      store, campaign_id, revision, history)
    identity = {"campaign_id": campaign_id, "source_revision": revision, "window": window,
                "parent_sha256": parent, "selection_sha256": selection(history),
                "termination_sha256": measurement_plan.digest(termination), "policy_sha256": measurement_plan.digest(accepted)}
    if worker_cpu_source.KEY in workload:
        identity["cpu_capacity_selection_sha256"] = worker_cpu_source.digest(worker_cpu_source.selection(workload))
    stage = f"worker-history-{window:02}"
    receipt = workload_cleanup._read(store, campaign_id, revision, stage)
    if receipt is None:
        if read_only:
            raise ValueError("sealed worker resource history is missing")
        start, _, now = boundaries(termination, clock)
        labels = {"namespace": workload["namespace"], "pod": termination["pod_name"],
                  "container": "worker", "cluster": history["cluster"]}
        selector = ",".join(key + "=" + json.dumps(value) for key, value in labels.items())
        documents = {}
        for metric in METRICS:
            query = metric + "{" + selector + "}[" + str(math.ceil(now - start) + 1) + "s]"
            url = history["url"] + "?" + urlencode({"query": query, "time": str(now), "timeout": "20s"})
            documents[metric], _ = read(url, history["authorization"], history["allowed_hosts"])
        receipt = {"schema_version": HISTORY_VERSION, "identity": identity, "observed_at": now, "documents": documents}
        if worker_cpu_source.KEY in workload:
            receipt[worker_cpu_source.KEY] = worker_cpu_source.collect(workload, termination, clock=clock)
        evaluate_receipt(receipt, workload, termination, accepted, clock)
        if len(workload_cleanup._bytes(receipt)) > checkpoint_store.MAX_SNAPSHOT:
            raise ValueError("worker resource history exceeds the private snapshot bound")
        if store.verify_chain(campaign_id, revision, window - 1) != parent:
            raise ValueError("worker resource history predecessor changed")
        workload_cleanup._save(store, campaign_id, revision, stage, receipt)
    fields = {"identity", "observed_at", "documents"}
    if "schema_version" in receipt:
        fields.add("schema_version")
    if worker_cpu_source.KEY in workload:
        fields.add(worker_cpu_source.KEY)
    if (set(receipt) != fields or receipt.get("schema_version", HISTORY_VERSION) != HISTORY_VERSION or
            receipt["identity"] != identity or
            number(receipt["observed_at"]) > clock().timestamp() or
            store.verify_chain(campaign_id, revision, window - 1) != parent):
        raise ValueError("sealed worker resource history differs from campaign, predecessor or policy")
    return evaluate_receipt(receipt, workload, termination, accepted, clock)


def evaluate_receipt(receipt, workload, termination, accepted, clock):
    result = evaluate(receipt["documents"], workload, termination, accepted,
                      lambda: datetime.fromtimestamp(number(receipt["observed_at"]), timezone.utc),
                      include_cpu_lower_bound="schema_version" in receipt)
    if worker_cpu_source.KEY in workload:
        capacity = receipt[worker_cpu_source.KEY]
        if (not isinstance(capacity, dict) or set(capacity) != {"documents", "observed_at"} or
                workload_source._instant(capacity["observed_at"]) > clock()):
            raise ValueError("sealed CPU capacity observation is invalid")
        result[worker_cpu_source.KEY] = worker_cpu_source.evaluate(
            capacity["documents"], workload, termination, capacity["observed_at"])
        if result.get("vcpu_peak_lower_bound", 0) > result[worker_cpu_source.KEY]["maximum_vcpu"]:
            raise ValueError("CPU usage exceeds the independently verified hardware capacity")
    return result


def job_measurements(observation):
    job = {"vcpu": None, "memory_mib": observation["observed_memory_high_water_mib"]}
    if "vcpu_peak_lower_bound" in observation:
        job["vcpu_lower_bound"] = observation["vcpu_peak_lower_bound"]
    if worker_cpu_source.KEY in observation:
        worker_cpu_source.validate_measurement(observation[worker_cpu_source.KEY])
        job[worker_cpu_source.KEY] = observation[worker_cpu_source.KEY]
    return [job]


def validate_batch(config, workload, batch, store, campaign_id, revision, window, parent, clock):
    measured = batch.get("source_observations", {}).get(KEY)
    if workload is None or KEY not in workload:
        if measured is not None:
            raise ValueError("unselected worker resource history")
        return
    termination = batch.get("source_observations", {}).get("workload", {}).get("termination")
    if not isinstance(termination, dict):
        raise ValueError("worker history lacks its independent termination readback")
    expected = persist(config, workload, store, campaign_id, revision, window, parent, termination,
                       clock=clock, read_only=True)
    measurements = batch.get("measurements", {})
    if measured != expected or ("vcpu_peak_lower_bound" in expected or "jobs" in measurements) and (
            measurements.get("jobs") != job_measurements(expected)):
        raise ValueError("batch resource history differs or sampled statistics were promoted to job peaks")
