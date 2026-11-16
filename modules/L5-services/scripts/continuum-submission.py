"""Retain native outcomes and require explicit review to replace rejected tokens."""

from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re

DENIED = {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation"}
# The source driver before request journaling used this exact deterministic body.
LEGACY_DRIVER_SHA256 = (
    "f1592e903624f06fb0d6ea640b9b75e1c13c1840864daebf9ea459ca5e26ae24"
)


def digest(value):
    return sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def request_for(selected, name, role):
    return {
        "name": name,
        "clientToken": sha256(
            (name + role + selected["source_bucket"]).encode()
        ).hexdigest(),
        "providerConfiguration": {
            "s3": {
                "bucket": selected["source_bucket"],
                "roleArn": role,
                "externalId": selected["external_id"],
            }
        },
    }


def binding(config, request):
    return {
        "configuration_sha256": digest(config),
        "request_sha256": digest(request),
        "client_token": request["clientToken"],
    }


def native_error(error):
    response = getattr(error, "response", {})
    metadata = response.get("ResponseMetadata") or {}
    return {
        "code": (response.get("Error") or {}).get("Code"),
        "http_status": metadata.get("HTTPStatusCode"),
        "request_id": metadata.get("RequestId"),
    }


def definitive_rejection(error):
    return (
        error.get("code") in DENIED
        and error.get("http_status") == 403
        and bool(error.get("request_id"))
    )


def retained_request(config, request, previous):
    """Keep the latest token without permitting a changed provider configuration."""
    prior_binding = (previous or {}).get("binding")
    if not prior_binding:
        return request
    selected = {**request, "clientToken": prior_binding.get("client_token")}
    if not selected["clientToken"] or binding(config, selected) != prior_binding:
        raise ValueError(
            "Retained integration request differs from the selected configuration"
        )
    return selected


def retained_evidence(directory, name, expected_digest):
    if not isinstance(name, str) or not name or Path(name).name != name:
        raise ValueError(
            "Recovery evidence must name a retained file beside the review"
        )
    raw = (directory / name).read_bytes()
    if sha256(raw).hexdigest() != expected_digest:
        raise ValueError("Retained recovery evidence bytes differ from the review")
    return json.loads(raw)


def reviewed_new_attempt(config, request, receipt, evidence_path, *, preview=False):
    """Return a reviewed new request without changing the journal or calling AWS."""
    evidence_path = Path(evidence_path)
    raw = evidence_path.read_bytes()
    evidence = json.loads(raw)
    previous = receipt.get("integration_submission") or {}
    rejection = previous.get("rejection") or {}
    # A fresh token is available only after a native response proves rejection.
    # Legacy unknown/CloudTrail reconstruction must be reconciled separately.
    if previous.get("status") != "rejected" or not definitive_rejection(rejection):
        raise ValueError(
            "A new attempt requires a definitive native rejection; uncertain submissions remain blocked"
        )
    attempts = previous.get("attempts") or []
    if (
        not attempts
        or attempts[-1].get("status") != "rejected"
        or attempts[-1].get("error")
        != {key: rejection.get(key) for key in ("code", "http_status", "request_id")}
    ):
        raise ValueError(
            "The latest recorded send must match the definitive native rejection"
        )
    original_request = retained_request(config, request, previous)
    if previous.get("name") != request["name"] or previous.get("binding") != binding(
        config, original_request
    ):
        raise ValueError("Rejected integration name differs from the selected request")
    review = evidence.get("coordinator_review") or {}
    allowed_states = {"reviewed_by_coordinator"}
    if preview:
        allowed_states.add("prepared_for_coordinator_review")
    reviewed = evidence.get("state") == "reviewed_by_coordinator"
    if (
        evidence.get("schema_version") != 1
        or evidence.get("operation") != "CreateIntegration"
        or evidence.get("state") not in allowed_states
        or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]{7,127}", evidence.get("attempt_id", "")
        )
        or evidence.get("configuration_sha256") != digest(config)
        or evidence.get("prior_submission_sha256") != digest(previous)
        or receipt.get("configuration_sha256") != digest(config)
        or receipt.get("result") not in {"planned", "applied"}
        or receipt.get("changes") != []
        or not re.fullmatch(r"[a-f0-9]{64}", evidence.get("source_plan_sha256", ""))
        or receipt.get("plan_sha256") != evidence.get("source_plan_sha256")
        or (
            reviewed
            and not all(
                review.get(field)
                for field in ("coordinator", "reviewed_at", "authorization")
            )
        )
    ):
        raise ValueError(
            "New-attempt review must bind the exact rejected submission, configuration and saved no-op source plan"
        )
    directory = evidence_path.parent
    retained = retained_evidence(
        directory,
        evidence.get("retained_receipt_file"),
        evidence.get("retained_receipt_sha256"),
    )
    correction = retained_evidence(
        directory,
        evidence.get("correction_evidence_file"),
        evidence.get("correction_evidence_sha256"),
    )
    if (
        retained.get("result") != "applied"
        or retained.get("configuration_sha256") != digest(config)
        or retained.get("integration_submission") != previous
        or retained.get("outputs", {}).get("integration_name", {}).get("value")
        != request["name"]
        or retained.get("outputs", {}).get("integration_role_arn", {}).get("value")
        != request["providerConfiguration"]["s3"]["roleArn"]
        or correction.get("configuration_sha256") != digest(config)
        or correction.get("retained_rejection") != previous
        or correction.get("target")
        != {
            "account_id": config["account_id"],
            "region": config["region"],
            "integration_name": request["name"],
        }
        or not correction.get("reason")
        or not re.fullmatch(
            r"[a-f0-9]{64}", correction.get("correction_plan_sha256", "")
        )
    ):
        raise ValueError(
            "Retained rejection and reviewed correction must match the selected native request"
        )
    token_material = {
        "purpose": "adp-continuum-reviewed-new-attempt-v1",
        "attempt_id": evidence["attempt_id"],
        "configuration_sha256": digest(config),
        "prior_submission_sha256": digest(previous),
        "source_plan_sha256": receipt["plan_sha256"],
        "correction_evidence_sha256": evidence["correction_evidence_sha256"],
    }
    selected_request = {**original_request, "clientToken": digest(token_material)}
    current = previous
    while current:
        if (
            current.get("attempt_id") == evidence["attempt_id"]
            or (current.get("binding") or {}).get("client_token")
            == selected_request["clientToken"]
        ):
            raise ValueError(
                "New attempt must use a distinct attempt ID and client token"
            )
        current = current.get("prior_submission")
    selected_binding = binding(config, selected_request)
    if (reviewed or evidence.get("client_token") is not None) and evidence.get(
        "client_token"
    ) != selected_binding["client_token"]:
        raise ValueError("Reviewed new-attempt token differs from the calculated token")
    if (reviewed or evidence.get("request_sha256") is not None) and evidence.get(
        "request_sha256"
    ) != selected_binding["request_sha256"]:
        raise ValueError(
            "Reviewed new-attempt request digest differs from the calculated request"
        )
    continuation = {
        **token_material,
        "reviewed_evidence_sha256": sha256(raw).hexdigest(),
        "retained_receipt_sha256": evidence["retained_receipt_sha256"],
        "prior_binding": previous["binding"],
        "coordinator_review": review,
    }
    return selected_request, continuation


def preview_new_attempt(config, receipt, evidence_path, *, require_review=False):
    """Produce safe review metadata; provider details and external ID stay private."""
    evidence_path = Path(evidence_path)
    evidence = json.loads(evidence_path.read_text())
    retained = retained_evidence(
        evidence_path.parent,
        evidence.get("retained_receipt_file"),
        evidence.get("retained_receipt_sha256"),
    )
    outputs = retained.get("outputs") or {}
    request = request_for(
        config["selection"],
        outputs["integration_name"]["value"],
        outputs["integration_role_arn"]["value"],
    )
    selected, continuation = reviewed_new_attempt(
        config, request, receipt, evidence_path, preview=not require_review
    )
    return {
        "attempt_id": continuation["attempt_id"],
        **binding(config, selected),
        "prior_binding": continuation["prior_binding"],
        "source_plan_sha256": receipt["plan_sha256"],
        "correction_evidence_sha256": continuation["correction_evidence_sha256"],
    }


def submit(
    provider,
    config,
    request,
    receipt,
    save,
    *,
    new_attempt_evidence=None,
    inventory=None,
):
    """Called only after complete native inventory contains no matching name."""
    previous = receipt.get("integration_submission")
    continuation = None
    if new_attempt_evidence is not None:
        if inventory != []:
            raise ValueError(
                "A new attempt requires freshly read complete empty native inventory"
            )
        request, continuation = reviewed_new_attempt(
            config, request, receipt, new_attempt_evidence
        )
    selected_binding = binding(config, request)
    if previous and continuation is None:
        rejection = previous.get("rejection") or {}
        known_denial = definitive_rejection(rejection) or (
            rejection.get("source") == "reviewed_cloudtrail"
            and rejection.get("code") in DENIED
            and rejection.get("request_id")
            and rejection.get("event_id")
            and rejection.get("reviewed_evidence_sha256")
        )
        if (
            previous.get("status") != "rejected"
            or previous.get("binding") != selected_binding
            or not known_denial
        ):
            raise ValueError(
                "Previous integration submission is uncertain or differs; reconcile retained evidence before another mutation"
            )
    attempts = [] if continuation else list((previous or {}).get("attempts") or [])
    attempt_id = (
        continuation["attempt_id"]
        if continuation
        else (previous or {}).get("attempt_id", "initial")
    )
    attempt = {
        "submitted_at": datetime.now(timezone.utc).isoformat(),
        "status": "unknown",
        "attempt_id": attempt_id,
        "binding": selected_binding,
    }
    attempts.append(attempt)
    submission = {
        "name": request["name"],
        "status": "unknown",
        "attempt_id": attempt_id,
        "binding": selected_binding,
        "attempts": attempts,
    }
    if previous and previous.get("rejection"):
        submission["prior_rejection"] = previous["rejection"]
    if continuation:
        submission.update(
            continuation=continuation, prior_submission=deepcopy(previous)
        )
    elif previous:
        for field in ("continuation", "prior_submission"):
            if field in previous:
                submission[field] = deepcopy(previous[field])
    receipt["integration_submission"] = submission
    save(receipt)  # An interrupted send remains uncertain and cannot be replayed.
    try:
        response = provider.create_integration(**request)
    except Exception as error:
        observation = native_error(error)
        attempt["error"] = observation
        if definitive_rejection(observation):
            attempt["status"] = submission["status"] = "rejected"
            submission["rejection"] = {"source": "native_response", **observation}
        save(receipt)
        raise
    submission["integration_id"] = response["integrationId"]
    attempt["status"] = submission["status"] = "accepted"
    save(receipt)
    return response["integrationId"]


def reviewed_rejection(config, request, previous, evidence_path, cloudtrail):
    """Import an explicitly reviewed legacy rejection without rewriting originals.

    Legacy CloudTrail can omit request parameters. In that case an operator must
    explicitly review the retained original plan/config/driver correlation. The
    AWS event is re-read by event ID, and any changed request remains ineligible.
    """
    evidence_path = Path(evidence_path)
    evidence = json.loads(evidence_path.read_text())
    directory = evidence_path.parent
    initial_path = directory / "initial-receipt.json"
    initial = json.loads(initial_path.read_text())
    plan = directory / "initial-sources.tfplan"
    selected_binding = binding(config, request)
    review = evidence.get("coordinator_review") or {}
    expected_original = {"name": request["name"], "status": "unknown"}
    if (
        evidence.get("schema_version") != 1
        or evidence.get("state") != "reviewed_by_coordinator"
        or evidence.get("operation") != "CreateIntegration"
        or evidence.get("source_driver_sha256") != LEGACY_DRIVER_SHA256
        or not all(
            review.get(field)
            for field in ("coordinator", "reviewed_at", "authorization")
        )
        or not evidence.get("correlation_basis")
        or not evidence.get("limitation")
        or evidence.get("request") != request
        or evidence.get("request_sha256") != selected_binding["request_sha256"]
        or evidence.get("initial_config_sha256")
        != selected_binding["configuration_sha256"]
        or initial.get("configuration_sha256")
        != selected_binding["configuration_sha256"]
        or initial.get("result") != "applied"
        or initial.get("integration_submission") != expected_original
        or evidence.get("original_submission") != expected_original
        or previous != expected_original
        or initial.get("plan_sha256") != evidence.get("initial_plan_sha256")
        or sha256(plan.read_bytes()).hexdigest() != initial.get("plan_sha256")
        or initial.get("outputs", {}).get("integration_name", {}).get("value")
        != request["name"]
        or initial.get("outputs", {}).get("integration_role_arn", {}).get("value")
        != request["providerConfiguration"]["s3"]["roleArn"]
    ):
        raise ValueError(
            "Reviewed rejection does not match the exact retained original configuration, plan, driver and request"
        )
    event_name = evidence.get("cloudtrail_event_file", "")
    if not event_name or Path(event_name).name != event_name:
        raise ValueError(
            "Select the retained CloudTrail event file beside the reviewed evidence"
        )
    events = json.loads((directory / event_name).read_text())
    matches = [
        item
        for item in events
        if item.get("requestID") == evidence.get("cloudtrail_request_id")
    ]
    if len(matches) != 1:
        raise ValueError(
            "Reviewed rejection must identify exactly one retained CloudTrail event"
        )
    event = matches[0]
    identity = event.get("userIdentity") or {}
    original_role = (
        identity.get("sessionContext", {}).get("sessionIssuer", {}).get("arn")
    )
    if (
        event.get("eventSource") != "continuum.amazonaws.com"
        or event.get("eventName") != "CreateIntegration"
        or event.get("awsRegion") != config["region"]
        or event.get("recipientAccountId") != config["account_id"]
        or identity.get("accountId") != config["account_id"]
        or original_role != config["role_arn"]
        or event.get("errorCode") not in DENIED
        or event.get("responseElements") is not None
        or event.get("eventTime") != evidence.get("cloudtrail_event_time")
        or not event.get("requestID")
        or not event.get("eventID")
        or event.get("requestParameters") not in (None, request)
    ):
        raise ValueError(
            "Reviewed CloudTrail event does not prove the selected operator's native rejection"
        )
    live = cloudtrail.lookup_events(
        LookupAttributes=[
            {"AttributeKey": "EventId", "AttributeValue": event["eventID"]}
        ]
    )
    live_events = [
        json.loads(item["CloudTrailEvent"]) for item in live.get("Events", [])
    ]
    if len(live_events) != 1 or live_events[0] != event or live.get("NextToken"):
        raise ValueError(
            "Retained native rejection differs from current CloudTrail evidence"
        )
    return {
        "name": request["name"],
        "status": "rejected",
        "binding": selected_binding,
        "rejection": {
            "source": "reviewed_cloudtrail",
            "code": event["errorCode"],
            "request_id": event["requestID"],
            "event_id": event["eventID"],
            "event_time": event["eventTime"],
            "reviewed_evidence_sha256": sha256(evidence_path.read_bytes()).hexdigest(),
            "original_receipt_sha256": sha256(initial_path.read_bytes()).hexdigest(),
            "event_sha256": digest(event),
            "request_reconstructed": event.get("requestParameters") is None,
            "correlation_basis": evidence["correlation_basis"],
            "limitation": evidence["limitation"],
            "coordinator_review": review,
        },
    }


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Preview a reviewed Continuum attempt; no AWS calls or writes"
    )
    parser.add_argument("action", choices=["preview-new-attempt"])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--receipt-dir", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    arguments = parser.parse_args()
    selected_config = json.loads(arguments.config.read_text())
    selected_receipt = json.loads((arguments.receipt_dir / "receipt.json").read_text())
    if sha256(
        (arguments.receipt_dir / "sources.tfplan").read_bytes()
    ).hexdigest() != selected_receipt.get("plan_sha256"):
        raise SystemExit("Saved source plan bytes differ from the receipt")
    print(
        json.dumps(
            preview_new_attempt(selected_config, selected_receipt, arguments.evidence),
            indent=2,
        )
    )
