"""Bounded diagnostic categories; provider text never becomes retained output."""

import re
from hashlib import sha256


SCHEMA = "transform-provider-stop/v1"
CATEGORIES = {"authentication", "access_denied", "network", "timeout", "request_validation", "unknown"}


def provider_stop(event, frame, *, session_observed):
    kind = event["type"]
    category = "input_required" if kind == "input_required" else "unknown"
    # These are diagnostic hints, never authority to retry, grant access, or
    # claim that a native operation failed. The pinned CLI wraps dry-run errors
    # in "Authentication failed", so prefer a specific underlying cause.
    message = event.get("message")
    if kind == "error" and isinstance(message, str):
        message = message.casefold()
        markers = (
            ("access_denied", ("accessdenied", "access denied", "not authorized", "forbidden")),
            ("timeout", ("timeout", "timed out", "etimedout")),
            ("network", ("enotfound", "eai_again", "getaddrinfo", "econnrefused", "econnreset",
                         "network is unreachable", "network error", "fetch failed", "dns")),
            ("request_validation", ("validationexception", "validationerror", "invalid request",
                                    "invalid parameter", "badrequestexception", "bad request")),
            ("authentication", ("authentication failed", "invalidclienttokenid", "unrecognizedclient",
                                "expiredtoken", "invalidsignature", "signaturedoesnotmatch",
                                "unable to locate credentials", "credentialsprovidererror")),
        )
        for selected, words in markers:
            if any(word in message for word in words):
                category = selected
                break
    return {"schema": SCHEMA, "event_type": kind, "category": category,
            "session_observed": session_observed, "frame_sha256": sha256(frame).hexdigest()}


def validate_provider_stop(value):
    if (not isinstance(value, dict) or set(value) != {
            "schema", "event_type", "category", "session_observed", "frame_sha256"}
            or value["schema"] != SCHEMA or value["event_type"] not in {"error", "input_required"}
            or type(value["session_observed"]) is not bool
            or not isinstance(value["category"], str)
            or value["category"] not in (CATEGORIES if value["event_type"] == "error" else {"input_required"})
            or not isinstance(value["frame_sha256"], str)
            or re.fullmatch(r"[a-f0-9]{64}", value["frame_sha256"]) is None):
        raise ValueError("Transform provider stop diagnostic is invalid")
    return value
