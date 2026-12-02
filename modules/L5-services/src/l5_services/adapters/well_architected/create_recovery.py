"""Request-bound evidence for an explicitly rejected original Profile create."""

import hashlib
import json
import re
from datetime import datetime

from l5_services.adapters.well_architected.binding import created_profile_name


class ProfileCreateRejected(Exception):
    """Only the initial Create call can supply this allowlisted provider proof."""

    def __init__(self, proof):
        super().__init__("The provider rejected the original Profile create")
        self.proof = proof


def create_request(selection, operation_id):
    fingerprint = selection.scope_fingerprint()
    return {
        "name": created_profile_name(fingerprint, operation_id),
        "pillars": list(selection.pillars),
        "executionRoleArn": selection.execution_role_arn,
        "aggregationConfiguration": [],
        "clientToken": hashlib.sha256(f"{fingerprint}:{operation_id}".encode()).hexdigest(),
        "tags": [{"key": "adp:scope", "value": fingerprint}],
    }


def request_digest(request):
    return hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def rejection_binding(intent, selection):
    request = create_request(selection, intent.operation_id)
    return {
        "operation_id": intent.operation_id,
        "intent_hash": intent.intent_hash,
        "request_sha256": request_digest(request),
        "profile_arn": f"arn:aws:wellarchitected:{selection.region}:{selection.account_id}:agent-profile/{request['name']}",
        "provider_identity": {"account_id": selection.account_id, "region": selection.region,
                              "role_arn": selection.broker_role_arn},
    }


def initial_rejection(error, request):
    """A later denied read or a retried/ambiguous call cannot prove rejection."""
    from botocore.exceptions import ClientError

    if not isinstance(error, ClientError) or error.operation_name != "CreateAgentProfile":
        return None
    metadata = error.response.get("ResponseMetadata") or {}
    code = (error.response.get("Error") or {}).get("Code")
    request_id = metadata.get("RequestId")
    if (code not in {"AccessDenied", "AccessDeniedException"}
            or metadata.get("HTTPStatusCode") != 403
            or type(metadata.get("RetryAttempts")) is not int or metadata["RetryAttempts"] != 0
            or not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,255}", request_id)):
        return None
    return {"source": "initial_sdk_response", "provider_request_id": request_id,
            "error_code": code, "http_status": 403, "sdk_retry_attempts": 0,
            "request_sha256": request_digest(request)}


def validate_rejection(receipt, expected):
    if (not isinstance(receipt, dict) or set(receipt) != {"binding", "proof"}
            or receipt["binding"] != expected or not isinstance(receipt["proof"], dict)):
        raise ValueError("Profile create rejection does not match the original request")
    proof = receipt["proof"]
    if (not isinstance(proof.get("provider_request_id"), str)
            or not re.fullmatch(r"[A-Za-z0-9-]{1,255}", proof["provider_request_id"])
            or proof.get("error_code") not in {"AccessDenied", "AccessDeniedException"}):
        raise ValueError("Profile create rejection lacks provider identity")
    if proof.get("source") == "initial_sdk_response":
        if (set(proof) != {"source", "provider_request_id", "error_code", "http_status", "sdk_retry_attempts", "request_sha256"}
                or proof["http_status"] != 403 or type(proof["sdk_retry_attempts"]) is not int
                or proof["sdk_retry_attempts"] != 0 or proof["request_sha256"] != expected["request_sha256"]):
            raise ValueError("Profile create rejection was not an initial SDK response")
    elif proof.get("source") == "independent_cloudtrail_read":
        if (set(proof) != {"source", "provider_request_id", "error_code", "event_id", "event_sha256", "event_time", "observed_at"}
                or not isinstance(proof["event_id"], str) or not re.fullmatch(r"[A-Za-z0-9-]{1,255}", proof["event_id"])
                or not isinstance(proof["event_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", proof["event_sha256"])):
            raise ValueError("Profile create rejection lacks independent audit identity")
        for field in ("event_time", "observed_at"):
            if not isinstance(proof[field], str) or datetime.fromisoformat(proof[field]).tzinfo is None:
                raise ValueError("Profile create rejection lacks a qualified audit time")
    else:
        raise ValueError("Profile create rejection source is unsupported")
    return receipt


def recovery_history(value):
    if value is None:
        return []
    if (not isinstance(value, dict) or set(value) != {"kind", "rejections"}
            or value["kind"] != "well_architected_profile_create_recovery"
            or not isinstance(value["rejections"], list) or len(value["rejections"]) > 4):
        raise ValueError("Profile create recovery history is invalid")
    return value["rejections"]
