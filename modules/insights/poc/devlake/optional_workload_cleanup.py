"""Retire Terraform-owned optional Deployments without removing retained cell data."""

import hashlib
import json
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

import finalize
import intent_ledger
import workload_cleanup
import workload_source


MAX_STATE = 4 * 1024 * 1024


def terraform_state(scope, intent):
    with tempfile.TemporaryDirectory(prefix="devlake-cleanup-") as directory:
        path = Path(directory) / "state.json"
        result = finalize.aws(scope[6], "s3api", "get-object", "--bucket", "adp-terraform-state-" + scope[2],
                              "--key", intent["state_key"], "--expected-bucket-owner", scope[2], str(path))
        if (not isinstance(result, dict) or type(result.get("ContentLength")) is not int or
                not 0 < result["ContentLength"] <= MAX_STATE or path.stat().st_size != result["ContentLength"]):
            raise ValueError("optional Terraform state is empty or exceeds its bound")
        return path.read_bytes()


def kubernetes(config, verb, kind, name, body=None):
    namespace = config["namespace"]
    command = ["kubectl", "--kubeconfig", config["kubeconfig"], "--namespace", namespace, "--request-timeout=30s"]
    if verb == "get" and kind == "deployment":
        command += ["get", "deployment", name, "-o", "json", "--ignore-not-found=true"]
    elif verb == "get" and kind in ("replicasets", "pods"):
        prefix = "/apis/apps/v1" if kind == "replicasets" else "/api/v1"
        command += ["get", "--raw", f"{prefix}/namespaces/{namespace}/{kind}?limit=200"]
    elif verb == "delete" and kind == "deployment":
        command += ["delete", "--raw", f"/apis/apps/v1/namespaces/{namespace}/deployments/{name}", "-f", "-"]
    else:
        raise ValueError("unsupported optional workload cleanup operation")
    try:
        result = subprocess.run(command, input=workload_cleanup._bytes(body) if body else None,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=35, check=True)
        if len(result.stdout) > MAX_STATE:
            raise ValueError("unbounded optional workload readback")
        if verb == "get" and kind == "deployment" and not result.stdout.strip():
            return None
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError("optional workload cleanup or readback is unavailable") from error


def _inventory(config, kind, api):
    listing = api(config, "get", kind, "")
    if (not isinstance(listing, dict) or not isinstance(listing.get("metadata"), dict) or
            listing["metadata"].get("continue") or not isinstance(listing.get("items"), list) or
            len(listing["items"]) > 200):
        raise ValueError("optional workload child inventory is incomplete")
    for item in listing["items"]:
        metadata = item.get("metadata") if isinstance(item, dict) else None
        if (not isinstance(metadata, dict) or metadata.get("namespace") != config["namespace"] or
                not isinstance(metadata.get("uid"), str) or not workload_source.UID.fullmatch(metadata["uid"]) or
                not isinstance(metadata.get("ownerReferences", []), list) or
                any(not isinstance(owner, dict) for owner in metadata.get("ownerReferences", []))):
            raise ValueError("optional workload child inventory identity differs")
    return listing["items"]


def _observe(config, identity, uid, api, known_owners=()):
    deployment = api(config, "get", "deployment", identity["name"])
    if deployment is not None:
        metadata = deployment.get("metadata") if isinstance(deployment, dict) else None
        try:
            containers = deployment["spec"]["template"]["spec"]["containers"]
        except (KeyError, TypeError) as error:
            raise ValueError("optional Deployment differs from durable Terraform ownership") from error
        if (not isinstance(metadata, dict) or metadata.get("namespace") != identity["namespace"] or
                metadata.get("name") != identity["name"] or metadata.get("uid") != uid or
                metadata.get("ownerReferences") or not isinstance(metadata.get("resourceVersion"), str) or
                not metadata["resourceVersion"] or not isinstance(containers, list) or len(containers) != 1 or
                not isinstance(containers[0], dict) or containers[0].get("image") != identity["image"]):
            raise ValueError("optional Deployment differs from durable Terraform ownership")
    replicasets = _inventory(config, "replicasets", api)
    owned = {item["metadata"]["uid"] for item in replicasets
             if any(owner.get("uid") == uid and owner.get("kind") == "Deployment"
                    for owner in item["metadata"].get("ownerReferences", []))}
    pods = _inventory(config, "pods", api)
    children = bool(owned) or any(any(owner.get("kind") == "ReplicaSet" and
                                     (owner.get("uid") in owned | set(known_owners) or
                                      str(owner.get("name", "")).startswith(identity["name"] + "-"))
                                     for owner in item["metadata"].get("ownerReferences", [])) for item in pods)
    return deployment, children, owned | set(known_owners)


def _ownership(raw, identity):
    try:
        state = json.loads(raw)
        if (not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_STATE or state.get("version") != 4 or
                not isinstance(state.get("lineage"), str) or not state["lineage"] or
                type(state.get("serial")) is not int or state["serial"] < 0 or
                not isinstance(state.get("resources"), list)):
            raise ValueError
        matches = []
        for resource in state["resources"]:
            if resource.get("mode") != "managed" or resource.get("type") != "kubernetes_deployment_v1":
                continue
            for instance in resource["instances"]:
                metadata = instance["attributes"]["metadata"]
                if (isinstance(metadata, list) and len(metadata) == 1 and
                        metadata[0].get("namespace") == identity["namespace"] and
                        metadata[0].get("name") == identity["name"]):
                    matches.append(metadata[0].get("uid"))
        if len(matches) != 1 or not isinstance(matches[0], str) or not workload_source.UID.fullmatch(matches[0]):
            raise ValueError
    except (TypeError, KeyError, AttributeError, UnicodeError, ValueError) as error:
        raise ValueError("optional Deployment is not uniquely owned by its Terraform state") from error
    return {**identity, "uid": matches[0], "state_sha256": hashlib.sha256(raw).hexdigest()}


def retire(scope, intent, selection, store, campaign_id, revision, api=None, read_state=None, clock=None):
    api = api or kubernetes
    read_state = read_state or terraform_state
    instant = clock() if clock else datetime.now(timezone.utc)
    name = intent["owned"]["kubernetes_deployment"]
    namespace, name = name.split("/")
    if (not isinstance(selection, dict) or set(selection) != {"kubeconfig", "state_sha256"} or
            not isinstance(selection["kubeconfig"], str) or not selection["kubeconfig"].startswith("/") or
            not isinstance(selection["state_sha256"], str) or len(selection["state_sha256"]) != 64 or
            any(character not in "0123456789abcdef" for character in selection["state_sha256"]) or
            not workload_source.NAME.fullmatch(namespace) or not workload_source.NAME.fullmatch(name)):
        raise ValueError("optional workload cleanup selection is incomplete")
    config = {**selection, "namespace": namespace}
    identity = {"campaign_id": campaign_id, "source_revision": revision, "namespace": namespace, "name": name,
                "intent_sha256": hashlib.sha256(workload_cleanup._bytes(intent)).hexdigest(), "image": intent["image"]}
    stage = "optional-deployment-" + hashlib.sha256(workload_cleanup._bytes(identity)).hexdigest()
    ownership = workload_cleanup._read(store, campaign_id, revision, stage + "-owner")
    if ownership is None:
        raw = read_state(scope, intent)
        if not isinstance(raw, bytes) or hashlib.sha256(raw).hexdigest() != selection["state_sha256"]:
            raise ValueError("optional Terraform state pin differs from sealed selection")
        ownership = _ownership(raw, identity)
        workload_cleanup._save(store, campaign_id, revision, stage + "-owner", ownership)
    if (set(ownership) != set(identity) | {"uid", "state_sha256"} or
            any(ownership.get(field) != value for field, value in identity.items()) or
            not isinstance(ownership["uid"], str) or not workload_source.UID.fullmatch(ownership["uid"]) or
            ownership["state_sha256"] != selection["state_sha256"]):
        raise ValueError("optional Deployment ownership checkpoint differs")
    leases = [workload_cleanup._read(store, campaign_id, revision, stage + f"-attempt-{attempt}")
              for attempt in range(workload_cleanup.MAX_ATTEMPTS)]
    known_owners = set()
    for lease in leases:
        if lease is None:
            continue
        if (set(lease) != {"ownership", "started_at", "owner", "replicaset_uids"} or lease["ownership"] != ownership or
                not isinstance(lease["owner"], str) or len(lease["owner"]) != 32 or
                not isinstance(lease["replicaset_uids"], list) or
                any(not isinstance(uid, str) or not workload_source.UID.fullmatch(uid) for uid in lease["replicaset_uids"])):
            raise ValueError("optional Deployment deletion checkpoint differs")
        workload_source._instant(lease["started_at"])
        known_owners.update(lease["replicaset_uids"])
    deployment, children, known_owners = _observe(config, identity, ownership["uid"], api, known_owners)
    previous = workload_cleanup._read(store, campaign_id, revision, stage + "-receipt")
    proof = {"scope": "optional-deployment-only", **ownership, "outcome": "absent"}
    if previous is not None:
        if (set(previous) != set(proof) | {"verified_at"} or
                any(previous[field] != value for field, value in proof.items()) or
                workload_source._instant(previous["verified_at"]) > instant or deployment is not None or children):
            raise ValueError("optional Deployment receipt differs from independent readback")
        return previous
    if deployment is not None and not deployment["metadata"].get("deletionTimestamp"):
        for attempt, lease in enumerate(leases):
            attempt_stage = stage + f"-attempt-{attempt}"
            if lease is None:
                workload_cleanup._save(store, campaign_id, revision, attempt_stage,
                                       {"ownership": ownership, "started_at": instant.isoformat(),
                                        "owner": uuid.uuid4().hex, "replicaset_uids": sorted(known_owners)})
                break
            if (instant - workload_source._instant(lease["started_at"])).total_seconds() < workload_cleanup.LEASE_SECONDS:
                raise ValueError("optional Deployment deletion is in flight or unknown")
        else:
            raise ValueError("optional Deployment cleanup retry limit reached")
        body = {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Foreground",
                "preconditions": {"uid": ownership["uid"], "resourceVersion": deployment["metadata"]["resourceVersion"]}}
        try:
            api(config, "delete", "deployment", name, body)
        except ValueError:
            pass
        deployment, children, _ = _observe(config, identity, ownership["uid"], api, known_owners)
    if deployment is not None or children:
        raise ValueError("optional Deployment or its children are still present")
    verified_at = clock() if clock else datetime.now(timezone.utc)
    if verified_at < instant:
        raise ValueError("optional Deployment cleanup observation clock changed")
    receipt = {**proof, "verified_at": verified_at.isoformat()}
    workload_cleanup._save(store, campaign_id, revision, stage + "-receipt", receipt)
    return receipt


def campaign_deployments(config, store, campaign_id, revision, scope, record, expected_binding, expected_expiry):
    import operating_batch_source

    intents = record.get("optional_resources", {})
    if not intents:
        return []
    intent_ledger.validate(intents, scope[2], scope[3], record["artifacts"])
    operating_batch_source.verify_inventory(config, store, campaign_id, revision)
    selections = config.get("optional_workloads")
    if (record.get("campaign") != expected_binding or record.get("expires_at") != expected_expiry or
            expected_binding.get("campaign_id") != campaign_id or expected_binding.get("source_revision") != revision or
            not record.get("finalization_requested") or not isinstance(selections, dict) or set(selections) != set(intents)):
        raise ValueError("optional workload cleanup lacks sealed selection or terminal campaign authority")
    return [retire(scope, intent, selections[key], store, campaign_id, revision) for key, intent in sorted(intents.items())]
