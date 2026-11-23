"""Verify one original AWS Messages completion or refusal for stopped-Task accounting.

This never resumes a Task or exposes signed reasoning as a result. The shared
reconciler retains its stopped-work, exact-snapshot and positive-settlement gates.
"""

from datetime import datetime, timedelta

from pricing_policy import canonical_billing_model_id
from pricing_policy.policy import normalize_usage, verify_pricing_decision
from src.agentauth.task_model import messages_response_content
from src.agentauth.task_model_binding import TASK_REQUEST_SHAPE
from src.agentauth.task_runtime_routes import ModelMessage
from src.tasks.records import payload_digest
from src.tasks.store import TaskStoreError

CONTRACT = "task-logged-messages-recovery/v1"


def validate_logged_messages(operation, grant, event, request, *, account, region):
    model = operation["model_id"]
    controls = {"model": model, "stream": False, "anthropic_version": "bedrock-2023-05-31"}
    binding = grant["model_binding"]
    if (
        event.get("accountId") != account
        or event.get("region") != region
        or event.get("operation") != "InvokeModel"
        or event.get("modelId") != f"arn:aws:bedrock:{region}:{account}:inference-profile/{model}"
        or not event.get("requestId")
        or binding.get("transport") != "anthropic_messages"
        or binding.get("request_shape_version") != TASK_REQUEST_SHAPE
        or binding.get("model_id") != model
        or any(request.get(k) != v for k, v in controls.items())
    ):
        raise ValueError("Logged Messages identity or request controls differ")
    claimed = datetime.fromisoformat(operation["claimed_at"].replace("Z", "+00:00"))
    logged = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
    if not claimed <= logged <= claimed + timedelta(seconds=120) or claimed.date() != logged.date():
        raise ValueError("Logged invocation is outside the original request accounting window")
    native = {k: v for k, v in request.items() if k not in controls}
    if (
        set(native) - {"messages", "max_tokens", "system"}
        or type(native.get("max_tokens")) is not int
        or not 1 <= native["max_tokens"] <= 10000
        or not isinstance(native.get("messages"), list)
        or not 1 <= len(native["messages"]) <= 32
        or ("system" in native and (not isinstance(native["system"], str) or len(native["system"]) > 16000))
        or payload_digest(native) != operation["request_digest"]
    ):
        raise ValueError("Logged text request differs from the committed operation")
    for message in native["messages"]:
        ModelMessage.model_validate(message)
    response = event["output"]["outputBodyJson"]
    try:
        # This historical accounting-only contract never continues a Task.
        # Keep its text-only proof stable while live conversations retain state.
        content = [block for block in messages_response_content(response, native) if block["type"] == "text"]
    except TaskStoreError as error:
        raise ValueError("Logged Messages response has unsupported content") from error
    usage = response.get("usage", {})
    refusal = response.get("stop_reason") == "refusal" and response.get("content") == [] and usage.get("output_tokens") == 0
    complete_text = (
        response.get("stop_reason") == "end_turn"
        and bool(content)
        and any(b.get("type") == "thinking" for b in response["content"])
        and type(usage.get("output_tokens")) is int
        and usage["output_tokens"] > 0
    )
    if (
        response.get("model") != canonical_billing_model_id(model).removeprefix("anthropic.")
        or not (refusal or complete_text)
        or any(type(usage.get(k)) is not int or usage[k] < 0 for k in ("input_tokens", "output_tokens"))
        or usage["output_tokens"] > native["max_tokens"]
        or event["output"].get("outputTokenCount") != usage["output_tokens"]
        or event["input"].get("inputTokenCount") != usage["input_tokens"]
        or event["input"].get("cacheReadInputTokenCount", 0) != usage.get("cache_read_input_tokens", 0)
        or event["input"].get("cacheWriteInputTokenCount", 0) != usage.get("cache_creation_input_tokens", 0)
    ):
        raise ValueError("Only a complete, metered signed-reasoning text response or explicit empty refusal is recoverable")
    return {
        "contract": CONTRACT,
        "account": account,
        "region": region,
        "provider_request_id": event["requestId"],
        "model_id": model,
        "forwarded_model_id": model,
        "served_service_tier_raw": usage.get("service_tier"),
        "request_digest": operation["request_digest"],
        "max_output_tokens": native["max_tokens"],
        # Keep the AWS log's historical accounting time, never recovery wall time.
        "completed_at": event["timestamp"],
        "completion_time_basis": "aws_invocation_log_timestamp",
        "provider_log_sha256": payload_digest(event),
        "provider_response_sha256": payload_digest(response),
        "response": {"content": content, "stop_reason": response["stop_reason"], "usage": usage},
    }


def confirmed_messages(operation, proof, decision):
    result = proof["response"]
    refusal = result.get("stop_reason") == "refusal" and result.get("content") == [] and result.get("usage", {}).get("output_tokens") == 0
    if (
        proof.get("contract") != CONTRACT
        or proof.get("request_digest") != operation["request_digest"]
        or proof.get("model_id") != operation["model_id"]
        or not (refusal or result.get("stop_reason") == "end_turn" and bool(result.get("content")))
        or messages_response_content(result, {}) != result["content"]
        or any(b["type"] != "text" for b in result["content"])
    ):
        raise ValueError("Trusted Messages response is not bound to this operation")
    amount = verify_pricing_decision(decision, request_id=operation["turn_id"], org_id=operation["scope"]["tenant"])
    routing = decision["routing"]
    if (
        decision["decision_version"] != 2
        or decision["confidence"] != "verified"
        or amount <= 0
        or normalize_usage(result["usage"], api_format="anthropic").to_dict(include_write_durations=True) != decision["usage"]
        or routing.get("original_model_id") != operation["model_id"]
        or routing.get("billing_model_id") != canonical_billing_model_id(operation["model_id"])
        or routing.get("forwarded_model_id") != proof["forwarded_model_id"]
        or routing.get("endpoint_region") != proof["region"]
        or routing.get("served_service_tier_raw") != proof["served_service_tier_raw"]
    ):
        raise ValueError("Verified Messages price differs from original usage and routing")
    return {
        **{k: v for k, v in operation.items() if k != "error_code"},
        "operation_status": "confirmed",
        "handoff": "confirmed",
        "reservation_status": "reserved",
        "completed_at": proof["completed_at"],
        "provider_request_id": proof["provider_request_id"],
        "content": result["content"],
        "stop_reason": result["stop_reason"],
        "usage": {"input_tokens": result["usage"]["input_tokens"], "output_tokens": result["usage"]["output_tokens"], "estimated_usd": float(amount)},
        "pricing_decision": decision,
        "provider_response_sha256": proof["provider_response_sha256"],
    }, amount
