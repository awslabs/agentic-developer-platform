"""Bind namespace retention to native pre-launch acceptance and current readback."""

import base64
import hashlib
import json

import evaluation_contract
import measurement_plan
import measurement_plan_source
import workload_source
from provider_profile_source import private_json

FIELD = "approved_limits_retention_rubric_and_evidence_refs"
KEY = "optional_namespace_retention"
COST = {"namespace": "no-workloads-or-volumes", "shared_database": "unverified"}


def validate_policy(policy, intent, namespace, moment):
    if (not isinstance(policy, dict) or set(policy) != {
            "scope", "intent_sha256", "namespace", "ca_configmap", "retained", "owner", "classification",
            "purpose", "expires_at", "remaining_cost"} or
            policy["scope"] != "optional-namespace-retention/1" or
            policy["intent_sha256"] != measurement_plan.digest(intent) or not intent.get("retained") or
            policy["namespace"] != namespace or policy["retained"] != intent["retained"] or
            policy["remaining_cost"] != COST or
            any(not isinstance(policy[field], str) or not policy[field].strip() or len(policy[field]) > 200 or
                any(ord(character) < 32 for character in policy[field])
                for field in ("owner", "classification", "purpose"))):
        raise ValueError("optional retention policy differs from the registered intent")
    selected = policy["ca_configmap"]
    if (not isinstance(selected, dict) or set(selected) != {"name", "uid", "content_sha256"} or
            selected["name"] != namespace["name"] + "/" + intent["retained"]["ca_configmap"] or
            not isinstance(selected["uid"], str) or not workload_source.UID.fullmatch(selected["uid"]) or
            not isinstance(selected["content_sha256"], str) or
            not measurement_plan.DIGEST.fullmatch(selected["content_sha256"]) or
            workload_source._instant(policy["expires_at"]) <= moment):
        raise ValueError("optional retention identity or expiry is invalid")


def validate(proof, intent, namespace, moment):
    if not isinstance(proof, dict) or set(proof) != {"policy", "acceptance"}:
        raise ValueError("optional retention lacks accepted provenance")
    validate_policy(proof["policy"], intent, namespace, moment)
    acceptance = proof["acceptance"]
    digests = {"document_sha256", "accepted_plan_hash", "flow_id_sha256", "accepted_decision_sha256",
               "requirement_revision", "record_sha256"}
    if (not isinstance(acceptance, dict) or set(acceptance) != digests | {"accepted_plan_version", "accepted_at"} or
            any(not isinstance(acceptance[field], str) or not measurement_plan.DIGEST.fullmatch(acceptance[field])
                for field in digests) or type(acceptance["accepted_plan_version"]) is not int or
            acceptance["accepted_plan_version"] < 1 or
            workload_source._instant(acceptance["accepted_at"]) > moment):
        raise ValueError("optional retention acceptance provenance is invalid")


def accepted(config, store, campaign_id, revision, intents, clock, read=None, request=None):
    selected = config.get(KEY)
    if selected is None:
        return {}
    if not isinstance(selected, dict) or set(selected) != {"definition", "config"}:
        raise ValueError("optional retention source selection is incomplete")
    raw = store._read(campaign_id, revision, "initial")
    if hashlib.sha256(raw).hexdigest() != store.verify_chain(campaign_id, revision, -1):
        raise ValueError("optional retention campaign snapshot differs")
    try:
        snapshot = json.loads(raw)
        manifest = json.loads(base64.b64decode(snapshot["files"]["manifest.json"], validate=True))
        if (snapshot["campaign_id"] != campaign_id or snapshot["revision"] != revision or
                manifest["campaign_id"] != campaign_id or manifest["source_revision"] != revision):
            raise ValueError
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("optional retention lacks the sealed campaign manifest") from error
    definition, source = private_json(selected["definition"]), private_json(selected["config"])
    mapping_raw = measurement_plan_source.MAPPING.read_bytes()
    if manifest.get("acceptance_mapping_sha256") != hashlib.sha256(mapping_raw).hexdigest():
        raise ValueError("optional retention acceptance mapping differs")
    receipt = measurement_plan_source.observe(
        manifest, json.loads(mapping_raw), definition, source, read=read, request=request,
        clock=clock, contract=evaluation_contract)
    native = receipt["observations"][evaluation_contract.KEY]
    record = private_json(source["readiness_records"][FIELD])
    selected_record = definition["readiness"][FIELD]
    if (record["state"] != "recorded" or selected_record["state"] != "recorded" or
            measurement_plan.digest(record) != selected_record["record_sha256"]):
        raise ValueError("optional retention record is not natively accepted")
    policies = record["details"].get(KEY)
    expected = {measurement_plan.digest(intent): intent for intent in intents.values() if intent["retained"]}
    if not isinstance(policies, dict) or set(policies) != set(expected):
        raise ValueError("optional retention inventory differs from the registered intents")
    acceptance = {field: native[field] for field in (
        "document_sha256", "accepted_plan_hash", "accepted_plan_version", "flow_id_sha256",
        "accepted_decision_sha256", "requirement_revision", "accepted_at")}
    acceptance["record_sha256"] = selected_record["record_sha256"]
    result = {}
    for identity, intent in expected.items():
        policy = policies[identity]
        namespace = policy.get("namespace") if isinstance(policy, dict) else None
        if (not isinstance(namespace, dict) or set(namespace) != {"name", "uid"} or
                namespace["name"] != intent["owned"]["kubernetes_namespace"] or
                not isinstance(namespace["uid"], str) or not workload_source.UID.fullmatch(namespace["uid"])):
            raise ValueError("optional retention namespace is not pinned")
        proof = {"policy": policy, "acceptance": acceptance}
        validate(proof, intent, namespace, clock())
        result[identity] = proof
    return result


def observe(config, proof, intent, namespace, api, moment, *, retired):
    validate(proof, intent, namespace, moment)
    selected = proof["policy"]["ca_configmap"]
    entries = api(config, "get", "inventory")
    if not isinstance(entries, list) or len(entries) > 25600:
        raise ValueError("retained namespace inventory is incomplete")
    matches = []
    for entry in entries:
        resource = entry.get("resource") if isinstance(entry, dict) else None
        value = entry.get("object") if isinstance(entry, dict) else None
        metadata = value.get("metadata") if isinstance(value, dict) else None
        if not isinstance(metadata, dict) or metadata.get("namespace") != namespace["name"]:
            raise ValueError("retained namespace inventory identity differs")
        if resource == "configmaps" and metadata.get("name") == intent["retained"]["ca_configmap"]:
            content = {field: value.get(field, {}) for field in ("data", "binaryData")}
            if (value.get("apiVersion") != "v1" or value.get("kind") != "ConfigMap" or
                    metadata.get("uid") != selected["uid"] or metadata.get("ownerReferences") or
                    measurement_plan.digest(content) != selected["content_sha256"]):
                raise ValueError("retained CA ConfigMap differs from accepted identity or contents")
            matches.append(value)
        elif retired and (resource, metadata.get("name")) not in (
                ("serviceaccounts", "default"), ("configmaps", "kube-root-ca.crt")):
            raise ValueError("retained namespace still contains workloads or unaccepted resources")
    if len(matches) != 1:
        raise ValueError("retained CA ConfigMap is missing or ambiguous")
