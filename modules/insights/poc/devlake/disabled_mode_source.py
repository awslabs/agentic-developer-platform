"""Observe explicit off-state flags on pinned Deployments and every owned replica."""

import hashlib
import re

import mode
import optional_workload_cleanup
import workload_cleanup
import workload_source


KEY = "disabled_mode"
FIELD = "disabled_mode_baseline_sha256"
STAGE = "disabled-mode-before-cleanup"
SCOPE = "selected-deployment-disabled-flags"
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def digest(value):
    return hashlib.sha256(workload_cleanup._bytes(value)).hexdigest()


def selection(config):
    if (not isinstance(config, dict) or set(config) != {"kubeconfig", "namespace", "deployments"} or
            not isinstance(config["kubeconfig"], str) or not config["kubeconfig"].startswith("/") or
            not isinstance(config["namespace"], str) or not NAME.fullmatch(config["namespace"]) or
            not isinstance(config["deployments"], list) or not 1 <= len(config["deployments"]) <= 10):
        raise ValueError("disabled-mode observation requires pinned deployments and private cluster selection")
    names, identities = set(), set()
    for deployment in config["deployments"]:
        if (not isinstance(deployment, dict) or set(deployment) != {"name", "uid", "container", "image"} or
                any(not isinstance(deployment[key], str) or not NAME.fullmatch(deployment[key])
                    for key in ("name", "container")) or
                not isinstance(deployment["uid"], str) or not workload_source.UID.fullmatch(deployment["uid"]) or
                not isinstance(deployment["image"], str) or
                not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", deployment["image"]) or
                deployment["name"] in names or deployment["uid"] in identities):
            raise ValueError("disabled-mode deployment identity or immutable image differs")
        names.add(deployment["name"])
        identities.add(deployment["uid"])
    return digest(config)


def flags(spec, selected):
    containers = spec.get("containers") if isinstance(spec, dict) else None
    if (not isinstance(containers, list) or
            any(not isinstance(container, dict) for container in containers)):
        raise ValueError("disabled-mode container inventory is unavailable")
    matching = [container for container in containers if container.get("name") == selected["container"]]
    if len(matching) != 1 or matching[0].get("image") != selected["image"]:
        raise ValueError("disabled-mode container differs from the pinned image")
    environment = matching[0].get("env", [])
    if not isinstance(environment, list) or any(not isinstance(item, dict) for item in environment):
        raise ValueError("disabled-mode flags are unavailable")
    states = []
    for name in (mode.MASTER, mode.COLLECTION):
        values = [item for item in environment if item.get("name") == name]
        if len(values) != 1 or set(values[0]) != {"name", "value"} or not isinstance(values[0]["value"], str):
            states.append("unavailable")
        elif values[0]["value"].casefold() == "true":
            states.append("enabled")
        elif values[0]["value"].casefold() == "false":
            states.append("disabled")
        else:
            states.append("unavailable")
    return combine(states)


def combine(states):
    return "enabled" if "enabled" in states else (
        "disabled" if states and all(state == "disabled" for state in states) else "unavailable")


def controlled_by(item, kind, uid):
    owners = item["metadata"].get("ownerReferences", [])
    return any(owner.get("kind") == kind and owner.get("uid") == uid and owner.get("controller") is True
               for owner in owners)


def deployment_state(config, selected, replicasets, pods, api):
    before = api(config, "get", "deployment", selected["name"])
    states, observed = [], []
    try:
        metadata, spec, status = before["metadata"], before["spec"], before["status"]
        labels = spec["selector"]["matchLabels"]
        desired = spec["replicas"]
        if (metadata["uid"] != selected["uid"] or metadata["name"] != selected["name"] or
                metadata["namespace"] != config["namespace"] or metadata.get("deletionTimestamp") or
                type(metadata["generation"]) is not int or metadata["generation"] < 1 or
                not isinstance(metadata["resourceVersion"], str) or not metadata["resourceVersion"] or
                type(desired) is not int or not 1 <= desired <= 200 or
                not isinstance(labels, dict) or not labels or
                any(not isinstance(key, str) or not isinstance(value, str) for key, value in labels.items()) or
                spec["selector"].get("matchExpressions")):
            raise ValueError("disabled-mode deployment selection differs")
        states = [flags(spec["template"]["spec"], selected)]
        owners = {item["metadata"]["uid"] for item in replicasets if controlled_by(item, "Deployment", selected["uid"])}
        for pod in pods:
            pod_metadata = pod["metadata"]
            owned = any(controlled_by(pod, "ReplicaSet", owner) for owner in owners)
            matches = all(pod_metadata.get("labels", {}).get(key) == value for key, value in labels.items())
            if not owned and not matches:
                continue
            if pod.get("status", {}).get("phase") in ("Succeeded", "Failed"):
                continue
            if not owned or not matches:
                states.append("unavailable")
                continue
            states.append(flags(pod["spec"], selected))
            containers = pod["status"].get("containerStatuses", [])
            running = [container for container in containers if container.get("name") == selected["container"]]
            if (pod_metadata.get("deletionTimestamp") or pod["status"].get("phase") != "Running" or
                    len(running) != 1 or running[0].get("ready") is not True or
                    not running[0].get("state", {}).get("running") or
                    not isinstance(running[0].get("containerID"), str) or not running[0]["containerID"] or
                    not isinstance(running[0].get("imageID"), str) or
                    not running[0]["imageID"].endswith("@" + selected["image"].split("@", 1)[1]) or
                    not any(condition.get("type") == "Ready" and condition.get("status") == "True"
                            for condition in pod["status"].get("conditions", []))):
                states.append("unavailable")
            observed.append(pod_metadata["uid"])
        if (len(observed) != desired or len(observed) != len(set(observed)) or
                status.get("observedGeneration") != metadata["generation"] or
                any(status.get(field) != desired for field in ("replicas", "readyReplicas", "updatedReplicas", "availableReplicas")) or
                status.get("unavailableReplicas", 0) != 0):
            states.append("unavailable")
        after = api(config, "get", "deployment", selected["name"])
        if after != before:
            states.append("unavailable")
    except (KeyError, TypeError, AttributeError, ValueError, OSError) as error:
        if "enabled" not in states:
            raise ValueError("disabled-mode deployment or replica readback is incomplete") from error
    return {"deployment_sha256": digest(before), "replicas_sha256": digest(sorted(observed)),
            "state": combine(states), "replica_count": len(observed)}


def read_state(config, api=None):
    selection(config)
    api = api or optional_workload_cleanup.kubernetes
    replicasets = optional_workload_cleanup._inventory(config, "replicasets", api)
    pods = optional_workload_cleanup._inventory(config, "pods", api)
    for inventory in (replicasets, pods):
        if len({item["metadata"]["uid"] for item in inventory}) != len(inventory):
            raise ValueError("disabled-mode replica inventory repeats an identity")
    observations = []
    for selected in config["deployments"]:
        try:
            observations.append(deployment_state(config, selected, replicasets, pods, api))
        except (ValueError, OSError):
            observations.append({"state": "unavailable"})
    try:
        if (optional_workload_cleanup._inventory(config, "replicasets", api) != replicasets or
                optional_workload_cleanup._inventory(config, "pods", api) != pods):
            observations.append({"state": "unavailable"})
    except (ValueError, OSError):
        observations.append({"state": "unavailable"})
    return {"status": combine([entry["state"] for entry in observations]), "readback_sha256": digest(observations)}


def context(config, store, record):
    import operating_batch_source

    binding, terminal = record.get("campaign"), record.get("finalization_requested")
    if (not isinstance(binding, dict) or binding.get("campaign_id") != config.get("campaign_id") or
            binding.get("source_revision") != config.get("source_revision") or not isinstance(terminal, dict)):
        raise ValueError("disabled-mode observation requires the sealed terminal campaign")
    operating_batch_source.verify_inventory(config, store, config["campaign_id"], config["source_revision"])
    return {"campaign": binding, "selection_sha256": selection(config[KEY]),
            "initial_sha256": store.verify_chain(config["campaign_id"], config["source_revision"], -1),
            "request_sha256": digest({key: terminal[key] for key in ("at", "reason")})}


def validate_measurement(measured):
    if (not isinstance(measured, dict) or set(measured) != {"status", "readback_sha256"} or
            measured["status"] not in ("disabled", "enabled", "unavailable") or
            not (measured["status"] == "unavailable" and measured["readback_sha256"] is None or
                 isinstance(measured["readback_sha256"], str) and DIGEST.fullmatch(measured["readback_sha256"]))):
        raise ValueError("disabled-mode measurement is invalid")


def validate_baseline(baseline, expected):
    if (not isinstance(baseline, dict) or set(baseline) != {"identity", "measurement"} or baseline["identity"] != expected):
        raise ValueError("disabled-mode baseline differs from sealed cleanup")
    validate_measurement(baseline["measurement"])


def before_cleanup(config, store, record, api=None):
    if KEY not in config:
        return
    expected = context(config, store, record)
    campaign_id, revision = config["campaign_id"], config["source_revision"]
    baseline = workload_cleanup._read(store, campaign_id, revision, STAGE)
    if baseline is not None:
        validate_baseline(baseline, expected)
        return digest(baseline)
    started = workload_cleanup._read(store, campaign_id, revision, STAGE + "-started")
    measured = {"status": "unavailable", "readback_sha256": None}
    if started is None:
        workload_cleanup._save(store, campaign_id, revision, STAGE + "-started", expected)
        if not record.get("finalization_complete") and not record.get("optional_cleanup") and not any(
                artifact.get("cleanup") or artifact.get("receipt") for artifact in record["artifacts"].values()):
            try:
                measured = read_state(config[KEY], api)
            except (ValueError, OSError):
                pass
    elif started != expected:
        raise ValueError("disabled-mode observation started for different cleanup")
    baseline = {"identity": expected, "measurement": measured}
    workload_cleanup._save(store, campaign_id, revision, STAGE, baseline)
    return digest(baseline)


def observe(config, store, record, api=None):
    expected = context(config, store, record)
    if not record.get("finalization_complete"):
        raise ValueError("disabled-mode readback requires completed cleanup")
    baseline = workload_cleanup._read(store, config["campaign_id"], config["source_revision"], STAGE)
    if baseline is None or record.get(FIELD) != digest(baseline):
        raise ValueError("disabled-mode baseline differs from protected ledger")
    validate_baseline(baseline, expected)
    measured = {"status": "unavailable", "readback_sha256": None}
    try:
        measured = read_state(config[KEY], api)
    except (ValueError, OSError):
        pass
    return {"scope": SCOPE, "selection_sha256": expected["selection_sha256"], "baseline_sha256": digest(baseline),
            "before": baseline["measurement"], "after": measured}


def cleanup_outcome(cleanup):
    proof = cleanup.get(KEY)
    if proof is None:
        return "not-run"
    if (not isinstance(proof, dict) or set(proof) != {"scope", "selection_sha256", "baseline_sha256", "before", "after"} or
            proof["scope"] != SCOPE or any(not isinstance(proof[key], str) or not DIGEST.fullmatch(proof[key])
                                         for key in ("selection_sha256", "baseline_sha256"))):
        raise ValueError("disabled-mode cleanup measurement is invalid")
    for phase in ("before", "after"):
        validate_measurement(proof[phase])
    return "fail" if any(proof[phase]["status"] == "enabled" for phase in ("before", "after")) else "not-run"
