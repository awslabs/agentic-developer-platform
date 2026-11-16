"""Only a known, fully metered provider truncation may discard partial output."""

import copy

import pytest

from src.agentauth.task_responses_contract import token_limit_result


def response():
    return {
        "id": "provider-receipt",
        "status": "incomplete",
        "incomplete_details": {"reason": "max_output_tokens"},
        "output": [{"type": "function_call", "arguments": '{"broken":'}],
        "usage": {
            "input_tokens": 30,
            "output_tokens": 64,
            "total_tokens": 94,
            "input_tokens_details": {"cached_tokens": 10, "cache_write_tokens": 20},
            "output_tokens_details": {"reasoning_tokens": 10},
        },
    }


def test_partial_output_is_quarantined_without_modifying_provider_evidence():
    original = response()
    before = copy.deepcopy(original)
    result = token_limit_result(original, requested_max=64)
    assert result["output"] == []
    assert result["status"] == "incomplete"
    assert result["usage"]["output_tokens"] == 64
    assert result["usage"]["input_tokens_details"]["cache_write_tokens"] == 20
    assert original == before


@pytest.mark.parametrize(
    "override",
    [
        {"incomplete_details": None},
        {"incomplete_details": {"reason": "content_filter"}},
        {"incomplete_details": {"reason": "max_output_tokens", "other": "unexpected"}},
        {"error": {"code": "provider_error"}},
        {"output": None},
        {"usage": {"input_tokens": 30, "output_tokens": 63}},
        {"usage": {"input_tokens": 30, "output_tokens": 65}},
        {"usage": {"input_tokens": 30, "output_tokens": 64, "total_tokens": 95}},
        {"usage": {"input_tokens": True, "output_tokens": 64}},
        {"usage": {"input_tokens": 30, "output_tokens": 64, "output_tokens_details": {"reasoning_tokens": 65}}},
        {"usage": {"input_tokens": 30, "output_tokens": 64, "input_tokens_details": {"cached_tokens": 31}}},
    ],
)
def test_unconfirmed_or_inconsistent_incomplete_outcome_stays_terminal(override):
    with pytest.raises(ValueError):
        token_limit_result({**response(), **override}, requested_max=64)


def test_other_status_keeps_existing_completed_contract():
    assert token_limit_result({**response(), "status": "failed"}, requested_max=64) is None
