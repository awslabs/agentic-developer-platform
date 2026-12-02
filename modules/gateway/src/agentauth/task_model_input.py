"""Explicit v4 logical model-input contract; physical IPC stays 64 KiB.

The quota covers the complete request, including all authenticated tool history.
It does not authorize truncation, provider retries, or additional spend.
"""

from __future__ import annotations

import copy
import hashlib
import json

from src.agentauth.task_responses_tools_contract import TASK_RESPONSES_TOOLS_PROBE_BODY, TaskToolsResponsesRequest

TASK_MODEL_INPUT_REVISION = "task-codex-sdk-serial-tools-v4"
TASK_MODEL_INPUT_MAX_BYTES = 1048576
TASK_MODEL_INPUT_CHUNK_BYTES = 32768
TASK_MODEL_INPUT_HTTP_BYTES = TASK_MODEL_INPUT_MAX_BYTES + 4096
TASK_MODEL_INPUT_POLICY = {"version": 1, "max_request_bytes": TASK_MODEL_INPUT_MAX_BYTES, "chunk_bytes": TASK_MODEL_INPUT_CHUNK_BYTES}
# Distinct provider evidence is required: exercise more than one IPC frame and
# serial tool declarations, without asking the model to echo the evidence.
TASK_MODEL_INPUT_PROBE_BODY = copy.deepcopy(TASK_RESPONSES_TOOLS_PROBE_BODY)
TASK_MODEL_INPUT_PROBE_BODY["input"] = [
    {
        "role": "user",
        "content": [
            {"type": "input_text", "text": "Transport qualification evidence. " + "x" * 24000},
            {"type": "input_text", "text": "y" * 24000},
            {"type": "input_text", "text": "z" * 24000 + " Call task_probe with value OK."},
        ],
    }
]
TASK_MODEL_INPUT_REQUEST_SHAPE = hashlib.sha256(json.dumps(TASK_MODEL_INPUT_PROBE_BODY, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def require_context_capacity(model_id, request):
    """Refuse before claim when the complete input lacks a published context fit.

    maxContextBytes in historical persona snapshots is a legacy declaration,
    not an enforced runtime limit. V4 instead enforces its frozen logical-byte
    quota AND this provider context gate. Opaque reasoning is never discarded.
    """
    from pricing_policy import canonical_billing_model_id, load_snapshot
    from pricing_policy.policy import model_rate_candidates
    from src.budget.pricing_v2_reader import cached_rate_state
    from src.orchestration.responses_quotes import _published_context_ceiling, _request_input_estimate
    from src.tasks.store import TaskStoreError

    snapshot = load_snapshot()
    billing_model = canonical_billing_model_id(model_id)
    rows = model_rate_candidates(snapshot.rates + cached_rate_state().rows, billing_model)
    ceiling = _published_context_ceiling(snapshot.models.get(billing_model, {}), rows)
    # One token per byte plus provider-framing allowance is intentionally
    # conservative; this is a fit gate, not a pricing/tokenizer substitution.
    if ceiling is None or _request_input_estimate(request) + request["max_output_tokens"] > ceiling:
        raise TaskStoreError("model input exceeds published provider context bound")


class TaskBoardResponsesRequest(TaskToolsResponsesRequest):
    """V4 retains complete serial history under a distinct item and byte quota."""

    MAX_INPUT_ITEMS = 256
