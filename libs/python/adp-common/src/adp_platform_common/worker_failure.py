"""Bounded worker diagnostics shared by spool readers and the gateway.

These are diagnostic hints, never permission to retry or evidence of delivery.
Legacy category/exit receipts remain valid during a gateway-first rollout.
"""

FAILURE_CATEGORIES = frozenset(
    {
        "unknown",
        "cancelled",
        "deadline",
        "signal",
        "policy",
        "provider_refusal",
        "authentication",
        "transport",
        "stale_head",
        "git_validation",
        "inspection",
        "contract",
    }
)

MODEL_FAILURE_CATEGORIES = {
    "accounting_unavailable": "transport",
    "provider_throttled": "transport",
    "provider_unavailable": "transport",
    "model_stream_interrupted": "transport",
    "worker_identity_refused": "authentication",
    "native_registry_unavailable": "contract",
    "policy_refused": "policy",
    "budget_exceeded": "policy",
}


def valid_failure(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    if (
        not isinstance(value.get("category"), str)
        or value["category"] not in FAILURE_CATEGORIES
        or type(value.get("exit_code")) is not int
        or not -255 <= value["exit_code"] <= 255
    ):
        return False
    if set(value) == {"category", "exit_code"}:
        return True
    return (
        set(value) == {"category", "exit_code", "version", "code", "stage"}
        and type(value.get("version")) is int
        and value["version"] == 2
        and value.get("stage") == "model_request"
        and isinstance(value.get("code"), str)
        and MODEL_FAILURE_CATEGORIES.get(value["code"]) == value["category"]
    )
