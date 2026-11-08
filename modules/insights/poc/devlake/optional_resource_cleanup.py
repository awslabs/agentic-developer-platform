"""Retire pinned optional resources; refuse namespace cascades over retained data."""

import hashlib
import json
import re
import subprocess
import uuid
from datetime import UTC, datetime

import finalize
import finalizer_execution
import intent_ledger
import optional_retention
import optional_workload_cleanup
import workload_cleanup
import workload_source

KINDS = {
    "kubernetes_service_account": ("kubernetes_service_account_v1", "serviceaccounts", "/api/v1"),
    "kubernetes_service": ("kubernetes_service_v1", "services", "/api/v1"),
    "kubernetes_network_policy": ("kubernetes_network_policy_v1", "networkpolicies", "/apis/networking.k8s.io/v1"),
    "kubernetes_network_policy_deny": ("kubernetes_network_policy_v1", "networkpolicies", "/apis/networking.k8s.io/v1"),
    "kubernetes_network_policy_allow": ("kubernetes_network_policy_v1", "networkpolicies", "/apis/networking.k8s.io/v1"),
    "kubernetes_namespace": ("kubernetes_namespace_v1", "namespaces", "/api/v1"),
}


def kubernetes(config, verb, kind, name="", body=None):
    command = ["kubectl", "--kubeconfig", config["kubeconfig"], "--request-timeout=30s"]
    if kind == "inventory" and verb == "get":
        discovery = _command(command + ["api-resources", "--verbs=list", "--namespaced=true", "-o", "name"])
        resources = discovery.decode().splitlines()
        if (not resources or len(resources) > 128 or len(set(resources)) != len(resources) or
                any(not re.fullmatch(r"[a-z][a-z0-9.-]*", resource) for resource in resources)):
            raise ValueError("optional namespace API inventory is incomplete")
        entries = []
        for resource in resources:
            listing = json.loads(_command(command + ["--namespace", config["namespace"], "get", resource,
                                                       "--chunk-size=0", "-o", "json"]))
            if (not isinstance(listing, dict) or not isinstance(listing.get("metadata"), dict) or
                    listing["metadata"].get("continue") or not isinstance(listing.get("items"), list) or
                    len(listing["items"]) > 200):
                raise ValueError("optional namespace resource inventory is incomplete")
            entries.extend({"resource": resource, "object": item} for item in listing["items"])
        return entries
    if kind not in KINDS:
        raise ValueError("unsupported optional resource operation")
    _, resource, prefix = KINDS[kind]
    path = prefix + ("" if kind == "kubernetes_namespace" else "/namespaces/" + config["namespace"])
    if verb == "get":
        arguments = ([] if kind == "kubernetes_namespace" else ["--namespace", config["namespace"]])
        raw = _command(command + arguments + ["get", resource, name, "--ignore-not-found=true", "-o", "json"])
        return json.loads(raw) if raw.strip() else None
    if verb == "delete":
        return json.loads(_command(command + ["delete", "--raw", path + "/" + resource + "/" + name,
                                              "-f", "-"], workload_cleanup._bytes(body)))
    raise ValueError("unsupported optional resource operation")


def _command(command, body=None):
    try:
        result = subprocess.run(command, input=body, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=35, check=True)
        if len(result.stdout) > optional_workload_cleanup.MAX_STATE:
            raise ValueError("unbounded optional resource readback")
        return result.stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("optional resource cleanup or readback is unavailable") from error


def _ownership(raw, intent):
    try:
        state = json.loads(raw)
        if (state.get("version") != 4 or type(state.get("serial")) is not int or
                not isinstance(state.get("lineage"), str) or not state["lineage"] or
                not isinstance(state.get("resources"), list)):
            raise ValueError
        result = {}
        for key, identity in intent["owned"].items():
            if key == "kubernetes_deployment":
                continue
            terraform_kind = KINDS[key][0] if key in KINDS else "aws_" + key
            matches = []
            for resource in state["resources"]:
                if resource.get("mode") != "managed" or resource.get("type") != terraform_kind:
                    continue
                for instance in resource["instances"]:
                    if instance.get("deposed"):
                        raise ValueError
                    attributes = instance["attributes"]
                    if key in KINDS:
                        metadata, = attributes["metadata"]
                        native_name = metadata["name"] if key == "kubernetes_namespace" else (
                            metadata["namespace"] + "/" + metadata["name"])
                        if native_name == identity:
                            uid = metadata["uid"]
                            if not isinstance(uid, str) or not workload_source.UID.fullmatch(uid):
                                raise ValueError
                            matches.append({"name": identity, "uid": uid})
                    elif key == "iam_role" and attributes.get("name") == identity:
                        if (not re.fullmatch(r"AROA[A-Z0-9]{17}", attributes.get("unique_id", "")) or
                                attributes.get("arn") != f"arn:aws:iam::{intent['account']}:role/{identity}"):
                            raise ValueError
                        matches.append({"name": identity, "uid": attributes["unique_id"], "arn": attributes["arn"]})
                    elif key == "iam_role_policy" and attributes.get("role", "") + "/" + attributes.get("name", "") == identity:
                        policy = json.loads(attributes["policy"])
                        matches.append({"name": identity, "policy_sha256": hashlib.sha256(
                            workload_cleanup._bytes(policy)).hexdigest()})
            if len(matches) != 1:
                raise ValueError
            result[key] = matches[0]
        return result
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("optional resource cleanup requires complete pinned Terraform ownership") from error


def _role(scope, owner, aws):
    listing = aws(scope[6], "iam", "list-roles", "--max-items", "1000")
    if (not isinstance(listing, dict) or listing.get("IsTruncated") or listing.get("NextToken") or
            listing.get("Marker") or not isinstance(listing.get("Roles"), list) or len(listing["Roles"]) > 1000 or
            any(not isinstance(role, dict) or not isinstance(role.get("RoleName"), str) or
                not isinstance(role.get("RoleId"), str) or not isinstance(role.get("Arn"), str)
                for role in listing["Roles"])):
        raise ValueError("optional IAM role inventory is incomplete")
    matches = [role for role in listing["Roles"] if isinstance(role, dict) and role.get("RoleName") == owner["name"]]
    if not matches:
        return None
    if len(matches) != 1 or matches[0].get("RoleId") != owner["uid"] or matches[0].get("Arn") != owner["arn"]:
        raise ValueError("optional IAM role differs from Terraform ownership")
    return matches[0]


def _role_dependencies(scope, owner, policy, aws):
    for operation, key in (("list-attached-role-policies", "AttachedPolicies"),
                           ("list-instance-profiles-for-role", "InstanceProfiles"),
                           ("list-role-policies", "PolicyNames")):
        value = aws(scope[6], "iam", operation, "--role-name", owner["name"])
        if (not isinstance(value, dict) or value.get("IsTruncated") or value.get("Marker") or value.get("NextToken") or
                not isinstance(value.get(key), list)):
            raise ValueError("optional IAM role dependencies are incomplete")
        expected = [policy["name"].split("/")[1]] if policy and key == "PolicyNames" else []
        if value[key] not in ([], expected):
            raise ValueError("optional IAM role has unowned dependencies")
        if key == "PolicyNames" and value[key]:
            observed = aws(scope[6], "iam", "get-role-policy", "--role-name", owner["name"],
                           "--policy-name", expected[0])
            if (observed.get("RoleName") != owner["name"] or observed.get("PolicyName") != expected[0] or
                    not isinstance(observed.get("PolicyDocument"), dict) or
                    hashlib.sha256(workload_cleanup._bytes(observed["PolicyDocument"])).hexdigest() != policy["policy_sha256"]):
                raise ValueError("optional IAM policy differs from Terraform ownership")
            return expected[0]
    return None


def _object(config, kind, owner, api):
    name = owner["name"].split("/")[-1]
    observed = api(config, "get", kind, name)
    if observed is None:
        return None
    metadata = observed.get("metadata") if isinstance(observed, dict) else None
    if (not isinstance(metadata, dict) or metadata.get("name") != name or metadata.get("uid") != owner["uid"] or
            (kind != "kubernetes_namespace" and metadata.get("namespace") != config["namespace"]) or
            metadata.get("ownerReferences") or not isinstance(metadata.get("resourceVersion"), str) or
            not metadata["resourceVersion"]):
        raise ValueError("optional resource differs from Terraform ownership")
    return observed


def _empty_namespace(config, api):
    entries = api(config, "get", "inventory")
    if not isinstance(entries, list) or len(entries) > 25600:
        raise ValueError("optional namespace inventory is incomplete")
    for entry in entries:
        metadata = entry.get("object", {}).get("metadata", {}) if isinstance(entry, dict) else {}
        if (metadata.get("namespace") != config["namespace"] or
                (entry.get("resource"), metadata.get("name")) not in (
                    ("serviceaccounts", "default"), ("configmaps", "kube-root-ca.crt"))):
            raise ValueError("optional namespace contains shared or retained resources")


def _namespace_ownership(config, owners, intent, api):
    entries = api(config, "get", "inventory")
    if not isinstance(entries, list) or len(entries) > 25600:
        raise ValueError("optional namespace inventory is incomplete")
    allowed = {(KINDS[kind][1], owner["name"].split("/")[-1]): owner["uid"]
               for kind, owner in owners.items() if kind in KINDS and kind != "kubernetes_namespace"}
    service = owners.get("kubernetes_service")
    live_service = _object(config, "kubernetes_service", service, api) if service else None
    for entry in entries:
        metadata = entry.get("object", {}).get("metadata", {}) if isinstance(entry, dict) else {}
        resource = entry.get("resource", "").split(".")[0] if isinstance(entry, dict) else ""
        identity = (resource, metadata.get("name"))
        if metadata.get("namespace") != config["namespace"]:
            raise ValueError("optional namespace inventory identity differs")
        if identity in allowed and metadata.get("uid") == allowed[identity]:
            continue
        if identity in (("serviceaccounts", "default"), ("configmaps", "kube-root-ca.crt")):
            continue
        if identity == ("configmaps", intent["retained"].get("ca_configmap")):
            continue
        if resource == "endpoints" and service and _controller_endpoints(entry["object"], live_service, service):
            continue
        if resource == "endpointslices" and service and any(
                owner.get("kind") == "Service" and owner.get("uid") == service["uid"]
                for owner in metadata.get("ownerReferences", []) if isinstance(owner, dict)):
            continue
        raise ValueError("optional namespace contains unowned resources; dependencies preserved")


def _controller_endpoints(endpoint, service, owner):
    spec = service.get("spec") if isinstance(service, dict) else None
    metadata = endpoint.get("metadata") if isinstance(endpoint, dict) else None
    if (not isinstance(spec, dict) or spec.get("type") != "ClusterIP" or
            not isinstance(spec.get("selector"), dict) or not spec["selector"] or
            not isinstance(metadata, dict) or metadata.get("name") != owner["name"].split("/")[-1] or
            endpoint.get("apiVersion") != "v1" or endpoint.get("kind") != "Endpoints" or
            endpoint.get("subsets", []) != [] or not isinstance(metadata.get("labels"), dict) or
            metadata["labels"].get("endpoints.kubernetes.io/managed-by") != "endpoint-controller"):
        return False
    references = metadata.get("ownerReferences", [])
    return isinstance(references, list) and all(
        isinstance(reference, dict) and reference.get("kind") == "Service" and reference.get("uid") == owner["uid"]
        for reference in references)


def _attempt(store, campaign_id, revision, stage, owner, now, execution=None):
    for index in range(workload_cleanup.MAX_ATTEMPTS):
        key = stage + f"-attempt-{index}"
        previous = workload_cleanup._read(store, campaign_id, revision, key)
        if previous is None:
            attempt = {"ownership": owner, "at": now.isoformat(), "nonce": uuid.uuid4().hex}
            if execution is not None:
                attempt["execution"] = execution
            workload_cleanup._save(store, campaign_id, revision, key,
                                   attempt)
            return key
        if (set(previous) - {"execution"} != {"ownership", "at", "nonce"} or previous["ownership"] != owner or
                not isinstance(previous["nonce"], str) or not re.fullmatch(r"[a-f0-9]{32}", previous["nonce"])):
            raise ValueError("optional resource deletion checkpoint differs")
        if (now - workload_source._instant(previous["at"])).total_seconds() < workload_cleanup.LEASE_SECONDS:
            raise ValueError("optional resource deletion is in flight or unknown")
    raise ValueError("optional resource cleanup retry limit reached")


def _remove(store, campaign_id, revision, stage, owner, remove, present, clock, message, execution=None):
    key = _attempt(store, campaign_id, revision, stage, owner, clock(), execution)
    attempt = workload_cleanup._read(store, campaign_id, revision, key)
    response = "acknowledged"
    try:
        remove()
    except (ValueError, OSError):
        response = "error"
    observation = {"attempt_sha256": hashlib.sha256(workload_cleanup._bytes(attempt)).hexdigest(),
                   "response": response, "state": "unknown"}
    try:
        observation["state"] = "present" if present() else "absent"
    finally:
        observation["at"] = clock().isoformat()
        workload_cleanup._save(store, campaign_id, revision, key + "-observation", observation)
    if observation["state"] != "absent":
        raise ValueError(message)


def _removal_history(store, campaign_id, revision, stage, owners, now, entries=None):
    histories = {}
    observed_count = failed_count = unknown_count = recovered_count = 0
    for kind, owner in sorted(owners.items()):
        if kind == "iam_role_policy":
            continue
        suffix = {"iam_role": "iam", "kubernetes_namespace": "namespace"}.get(kind, kind)
        history = []
        missing = failed = recovered = False
        previous_at = previous_observed = None
        for index in range(workload_cleanup.MAX_ATTEMPTS):
            key = stage + f"-{suffix}-attempt-{index}"
            attempt = workload_cleanup._read(store, campaign_id, revision, key)
            observation = workload_cleanup._read(store, campaign_id, revision, key + "-observation")
            if attempt is None:
                if observation is not None:
                    raise ValueError("optional removal observation has no attempt")
                missing = True
                continue
            if (missing or set(attempt) - {"execution"} != {"ownership", "at", "nonce"} or attempt["ownership"] != owner or
                    not isinstance(attempt["nonce"], str) or not re.fullmatch(r"[a-f0-9]{32}", attempt["nonce"])):
                raise ValueError("optional resource deletion checkpoint differs")
            if "execution" in attempt:
                context = attempt["execution"]
                if not isinstance(context, dict):
                    raise ValueError("optional removal execution is invalid")
                finalizer_execution.validate_context(context, context.get("source_revision"), context.get("mode"))
            started = workload_source._instant(attempt["at"])
            if (started > now or previous_at is not None and
                    (started - previous_at).total_seconds() < workload_cleanup.LEASE_SECONDS or
                    previous_observed is not None and started < previous_observed):
                raise ValueError("optional removal attempt chronology differs")
            previous_at = started
            if observation is not None:
                if (set(observation) != {"attempt_sha256", "response", "state", "at"} or
                        observation["attempt_sha256"] != hashlib.sha256(workload_cleanup._bytes(attempt)).hexdigest() or
                        observation["response"] not in ("acknowledged", "error") or
                        observation["state"] not in ("present", "absent", "unknown")):
                    raise ValueError("optional removal observation differs from its attempt")
                previous_observed = workload_source._instant(observation["at"])
                if not started <= previous_observed <= now:
                    raise ValueError("optional removal observation chronology differs")
                observed_count += 1
                if observation["state"] == "present" and observation["response"] == "error":
                    failed = True
                    failed_count += 1
                if observation["state"] == "absent" and failed:
                    recovered = True
            unknown_count += observation is None or observation["state"] == "unknown"
            history.append({"attempt": attempt, "observation": observation})
            if entries is not None:
                entries.append({"attempt": attempt, "observation": observation})
        recovered_count += recovered
        histories[kind] = history
    return {"scope": "optional-resource-removal-history/1", "attempts": sum(map(len, histories.values())),
            "observed_attempts": observed_count, "failed_attempts": failed_count,
            "unknown_attempts": unknown_count, "recovered_resources": recovered_count,
            "sha256": hashlib.sha256(workload_cleanup._bytes(histories)).hexdigest()}


def validate_removal_history(history):
    counters = ("attempts", "observed_attempts", "failed_attempts", "unknown_attempts", "recovered_resources")
    if (not isinstance(history, dict) or set(history) != {"scope", "sha256", *counters} or
            history["scope"] != "optional-resource-removal-history/1" or
            not isinstance(history["sha256"], str) or not intent_ledger.DIGEST.fullmatch(history["sha256"]) or
            any(type(history[field]) is not int or not 0 <= history[field] <= (len(KINDS) + 1) * workload_cleanup.MAX_ATTEMPTS
                for field in counters) or
            not history["recovered_resources"] <= history["failed_attempts"] <= history["observed_attempts"] <= history["attempts"] or
            history["unknown_attempts"] + history["failed_attempts"] > history["attempts"] or
            history["attempts"] - history["observed_attempts"] > history["unknown_attempts"]):
        raise ValueError("optional removal history is invalid")


def validate_recovery_measurement(cleanup):
    proof = cleanup.get("optional_removal_recovery")
    if proof is None:
        validate_execution_measurement(cleanup)
        return
    resources = cleanup.get("optional_owned_resources")
    if (not isinstance(proof, dict) or set(proof) != {"scope", "histories"} or
            proof["scope"] != "independent-optional-removal-history" or
            not isinstance(proof["histories"], dict) or not proof["histories"] or
            not isinstance(resources, dict) or type(resources.get("count")) is not int or
            len(proof["histories"]) != resources["count"] or
            any(not isinstance(key, str) or not intent_ledger.DIGEST.fullmatch(key) for key in proof["histories"])):
        raise ValueError("optional removal recovery measurement is invalid")
    for history in proof["histories"].values():
        if history is not None:
            validate_removal_history(history)
    validate_execution_measurement(cleanup)


def validate_execution_measurement(cleanup):
    proof = cleanup.get("optional_removal_execution")
    if proof is None:
        return
    recovery = cleanup.get("optional_removal_recovery", {})
    histories = recovery.get("histories") if isinstance(recovery, dict) else None
    counters = ("attempts", "verified_attempts", "missing_attempts", "unknown_attempts", "missing_histories")
    if (not isinstance(proof, dict) or set(proof) != {
            "scope", "source_revision", "status", "modes", "history_sha256", "evidence_sha256", *counters} or
            proof["scope"] != "independent-recorded-optional-removal-executions/1" or
            not isinstance(proof["source_revision"], str) or not re.fullmatch(r"[a-f0-9]{40}", proof["source_revision"]) or
            cleanup.get("pilot_id") != "devlake-" + proof["source_revision"] or
            not isinstance(histories, dict) or not histories or
            any(type(proof[field]) is not int or proof[field] < 0 for field in counters) or
            proof["modes"] not in ([], ["manual"], ["scheduled"], ["manual", "scheduled"]) or
            any(not isinstance(proof[field], str) or not intent_ledger.DIGEST.fullmatch(proof[field])
                for field in ("history_sha256", "evidence_sha256"))):
        raise ValueError("optional removal execution measurement is invalid")
    for history in histories.values():
        if history is not None:
            validate_removal_history(history)
    if (proof["history_sha256"] != hashlib.sha256(workload_cleanup._bytes(histories)).hexdigest() or
            proof["attempts"] != sum(history["attempts"] for history in histories.values() if history is not None) or
            proof["unknown_attempts"] != sum(history["unknown_attempts"] for history in histories.values() if history is not None) or
            proof["missing_histories"] != sum(history is None for history in histories.values()) or
            proof["verified_attempts"] + proof["missing_attempts"] != proof["attempts"] or
            bool(proof["verified_attempts"]) != bool(proof["modes"]) or
            proof["status"] != ("incomplete" if not proof["attempts"] or proof["missing_attempts"] or
                                proof["unknown_attempts"] or proof["missing_histories"] else "complete")):
        raise ValueError("optional removal execution differs from sealed history")


def retire(scope, intent, selection, store, campaign_id, revision, api=None, read_state=None, aws=None, clock=None,
           retention=None, execution=None):
    if execution is not None:
        if not isinstance(execution, dict):
            raise ValueError("optional removal execution is invalid")
        finalizer_execution.validate_context(execution, execution.get("source_revision"), execution.get("mode"))
    api = kubernetes if api is None else api
    aws = finalize.aws if aws is None else aws
    read_state = optional_workload_cleanup.terraform_state if read_state is None else read_state
    clock = (lambda: datetime.now(UTC)) if clock is None else clock
    identity = {"campaign_id": campaign_id, "source_revision": revision,
                "intent_sha256": hashlib.sha256(workload_cleanup._bytes(intent)).hexdigest(),
                "state_sha256": selection["state_sha256"]}
    stage = "optional-resources-" + hashlib.sha256(workload_cleanup._bytes(identity)).hexdigest()
    ownership = workload_cleanup._read(store, campaign_id, revision, stage + "-owner")
    if ownership is None:
        raw = read_state(scope, intent)
        if not isinstance(raw, bytes) or not 0 < len(raw) <= optional_workload_cleanup.MAX_STATE or hashlib.sha256(raw).hexdigest() != selection["state_sha256"]:
            raise ValueError("optional resource cleanup Terraform state pin differs")
        ownership = {**identity, "resources": _ownership(raw, intent)}
        workload_cleanup._save(store, campaign_id, revision, stage + "-owner", ownership)
    if (set(ownership) != set(identity) | {"resources"} or any(ownership.get(key) != value for key, value in identity.items()) or
            not isinstance(ownership["resources"], dict) or
            set(ownership["resources"]) != set(intent["owned"]) - {"kubernetes_deployment"}):
        raise ValueError("optional resource cleanup ownership checkpoint differs")
    owners = ownership["resources"]
    history = _removal_history(store, campaign_id, revision, stage, owners, clock())
    previous = workload_cleanup._read(store, campaign_id, revision, stage + "-receipt")
    if previous is not None and "removal_history" in previous and previous["removal_history"] != history:
        raise ValueError("optional removal history differs from sealed receipt")
    config = {**selection, "namespace": intent["owned"]["kubernetes_namespace"]}
    for kind, owner in sorted(owners.items()):
        if owner.get("name") != intent["owned"][kind]:
            raise ValueError("optional resource cleanup owner name differs")
        if kind in KINDS:
            if set(owner) != {"name", "uid"} or not isinstance(owner["uid"], str) or not workload_source.UID.fullmatch(owner["uid"]):
                raise ValueError("optional resource cleanup owner UID differs")
            _object(config, kind, owner, api)
    if _object(config, "kubernetes_namespace", owners["kubernetes_namespace"], api) is not None:
        _namespace_ownership(config, owners, intent, api)
    if retention is not None:
        if _object(config, "kubernetes_namespace", owners["kubernetes_namespace"], api) is None:
            raise ValueError("accepted retained namespace is missing")
        optional_retention.observe(config, retention, intent, owners["kubernetes_namespace"], api, clock(), retired=False)
    role = _role(scope, owners["iam_role"], aws)
    if role is not None:
        _role_dependencies(scope, owners["iam_role"], owners.get("iam_role_policy"), aws)
    for kind, owner in sorted(owners.items()):
        if kind not in KINDS or kind == "kubernetes_namespace":
            continue
        observed = _object(config, kind, owner, api)
        if observed is not None:
            body = {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Foreground",
                    "preconditions": {"uid": owner["uid"], "resourceVersion": observed["metadata"]["resourceVersion"]}}
            _remove(store, campaign_id, revision, stage + "-" + kind, owner,
                    lambda: api(config, "delete", kind, owner["name"].split("/")[-1], body),
                    lambda: _object(config, kind, owner, api) is not None, clock, "optional resource remains present", execution)
    if _role(scope, owners["iam_role"], aws) is not None:
        policy = _role_dependencies(scope, owners["iam_role"], owners.get("iam_role_policy"), aws)
        def remove_role():
            if policy is not None:
                aws(scope[6], "iam", "delete-role-policy", "--role-name", owners["iam_role"]["name"], "--policy-name", policy)
            if _role(scope, owners["iam_role"], aws) is not None:
                aws(scope[6], "iam", "delete-role", "--role-name", owners["iam_role"]["name"])
        _remove(store, campaign_id, revision, stage + "-iam", owners["iam_role"], remove_role,
                lambda: _role(scope, owners["iam_role"], aws) is not None, clock, "optional IAM role remains present", execution)
    namespace = owners["kubernetes_namespace"]
    observed = _object(config, "kubernetes_namespace", namespace, api)
    if observed is not None and retention is None:
        if intent["retained"]:
            raise ValueError("optional namespace retention needs a qualified expiry and cost disposition")
        _empty_namespace(config, api)
        body = {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Foreground",
                "preconditions": {"uid": namespace["uid"], "resourceVersion": observed["metadata"]["resourceVersion"]}}
        _remove(store, campaign_id, revision, stage + "-namespace", namespace,
                lambda: api(config, "delete", "kubernetes_namespace", namespace["name"], body),
                lambda: _object(config, "kubernetes_namespace", namespace, api) is not None,
                clock, "optional namespace remains present", execution)
    for kind, owner in owners.items():
        if kind == "kubernetes_namespace" and retention is not None:
            if _object(config, kind, owner, api) is None:
                raise ValueError("accepted retained namespace is missing")
            optional_retention.observe(config, retention, intent, owner, api, clock(), retired=True)
            continue
        if kind in KINDS and _object(config, kind, owner, api) is not None:
            raise ValueError("optional resource reappeared during cleanup")
    if _role(scope, owners["iam_role"], aws) is not None:
        raise ValueError("optional IAM role reappeared during cleanup")
    proof = {"scope": "optional-owned-resource-absence", **ownership, "outcome": "absent"}
    if retention is not None:
        proof.update(scope="optional-owned-resource-disposition", outcome="retained", retention=retention)
    if previous is None or "removal_history" in previous:
        proof["removal_history"] = _removal_history(store, campaign_id, revision, stage, owners, clock())
    if previous is not None:
        if (set(previous) != set(proof) | {"verified_at"} or any(previous[key] != value for key, value in proof.items()) or
                workload_source._instant(previous["verified_at"]) > clock()):
            raise ValueError("optional resource cleanup receipt differs")
        return previous
    proof["verified_at"] = clock().isoformat()
    workload_cleanup._save(store, campaign_id, revision, stage + "-receipt", proof)
    return proof


def campaign_resources(config, store, campaign_id, revision, scope, record, expected_binding, expected_expiry,
                       mode="scheduled"):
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
        raise ValueError("optional resource cleanup requires sealed terminal campaign authority")
    policies = optional_retention.accepted(config, store, campaign_id, revision, intents, lambda: datetime.now(UTC))
    execution = finalizer_execution.capture(record["finalizer_revision"], mode)
    return [retire(scope, intent, selections[key], store, campaign_id, revision,
                   retention=policies.get(hashlib.sha256(workload_cleanup._bytes(intent)).hexdigest()), execution=execution)
            for key, intent in sorted(intents.items())]


def validate_receipts(receipts, intents, binding, now):
    if (not isinstance(receipts, list) or len(receipts) != len(intents) or not isinstance(binding, dict) or
            len({receipt.get("intent_sha256") for receipt in receipts if isinstance(receipt, dict)}) != len(intents)):
        raise ValueError("optional resource cleanup receipts are incomplete")
    expected = {hashlib.sha256(workload_cleanup._bytes(intent)).hexdigest(): intent for intent in intents.values()}
    for receipt in receipts:
        retained = isinstance(receipt, dict) and receipt.get("outcome") == "retained"
        fields = {"scope", "campaign_id", "source_revision", "intent_sha256", "state_sha256", "resources", "outcome", "verified_at"}
        if retained:
            fields.add("retention")
        if isinstance(receipt, dict) and "removal_history" in receipt:
            fields.add("removal_history")
            validate_removal_history(receipt["removal_history"])
        if (not isinstance(receipt, dict) or set(receipt) != fields or receipt["scope"] != (
                    "optional-owned-resource-disposition" if retained else "optional-owned-resource-absence") or
                receipt["outcome"] != ("retained" if retained else "absent") or
                receipt["campaign_id"] != binding.get("campaign_id") or receipt["source_revision"] != binding.get("source_revision") or
                receipt["intent_sha256"] not in expected or not isinstance(receipt["state_sha256"], str) or
                not intent_ledger.DIGEST.fullmatch(receipt["state_sha256"]) or
                workload_source._instant(receipt["verified_at"]) > now):
            raise ValueError("optional resource cleanup receipt provenance differs")
        intent = expected[receipt["intent_sha256"]]
        owners = receipt["resources"]
        if not isinstance(owners, dict) or set(owners) != set(intent["owned"]) - {"kubernetes_deployment"}:
            raise ValueError("optional resource cleanup receipt inventory differs")
        for kind, owner in owners.items():
            if not isinstance(owner, dict) or owner.get("name") != intent["owned"][kind]:
                raise ValueError("optional resource cleanup receipt identity differs")
            if kind in KINDS and (set(owner) != {"name", "uid"} or not isinstance(owner["uid"], str) or
                                  not workload_source.UID.fullmatch(owner["uid"])):
                raise ValueError("optional resource cleanup receipt Kubernetes UID differs")
            if kind == "iam_role" and (set(owner) != {"name", "uid", "arn"} or
                    not isinstance(owner["uid"], str) or not re.fullmatch(r"AROA[A-Z0-9]{17}", owner["uid"]) or
                    owner["arn"] != f"arn:aws:iam::{intent['account']}:role/{owner['name']}"):
                raise ValueError("optional resource cleanup receipt IAM identity differs")
            if kind == "iam_role_policy" and (set(owner) != {"name", "policy_sha256"} or
                    not isinstance(owner["policy_sha256"], str) or not intent_ledger.DIGEST.fullmatch(owner["policy_sha256"])):
                raise ValueError("optional resource cleanup receipt policy differs")
        if retained:
            optional_retention.validate(receipt["retention"], intent, owners["kubernetes_namespace"],
                                        workload_source._instant(receipt["verified_at"]))


def observe_receipts(config, store, scope, record, api=None, aws=None, clock=None):
    import operating_batch_source

    api = kubernetes if api is None else api
    aws = finalize.aws if aws is None else aws
    clock = (lambda: datetime.now(UTC)) if clock is None else clock
    binding = record.get("campaign", {})
    campaign_id, revision = binding.get("campaign_id"), binding.get("source_revision")
    intents = record.get("optional_resources", {})
    receipts = record.get("optional_cleanup")
    intent_ledger.validate(intents, scope[2], scope[3], record["artifacts"])
    validate_receipts(receipts, intents, binding, clock())
    operating_batch_source.verify_inventory(config, store, campaign_id, revision)
    selections = config.get("optional_workloads")
    if not isinstance(selections, dict) or set(selections) != set(intents):
        raise ValueError("optional resource cleanup observation selection differs")
    policies = optional_retention.accepted(config, store, campaign_id, revision, intents, clock)
    for key, intent in intents.items():
        identity = {"campaign_id": campaign_id, "source_revision": revision,
                    "intent_sha256": hashlib.sha256(workload_cleanup._bytes(intent)).hexdigest(),
                    "state_sha256": selections[key]["state_sha256"]}
        stage = "optional-resources-" + hashlib.sha256(workload_cleanup._bytes(identity)).hexdigest()
        receipt = workload_cleanup._read(store, campaign_id, revision, stage + "-receipt")
        ownership = workload_cleanup._read(store, campaign_id, revision, stage + "-owner")
        retention = policies.get(identity["intent_sha256"])
        expected = {"scope": "optional-owned-resource-disposition", "outcome": "retained", "retention": retention} if retention else {
            "scope": "optional-owned-resource-absence", "outcome": "absent"}
        if isinstance(receipt, dict) and "removal_history" in receipt and ownership is not None:
            expected["removal_history"] = _removal_history(
                store, campaign_id, revision, stage, ownership["resources"], workload_source._instant(receipt["verified_at"]))
        if (receipt not in receipts or ownership is None or receipt != {
                **ownership, **expected, "verified_at": receipt["verified_at"]} or
                any(ownership.get(field) != value for field, value in identity.items())):
            raise ValueError("optional resource cleanup private and protected receipts differ")
        selected = {**selections[key], "namespace": intent["owned"]["kubernetes_namespace"]}
        for kind, owner in receipt["resources"].items():
            if kind == "kubernetes_namespace" and retention is not None:
                if _object(selected, kind, owner, api) is None:
                    raise ValueError("accepted retained namespace is missing")
                optional_retention.observe(selected, retention, intent, owner, api, clock(), retired=True)
                continue
            if kind in KINDS and _object(selected, kind, owner, api) is not None:
                raise ValueError("optional resource cleanup absence differs from independent readback")
        if _role(scope, receipt["resources"]["iam_role"], aws) is not None:
            raise ValueError("optional IAM cleanup absence differs from independent readback")
    return receipts


def observe_execution(store, record, receipts, request=None, clock=None):
    import source_reader

    request = source_reader._github if request is None else request
    moment = datetime.now(UTC) if clock is None else clock()
    binding = record["campaign"]
    validate_receipts(receipts, record["optional_resources"], binding, moment)
    if receipts != record["optional_cleanup"]:
        raise ValueError("optional removal execution differs from protected receipts")
    histories = {receipt["intent_sha256"]: receipt.get("removal_history") for receipt in receipts}
    evidence, missing, modes = [], 0, set()
    for receipt in sorted(receipts, key=lambda item: item["intent_sha256"]):
        if "removal_history" not in receipt:
            continue
        identity = {field: receipt[field] for field in ("campaign_id", "source_revision", "intent_sha256", "state_sha256")}
        stage = "optional-resources-" + hashlib.sha256(workload_cleanup._bytes(identity)).hexdigest()
        entries = []
        history = _removal_history(store, binding["campaign_id"], binding["source_revision"], stage,
                                   receipt["resources"], workload_source._instant(receipt["verified_at"]), entries)
        if history != receipt["removal_history"]:
            raise ValueError("optional removal execution differs from sealed receipt")
        for entry in entries:
            attempt, observation = entry["attempt"], entry["observation"]
            context = attempt.get("execution")
            if context is None:
                missing += 1
                continue
            finalizer_execution.validate_context(context, record["finalizer_revision"], context.get("mode"))
            native = finalizer_execution.native_job(
                context, finalizer_execution.instant(attempt["at"]),
                finalizer_execution.instant(observation["at"]) if observation is not None else None, request, moment)
            evidence.append({"intent_sha256": receipt["intent_sha256"], **entry, "native": native})
            modes.add(context["mode"])
        if _removal_history(store, binding["campaign_id"], binding["source_revision"], stage,
                            receipt["resources"], workload_source._instant(receipt["verified_at"])) != history:
            raise ValueError("optional removal execution changed during native readback")
    attempts = sum(history["attempts"] for history in histories.values() if history is not None)
    unknown = sum(history["unknown_attempts"] for history in histories.values() if history is not None)
    missing_histories = sum(history is None for history in histories.values())
    result = {"scope": "independent-recorded-optional-removal-executions/1", "source_revision": record["finalizer_revision"],
              "status": "incomplete" if not attempts or missing or unknown or missing_histories else "complete",
              "attempts": attempts, "verified_attempts": len(evidence), "missing_attempts": missing,
              "unknown_attempts": unknown, "missing_histories": missing_histories, "modes": sorted(modes),
              "history_sha256": hashlib.sha256(workload_cleanup._bytes(histories)).hexdigest(),
              "evidence_sha256": hashlib.sha256(workload_cleanup._bytes(evidence)).hexdigest()}
    validate_execution_measurement({"pilot_id": record["pilot_id"], "optional_removal_execution": result,
                                    "optional_removal_recovery": {"histories": histories}})
    return result
