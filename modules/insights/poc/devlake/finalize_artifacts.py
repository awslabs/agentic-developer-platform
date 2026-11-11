import datetime
import hashlib
import json
import os
import re
import uuid

import finalize
import finalizer_execution
import optional_resource_cleanup
import registry_preservation_source


MAX_ATTEMPTS = 3
DELETE_FAILURE_CODES = {"KmsError", "ImageReferencedByManifestList"}


class DeletionRejected(ValueError):
    def __init__(self, proof):
        super().__init__("ECR rejected deletion of the registered tag; image remains present")
        self.proof = proof


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def registry_inventory(scope, component):
    return finalize.aws(scope[6], "ecr", "list-images", "--region", scope[3], "--registry-id", scope[2],
                        "--repository-name", "devlake-poc/" + component, "--filter", "tagStatus=TAGGED")


def untagged_inventory(scope, component):
    return finalize.aws(scope[6], "ecr", "list-images", "--region", scope[3], "--registry-id", scope[2],
                        "--repository-name", "devlake-poc/" + component, "--filter", "tagStatus=UNTAGGED")


def inspect_image(scope, component, artifact):
    _, _, account, region, _, _, label = scope
    repository = "devlake-poc/" + component
    tag = artifact["tag"]
    fetched = finalize.aws(label, "ecr", "batch-get-image", "--region", region,
                           "--repository-name", repository, "--image-ids", "imageTag=" + tag)
    if fetched["failures"]:
        if (fetched["images"] or fetched["failures"] !=
                [{"imageId": {"imageTag": tag}, "failureCode": "ImageNotFound"}]):
            raise ValueError("ECR image lookup failed for registered tag")
        digest = None
    else:
        if len(fetched["images"]) != 1:
            raise ValueError("ECR image lookup is ambiguous")
        image = fetched["images"][0]
        identity = image["imageId"]
        if (image["registryId"] != account or image["repositoryName"] != repository or
                identity["imageTag"] != tag or identity["imageDigest"] != artifact["digest"]):
            raise ValueError("ECR tag is not the registered artifact")
        digest = identity["imageDigest"]
    listed = finalize.aws(label, "ecr", "list-images", "--region", region,
                          "--repository-name", repository, "--filter", "tagStatus=TAGGED")
    if listed.get("nextToken"):
        raise ValueError("ECR image inventory is incomplete")
    matches = [image["imageDigest"] for image in listed["imageIds"] if image.get("imageTag") == tag]
    if matches != ([] if digest is None else [digest]):
        raise ValueError("independent ECR image readback differs from registered tag")
    return digest


def receipt(scope, component, artifact, outcome):
    return {"pilot_id": scope[0], "component": component, "repository_uri": artifact["repository_uri"],
            "tag": artifact["tag"], "digest": artifact["digest"], "outcome": outcome,
            "verified_at": now().isoformat(), "checks": ["batch-get-image", "list-images"]}


def rejection(scope, component, artifact, response):
    failures = response.get("failures") if isinstance(response, dict) else None
    if (not isinstance(failures, list) or len(failures) != 1 or response.get("imageIds") != [] or
            not isinstance(failures[0], dict) or not isinstance(failures[0].get("failureCode"), str) or
            failures[0]["failureCode"] not in DELETE_FAILURE_CODES or
            failures[0].get("imageId") not in (
                {"imageTag": artifact["tag"]}, {"imageTag": artifact["tag"], "imageDigest": artifact["digest"]})):
        return None
    if inspect_image(scope, component, artifact) != artifact["digest"]:
        raise ValueError("ECR deletion rejection differs from independent image readback")
    return {**receipt(scope, component, artifact, "rejected-present"),
            "failure_code": failures[0]["failureCode"],
            "checks": ["batch-delete-image", "batch-get-image", "list-images"]}


def validate_deletion_failures(pilot, component, artifact, request, moment):
    cleanup = artifact.get("cleanup", {})
    if "deletion_failures" not in cleanup:
        return []
    failures = cleanup["deletion_failures"]
    if (not isinstance(failures, list) or not 1 <= len(failures) <= MAX_ATTEMPTS or
            not isinstance(request, dict) or type(cleanup.get("attempts")) is not int or
            not 1 <= cleanup["attempts"] <= MAX_ATTEMPTS):
        raise ValueError("artifact deletion failure history is invalid")
    expected = {"pilot_id": pilot, "component": component, "repository_uri": artifact["repository_uri"],
                "tag": artifact["tag"], "digest": artifact["digest"], "outcome": "rejected-present",
                "checks": ["batch-delete-image", "batch-get-image", "list-images"]}
    try:
        previous_at = finalize.timestamp(request["at"])
        previous_attempt = 0
        for failure in failures:
            if (not isinstance(failure, dict) or set(failure) != set(expected) | {
                    "failure_code", "attempt", "verified_at"} or
                    any(failure[key] != value for key, value in expected.items()) or
                    not isinstance(failure["failure_code"], str) or failure["failure_code"] not in DELETE_FAILURE_CODES or
                    type(failure["attempt"]) is not int or
                    not previous_attempt < failure["attempt"] <= cleanup["attempts"]):
                raise ValueError("artifact deletion failure differs from registered intent")
            verified = finalize.timestamp(failure["verified_at"])
            if not previous_at <= verified <= moment:
                raise ValueError("artifact deletion failure chronology differs")
            previous_at, previous_attempt = verified, failure["attempt"]
        final = artifact.get("receipt")
        if final is not None and (
                artifact["state"] != "cleaned" or final.get("outcome") != "absent" or
                previous_attempt >= cleanup["attempts"] or
                not previous_at <= finalize.timestamp(final["verified_at"]) <= moment):
            raise ValueError("artifact deletion recovery lacks a later verified cleanup attempt")
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError("artifact deletion failure history is invalid") from error
    return failures


def deletion_recovery(scope, record):
    evidence = {}
    for component, artifact in record["artifacts"].items():
        failures = validate_deletion_failures(scope[0], component, artifact,
                                             record.get("finalization_requested"), now())
        if failures:
            if artifact.get("receipt", {}).get("outcome") != "absent":
                raise ValueError("artifact deletion failure has no verified recovery")
            evidence[component] = {"failures": failures, "receipt": artifact["receipt"],
                                   "attempts": artifact["cleanup"]["attempts"]}
    if not evidence:
        return None
    return {"scope": "registered-artifact-deletion-recovery", "pilot_id": scope[0],
            "account_id": scope[2], "region": scope[3], "recovered_components": sorted(evidence),
            "failure_count": sum(len(item["failures"]) for item in evidence.values()),
            "evidence_sha256": hashlib.sha256(json.dumps(
                evidence, sort_keys=True, separators=(",", ":")).encode()).hexdigest()}


def validate_recovery_measurement(cleanup):
    if "artifact_deletion_recovery" not in cleanup:
        return
    proof = cleanup["artifact_deletion_recovery"]
    if (not isinstance(proof, dict) or set(proof) != {
            "scope", "pilot_id", "account_id", "region", "recovered_components", "failure_count", "evidence_sha256"} or
            proof["scope"] != "registered-artifact-deletion-recovery" or
            any(not isinstance(proof[field], str) or not proof[field] or proof[field] != cleanup.get(field)
                for field in ("pilot_id", "account_id", "region")) or
            proof["recovered_components"] not in (["api"], ["worker"], ["api", "worker"]) or
            type(proof["failure_count"]) is not int or
            not len(proof["recovered_components"]) <= proof["failure_count"] <=
            (MAX_ATTEMPTS - 1) * len(proof["recovered_components"]) or
            not isinstance(proof["evidence_sha256"], str) or
            not re.fullmatch(r"[a-f0-9]{64}", proof["evidence_sha256"]) or
            not isinstance(cleanup.get("states"), dict) or
            any(cleanup["states"].get(component) != "absent" for component in proof["recovered_components"])):
        raise ValueError("artifact deletion recovery measurement is invalid")


def retire(scope, component, artifact):
    digest = inspect_image(scope, component, artifact)
    if artifact["state"] == "held":
        if digest is None:
            raise ValueError("approved held image is missing; no retention receipt")
        return receipt(scope, component, artifact, "retained")
    if digest is not None:
        _, _, _, region, _, _, label = scope
        deleted = finalize.aws(label, "ecr", "batch-delete-image", "--region", region,
                               "--repository-name", "devlake-poc/" + component,
                               "--image-ids", "imageTag=" + artifact["tag"])
        rejected = rejection(scope, component, artifact, deleted)
        if rejected is not None:
            raise DeletionRejected(rejected)
        if (deleted["failures"] or deleted["imageIds"] !=
                [{"imageDigest": artifact["digest"], "imageTag": artifact["tag"]}]):
            raise ValueError("ECR deletion did not acknowledge the registered tag")
    if inspect_image(scope, component, artifact) is not None:
        raise ValueError("ECR still contains the registered tag; no absence receipt")
    return receipt(scope, component, artifact, "absent")


def registered(expected_campaign, expected_expiry=None):
    scope, previous, record = finalize.get_registered("finalizer", allow_expired=True)
    if expected_campaign is not None and (record.get("campaign") != expected_campaign or
                                          record.get("expires_at") != expected_expiry):
        raise ValueError("protected campaign cleanup binding changed")
    return scope, previous, record


def run(mode, action="probe", component=None, expected_campaign=None, expected_expiry=None,
        retire_workloads=None):
    finalize.event_gate(mode)
    if mode == "scheduled" and action != "probe":
        raise ValueError("scheduler can only probe or reconcile protected ledger")
    if action not in ("probe", "abort", "failure", "hold"):
        raise ValueError("unsupported finalizer action")
    scope, previous, record = registered(expected_campaign, expected_expiry)
    execution = finalizer_execution.capture(record["finalizer_revision"], mode)
    if mode == "scheduled" and expected_campaign is None and "campaign" in record:
        raise ValueError("bound campaign requires sealed scheduled cleanup handoff")
    actor = os.environ.get("GITHUB_ACTOR")
    if action != "probe" and (mode != "manual" or actor != record["operator"]):
        raise ValueError("only the registered operator may request abort, failure or hold")
    if action == "hold":
        if record.get("finalization_requested") or component not in record["artifacts"]:
            raise ValueError("hold requires an active registered artifact")
        artifact = record["artifacts"][component]
        if artifact["state"] in ("held", "cleaned"):
            raise ValueError("hold cannot replace an existing disposition")
        if inspect_image(scope, component, artifact) is None:
            raise ValueError("hold requires independently verified image retention")
        artifact["state"] = "held"
        artifact["hold"] = {"operator": actor, "approved_at": now().isoformat()}
        finalize.save(scope, previous, record)
        return

    request = record.get("finalization_requested")
    if request is None:
        expired = finalize.timestamp(record["expires_at"]) <= now()
        if action == "probe" and not expired:
            if finalize.timestamp(record["expires_at"]) > now() + datetime.timedelta(
                    seconds=record["deadline_seconds"]):
                finalize.probe(mode)
            return
        if action == "probe" and mode != "scheduled":
            raise ValueError("manual finalization requires explicit abort or failure")
        reason = "expiry" if action == "probe" else action
        record["finalization_requested"] = {"reason": reason, "at": now().isoformat()}
        if reason == "expiry":
            record["finalization_requested"]["scheduler_delay_seconds"] = max(
                0, int((now() - finalize.timestamp(record["expires_at"])).total_seconds()))
        finalize.save(scope, previous, record)
        request = record["finalization_requested"]
    elif action not in ("probe", request["reason"]):
        raise ValueError("terminal reason cannot be replaced")
    delayed = request.get("scheduler_delay_seconds", 0) > record["poll_seconds"]
    overdue = (now() - finalize.timestamp(request["at"])).total_seconds() > record["deadline_seconds"]
    if ((overdue or (delayed and mode == "manual")) and
            (mode != "manual" or actor != record["operator"])):
        raise ValueError("cleanup deadline or polling bound exceeded; registered operator must resume manually")
    scope, previous, record = registered(expected_campaign, expected_expiry)
    if (registry_preservation_source.KEY not in record and not record.get("finalization_complete") and
            not any(artifact.get("cleanup") or artifact.get("receipt") for artifact in record["artifacts"].values())):
        record[registry_preservation_source.KEY] = registry_preservation_source.capture(scope, record, now(), registry_inventory)
        finalize.save(scope, previous, record)
        scope, previous, record = registered(expected_campaign, expected_expiry)
    optional_receipts = None
    if retire_workloads is not None:
        optional_receipts = retire_workloads()
        scope, previous, record = registered(expected_campaign, expected_expiry)
    if record.get("tool_sources"):
        import tool_sources
        if not tool_sources.complete(record["tool_sources"]):
            tool_sources.finalize_owned()
            scope, previous, record = finalize.get_registered("finalizer", allow_expired=True)
            if not tool_sources.complete(record["tool_sources"]):
                raise ValueError("owned tool cleanup is incomplete")
    if record.get("optional_resources"):
        if optional_receipts is None or expected_campaign is None:
            raise ValueError("optional resource cleanup requires a qualified finalizer before artifact retirement")
        optional_resource_cleanup.validate_receipts(optional_receipts, record["optional_resources"], expected_campaign, now())
        if record.get("optional_cleanup") != optional_receipts:
            if "optional_cleanup" in record:
                raise ValueError("optional resource cleanup receipts cannot be replaced")
            record["optional_cleanup"] = optional_receipts
            finalize.save(scope, previous, record)
            scope, previous, record = registered(expected_campaign, expected_expiry)
            if record.get("optional_cleanup") != optional_receipts:
                raise ValueError("optional resource cleanup receipt publication differs")

    request = record["finalization_requested"]
    if record.get("finalization_complete"):
        if delayed and not request.get("operator_acknowledged_at"):
            if mode == "scheduled":
                raise ValueError("scheduler missed the registered polling bound; operator review required")
            request["operator_acknowledged_at"] = now().isoformat()
            finalize.save(scope, previous, record)
        return

    for selected in record["artifacts"]:
        scope, previous, record = registered(expected_campaign, expected_expiry)
        artifact = record["artifacts"][selected]
        if artifact["state"] == "cleaned" or artifact.get("receipt"):
            continue
        progress = artifact.setdefault("cleanup", {"attempts": 0})
        lease = progress.get("lease")
        if lease and finalize.timestamp(lease["expires_at"]) > now():
            raise ValueError("another finalizer owns the cleanup lease")
        if progress["attempts"] >= MAX_ATTEMPTS:
            raise ValueError("cleanup retry limit reached; operator escalation required")
        progress["attempts"] += 1
        progress["lease"] = {"id": uuid.uuid4().hex,
                             "expires_at": (now() + datetime.timedelta(seconds=record["deadline_seconds"])).isoformat()}
        finalizer_execution.start(progress, execution, now())
        finalize.save(scope, previous, record)
        scope, previous, record = registered(expected_campaign, expected_expiry)
        artifact = record["artifacts"][selected]
        try:
            proof = retire(scope, selected, artifact)
        except (ValueError, KeyError, OSError) as error:
            finalizer_execution.finish(artifact["cleanup"], execution, "error", now())
            if isinstance(error, DeletionRejected):
                artifact["cleanup"].setdefault("deletion_failures", []).append({
                    **error.proof, "attempt": artifact["cleanup"]["attempts"]})
            artifact["cleanup"]["lease"] = None
            artifact["cleanup"]["last_error"] = "artifact readback or cleanup failed"
            finalize.save(scope, previous, record)
            raise
        artifact["receipt"] = proof
        finalizer_execution.finish(artifact["cleanup"], execution, proof["outcome"], now())
        artifact["cleanup"]["lease"] = None
        if proof["outcome"] == "absent":
            artifact["state"] = "cleaned"
        finalize.save(scope, previous, record)

    scope, previous, record = registered(expected_campaign, expected_expiry)
    if all(artifact.get("receipt", {}).get("outcome") in ("absent", "retained")
           for artifact in record["artifacts"].values()):
        record["finalization_complete"] = {"at": now().isoformat(),
                                           "remaining_cost": "held artifacts require operator review" if any(
                                               artifact["state"] == "held" for artifact in record["artifacts"].values())
                                           else "registered tags absent; registry layer retention unverified"}
        if any(receipt["outcome"] == "retained" for receipt in record.get("optional_cleanup", [])):
            record["finalization_complete"]["remaining_cost"] += "; optional namespace retained; shared database cost unverified"
        finalize.save(scope, previous, record)
    if mode == "scheduled" and delayed and not request.get("operator_acknowledged_at"):
        raise ValueError("scheduler missed the registered polling bound; operator review required")
