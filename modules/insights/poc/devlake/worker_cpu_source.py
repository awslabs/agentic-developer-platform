"""Bound worker CPU by independently verified, uninterrupted EC2 capacity."""

import hashlib
import json
import re

import finalize
import workload_source


KEY = "cpu_capacity"
SCOPE = "independent-ec2-worker-cpu-capacity"
DIGEST = re.compile(r"[a-f0-9]{64}\Z")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def selection(workload):
    selected = workload.get(KEY)
    if (not isinstance(selected, dict) or set(selected) != {"account", "role", "label", "region"} or
            not isinstance(selected["account"], str) or not re.fullmatch(r"[0-9]{12}", selected["account"]) or
            not isinstance(selected["role"], str) or not re.fullmatch(r"[A-Za-z0-9_+=,.@-]{1,64}", selected["role"]) or
            not isinstance(selected["label"], str) or not selected["label"].strip() or
            not isinstance(selected["region"], str) or not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", selected["region"]) or
            selected["region"] != workload.get("aws_region") or
            not str(workload.get("worker_role_arn", "")).startswith(f"arn:aws:iam::{selected['account']}:role/")):
        raise ValueError("worker CPU capacity requires its selected EC2 account, role and region")
    return selected


def pod_node(pod, workload, termination):
    try:
        if (pod["metadata"]["uid"] != termination["pod_uid"] or
                pod["metadata"]["name"] != termination["pod_name"] or
                pod["metadata"]["namespace"] != workload["namespace"] or
                not workload_source.valid_node_name(pod["spec"]["nodeName"])):
            raise ValueError
        return pod["spec"]["nodeName"]
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("CPU capacity Pod differs from independently terminated worker") from error


def node_instance(node, name, region, start):
    try:
        metadata = node["metadata"]
        provider = node["spec"]["providerID"]
        match = re.fullmatch(r"aws:///([a-z]{2}-[a-z]+-[0-9][a-z])/(i-[a-f0-9]{17})", provider)
        capacity = node["status"]["capacity"]["cpu"]
        if (metadata["name"] != name or not workload_source.UID.fullmatch(metadata["uid"]) or
                metadata.get("deletionTimestamp") is not None or
                workload_source._instant(metadata["creationTimestamp"]) > start or
                not match or match[1][:-1] != region or
                not isinstance(capacity, str) or not re.fullmatch(r"[1-9][0-9]{0,3}", capacity)):
            raise ValueError
        return match[1], match[2], int(capacity)
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("CPU capacity requires the worker's native EC2 Node identity") from error


def instance(response, selected, instance_id):
    try:
        reservations = response["Reservations"]
        if (response.get("NextToken") or len(reservations) != 1 or
                reservations[0]["OwnerId"] != selected["account"] or len(reservations[0]["Instances"]) != 1):
            raise ValueError
        observed = reservations[0]["Instances"][0]
        if (observed["InstanceId"] != instance_id or observed["State"]["Name"] != "running" or
                not isinstance(observed["InstanceType"], str) or
                not re.fullmatch(r"[a-z0-9-]+\.[a-z0-9]+", observed["InstanceType"])):
            raise ValueError
        return observed
    except (IndexError, KeyError, TypeError, ValueError, AttributeError) as error:
        raise ValueError("CPU capacity EC2 instance is foreign, stopped or ambiguous") from error


def evaluate(documents, workload, termination, observed_at):
    selected = selection(workload)
    if (not isinstance(documents, dict) or set(documents) != {"authority", "pod", "node", "instance", "type"} or
            len(json.dumps(documents)) > 65536):
        raise ValueError("CPU capacity observation is incomplete or unbounded")
    try:
        authority = documents["authority"]
        if (authority["Account"] != selected["account"] or not authority["Arn"].startswith(
                f"arn:aws:sts::{selected['account']}:assumed-role/{selected['role']}/")):
            raise ValueError
        start = workload_source._instant(termination["container_started_at"])
        end = workload_source._instant(termination["terminated_before"])
        if not start < end <= workload_source._instant(observed_at):
            raise ValueError
        name = pod_node(documents["pod"], workload, termination)
        zone, instance_id, node_cpus = node_instance(documents["node"], name, selected["region"], start)
        observed = instance(documents["instance"], selected, instance_id)
        types = documents["type"]["InstanceTypes"]
        if (documents["type"].get("NextToken") or len(types) != 1 or
                types[0]["InstanceType"] != observed["InstanceType"] or
                observed["Placement"]["AvailabilityZone"] != zone or
                workload_source._instant(observed["LaunchTime"]) > start):
            raise ValueError
        maximum = types[0]["VCpuInfo"]["DefaultVCpus"]
        options = observed["CpuOptions"]
        if (type(maximum) is not int or not 1 <= maximum <= 4096 or
                any(type(options[field]) is not int or options[field] < 1 for field in ("CoreCount", "ThreadsPerCore")) or
                not node_cpus == options["CoreCount"] * options["ThreadsPerCore"] <= maximum):
            raise ValueError
    except (IndexError, KeyError, TypeError, ValueError, AttributeError) as error:
        raise ValueError("CPU capacity lacks an uninterrupted, identity-matched native instance") from error
    return {"scope": SCOPE, "maximum_vcpu": maximum, "source_revision": workload["source_revision"],
            "selection_sha256": digest(selected), "termination_sha256": digest(termination),
            "documents_sha256": digest(documents), "observed_at": observed_at}


def collect(workload, termination, *, clock, api=None, read=None):
    selected = selection(workload)
    api, read = api or workload_source.kubernetes, read or finalize.aws
    authority = read(selected["label"], "sts", "get-caller-identity")
    if (not isinstance(authority, dict) or authority.get("Account") != selected["account"] or
            not isinstance(authority.get("Arn"), str) or not authority["Arn"].startswith(
                f"arn:aws:sts::{selected['account']}:assumed-role/{selected['role']}/")):
        raise ValueError("selected CPU capacity account or role differs")
    pod = api(workload, "get", "pod", termination["pod_name"])
    name = pod_node(pod, workload, termination)
    node = api(workload, "get", "node", name)
    _, instance_id, _ = node_instance(node, name, selected["region"],
                                    workload_source._instant(termination["container_started_at"]))
    instances = read(selected["label"], "ec2", "describe-instances", "--region", selected["region"],
                     "--instance-ids", instance_id)
    native = instance(instances, selected, instance_id)
    types = read(selected["label"], "ec2", "describe-instance-types", "--region", selected["region"],
                 "--instance-types", native["InstanceType"])
    documents = {"authority": authority, "pod": pod, "node": node, "instance": instances, "type": types}
    observed_at = clock().isoformat()
    evaluate(documents, workload, termination, observed_at)
    confirmed_node = api(workload, "get", "node", name)
    confirmed_instances = read(selected["label"], "ec2", "describe-instances", "--region", selected["region"],
                               "--instance-ids", instance_id)
    confirmed = instance(confirmed_instances, selected, instance_id)
    if (pod_node(api(workload, "get", "pod", termination["pod_name"]), workload, termination) != name or
            confirmed_node.get("metadata", {}).get("uid") != node["metadata"]["uid"] or
            node_instance(confirmed_node, name, selected["region"], workload_source._instant(
                termination["container_started_at"])) != node_instance(
                    node, name, selected["region"], workload_source._instant(termination["container_started_at"])) or
            any(confirmed.get(field) != native.get(field)
                for field in ("InstanceType", "LaunchTime", "Placement", "CpuOptions"))):
        raise ValueError("worker CPU capacity identity changed during readback")
    return {"documents": documents, "observed_at": observed_at}


def validate_measurement(proof):
    if (not isinstance(proof, dict) or set(proof) != {"scope", "maximum_vcpu", "source_revision",
            "selection_sha256", "termination_sha256", "documents_sha256", "observed_at"} or
            proof["scope"] != SCOPE or type(proof["maximum_vcpu"]) is not int or
            not 1 <= proof["maximum_vcpu"] <= 4096 or
            not isinstance(proof["source_revision"], str) or not re.fullmatch(r"[a-f0-9]{40}", proof["source_revision"]) or
            any(not isinstance(proof[field], str) or not DIGEST.fullmatch(proof[field])
                for field in ("selection_sha256", "termination_sha256", "documents_sha256"))):
        raise ValueError("worker CPU capacity measurement is invalid")
    workload_source._instant(proof["observed_at"])
    return proof["maximum_vcpu"]
