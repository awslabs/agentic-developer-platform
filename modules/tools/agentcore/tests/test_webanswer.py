"""Web Answer contracts observed through live MCP: filters, links and error layers."""

import pytest
from adp_tools.answer_input import AnswerInput
from pydantic import ValidationError

from agentcore_tools.webanswer import answer
from agentcore_tools.websearch import GatewayToolError

CONFIG = {"ADP_WEBSEARCH_GATEWAY_URL": "https://search.gateway.bedrock-agentcore.us-east-1.amazonaws.com/mcp",
          "ADP_WEBSEARCH_REGION": "us-east-1", "ADP_WEBANSWER_TARGET": "answer",
          "ADP_WEBANSWER_CONNECTOR_VERSION": "1.1.0"}
SCHEMA = {"type": "object", "properties": {
    "query": {"type": "string"}, "filters": {"type": "object"}, "userLocation": {"type": "object"}}}
MARKDOWN = "First [[1](https://docs.example.org/a)]. Second [[2](https://docs.example.org/b)]."
RESULT = {"isError": False, "content": [{"type": "text", "text": MARKDOWN}],
          "structuredContent": {"answer": [{"text": MARKDOWN, "citations": [
              {"url": "https://docs.example.org/a"}, {"url": "https://docs.example.org/a"},
              {"url": "https://docs.example.org/b"}]}]}}


def transport(result=RESULT, exception=None):
    calls = []

    def call(endpoint, region, method, params):
        calls.append((method, params))
        if method == "tools/list":
            return {"tools": [{"name": "unrelated___WebAnswer", "inputSchema": SCHEMA},
                              {"name": "answer___WebAnswer", "inputSchema": SCHEMA}]}
        if exception:
            raise exception
        return result

    return call, calls


def test_answer_preserves_citation_links_and_nested_filters():
    payload = {"query": "A longer research question. " * 20, "filters": {
        "domainFilter": {"include": ["docs.example.org"]},
        "publishedDateFilter": {"from": "2026-11-01", "to": "2026-11-07"}},
        "userLocation": {"country": "US"}}
    call, calls = transport()
    admissions = []
    result = answer(payload, call=call, environ=CONFIG, before_search=lambda: admissions.append(True))
    assert result["status"] == "completed" and result["answer"] == MARKDOWN
    assert result["sources"] == [{"url": "https://docs.example.org/a", "domain": "docs.example.org"},
                                 {"url": "https://docs.example.org/b", "domain": "docs.example.org"}]
    assert result["estimated_answer_usd"] == 0.01 and result["query_count"] == 1
    assert admissions == [True]
    assert calls[-1] == ("tools/call", {"params": {"name": "answer___WebAnswer", "arguments": payload}})


@pytest.mark.parametrize("payload", [
    {"query": ""}, {"query": "   "}, {"query": "q" * 30001},
    {"query": "q", "maxResults": 5}, {"query": "q", "userLocation": {"country": "USA"}},
    {"query": "q", "filters": {"domainFilter": {"include": ["https://example.org/path"]}}},
    {"query": "q", "filters": {"domainFilter": {"include": ["example.org"] * 51}}},
    {"query": "q", "filters": {"publishedDateFilter": {"from": "2026-11-07", "to": "2026-11-01"}}},
    {"query": "q", "filters": {"publishedDateFilter": {"from": "2026-02-30"}}},
])
def test_invalid_answer_input_never_calls_provider(payload):
    call, calls = transport()
    with pytest.raises(ValidationError):
        answer(payload, call=call, environ=CONFIG)
    assert calls == []


def test_date_only_upper_bound_includes_whole_day_and_offsets_compare_in_utc():
    AnswerInput.model_validate({"query": "q", "filters": {"publishedDateFilter": {
        "from": "2026-11-07T23:00:00Z", "to": "2026-11-07"}}})
    with pytest.raises(ValidationError):
        AnswerInput.model_validate({"query": "q", "filters": {"publishedDateFilter": {
            "from": "2026-11-07T23:00:00-05:00", "to": "2026-11-07"}}})


@pytest.mark.parametrize("exception,result", [
    (GatewayToolError(-32002, "Execution role is not authorized for connector web-answer"), None),
    (None, {"isError": True, "content": [{"type": "text", "text": "Requested domain is not permitted"}]}),
])
def test_jsonrpc_and_mcp_rejections_are_terminal_results(exception, result):
    call, calls = transport(result=result, exception=exception)
    rejected = answer({"query": "q"}, call=call, environ=CONFIG)
    assert rejected["status"] == "failed" and rejected["error"]["code"] == "provider_rejected"
    assert len(calls) == 2


def test_transport_uncertainty_is_not_retried():
    call, calls = transport(exception=TimeoutError("lost response"))
    with pytest.raises(TimeoutError):
        answer({"query": "q"}, call=call, environ=CONFIG)
    assert len(calls) == 2


def test_all_answer_blocks_preserved():
    more = {**RESULT, "content": RESULT["content"] + [{"type": "text", "text": "Second block."}],
            "structuredContent": {"answer": RESULT["structuredContent"]["answer"] + [
                {"text": "Second block.", "citations": [{"url": "https://docs.example.org/c"}]}]}}
    call, _ = transport(result=more)
    result = answer({"query": "q"}, call=call, environ=CONFIG)
    assert result["answer"] == MARKDOWN + "\n\nSecond block."
    assert result["sources"][-1]["url"] == "https://docs.example.org/c"
