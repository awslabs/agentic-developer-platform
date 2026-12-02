"""Managed Web Answer transport; retains supplied links rather than renumbering citations."""

import json
import os
import re
import time
from urllib.parse import urlsplit

import requests
from adp_tools.answer_input import AnswerInput
from fastapi import HTTPException

from agentcore_tools.websearch import GatewayToolError, gateway_call

ANSWER_COST_USD = 0.01


def rejected(code, message):
    return {"status": "failed", "error": {"code": code, "message": message[:1000]},
            "query_count": 1, "estimated_answer_usd": ANSWER_COST_USD,
            "pricing_source": "https://aws.amazon.com/bedrock/agentcore/pricing/"}


def answer(payload, *, call=gateway_call, environ=None, before_search=None):
    config = os.environ if environ is None else environ
    question = AnswerInput.model_validate(payload)
    endpoint = config.get("ADP_WEBSEARCH_GATEWAY_URL", "")
    region = config.get("ADP_WEBSEARCH_REGION", "")
    target = config.get("ADP_WEBANSWER_TARGET", "")
    if (region != "us-east-1" or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", target)
            or config.get("ADP_WEBANSWER_CONNECTOR_VERSION") != "1.1.0"):
        raise HTTPException(503, "Web Answer connector configuration unavailable")
    # Leave room for signed admission and durable receipts in the existing Lambda.
    deadline = time.monotonic() + 22

    def invoke(method, params):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Web Answer deadline exceeded")
        if call is gateway_call:
            return call(endpoint, region, method, params, timeout=min(20, remaining))
        return call(endpoint, region, method, params)

    cursor, seen, matches = None, set(), []
    for _ in range(5):
        listing = invoke("tools/list", {"params": {"cursor": cursor}} if cursor else {})
        if not isinstance(listing, dict) or not isinstance(listing.get("tools"), list):
            raise ValueError("Web Answer tool listing unavailable")
        matches.extend(tool for tool in listing["tools"] if isinstance(tool, dict)
                       and tool.get("name") == target + "___WebAnswer")
        if matches:
            break
        cursor = listing.get("nextCursor")
        if not cursor:
            break
        if not isinstance(cursor, str) or len(cursor) > 4096 or cursor in seen:
            raise ValueError("Invalid Web Answer discovery cursor")
        seen.add(cursor)
    if len(matches) != 1 or not isinstance(matches[0].get("inputSchema"), dict):
        raise HTTPException(503, "Pinned Web Answer connector schema unavailable")
    properties = matches[0]["inputSchema"].get("properties", {})
    if (properties.get("query", {}).get("type") != "string"
            or properties.get("filters", {}).get("type") != "object"
            or properties.get("userLocation", {}).get("type") != "object"):
        raise HTTPException(503, "Pinned Web Answer connector schema unavailable")
    if before_search is not None:
        before_search()
    try:
        result = invoke("tools/call", {"params": {"name": matches[0]["name"], "arguments":
            question.model_dump(exclude_none=True, exclude_defaults=True, by_alias=True)}})
    except GatewayToolError as exc:
        return rejected("provider_rejected", exc.message)
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code in {400, 401, 403, 404, 422}:
            return rejected("provider_rejected", "Web Answer rejected this request or its authorization.")
        raise
    if not isinstance(result, dict) or type(result.get("isError")) is not bool:
        raise ValueError("Invalid Web Answer result")
    content = result.get("content")
    if (not isinstance(content, list) or not content or any(not isinstance(block, dict)
            or block.get("type") != "text" or not isinstance(block.get("text"), str) for block in content)):
        raise ValueError("Invalid Web Answer content")
    markdown = "\n\n".join(block["text"] for block in content)
    if result["isError"]:
        return rejected("provider_rejected", markdown)
    structured = result.get("structuredContent")
    blocks = structured.get("answer") if isinstance(structured, dict) else None
    if not isinstance(blocks, list) or not blocks:
        raise ValueError("Missing Web Answer source evidence")
    sources, seen = [], set()
    for block in blocks:
        if not isinstance(block, dict) or not isinstance(block.get("text"), str):
            raise ValueError("Invalid Web Answer block")
        citations = block.get("citations", [])
        if not isinstance(citations, list):
            raise ValueError("Invalid Web Answer citations")
        for citation in citations:
            if not isinstance(citation, dict) or not isinstance(citation.get("url"), str):
                raise ValueError("Invalid Web Answer citation")
            url = citation["url"]
            parsed = urlsplit(url)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                    or parsed.username or parsed.password or len(url) > 8192):
                raise ValueError("Invalid Web Answer source URL")
            if url not in seen:
                sources.append({"url": url, "domain": parsed.hostname})
                seen.add(url)
    if not markdown.strip() or not sources:
        raise ValueError("Web Answer did not return a cited answer")
    # The provider repeats citations, so array positions are not reliable link IDs.
    # The supplied markdown is authoritative for inline links; never rebuild them.
    normalized = {"status": "completed", "answer": markdown, "sources": sources,
                  "query_count": 1, "estimated_answer_usd": ANSWER_COST_USD,
                  "pricing_source": "https://aws.amazon.com/bedrock/agentcore/pricing/"}
    if len(json.dumps(normalized, ensure_ascii=False).encode()) > 60000:
        return rejected("answer_too_large", "The cited answer is too large. Ask a more focused question.")
    return normalized
