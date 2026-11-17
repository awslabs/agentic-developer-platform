"""Unrelated provider schema drift must not disable a still-pinned operation."""

import copy
import hashlib
import time

import pytest

from tool_adapters.atlassian import READ_TOOLS, WRITE_TOOLS, discover_reads, discover_writes, read_tool, write_tool
from tool_adapters.atlassian_observe import canonical

SCHEMA = {
    "type": "object",
    "properties": {"cloudId": {"type": "string"}},
    "required": ["cloudId"],
    "additionalProperties": False,
}


@pytest.fixture(params=["read", "write"])
def provider(request):
    writes = request.param == "write"
    allowed = WRITE_TOOLS if writes else READ_TOOLS
    selected = "create_jira_issue" if writes else "search_jira"
    unrelated = "update_jira_issue" if writes else "get_confluence_page"
    definitions = {alias: copy.deepcopy(SCHEMA) for alias in allowed}
    calls = []
    pages = []
    fault = []

    class Transport:
        def __init__(self, *, deadline):
            assert deadline > time.monotonic()

        def send(self, method, params, token):
            if method == "initialize":
                return {"result": {"protocolVersion": "2025-03-26"}}
            if method == "notifications/initialized":
                return None
            if method == "tools/list":
                pages.append(params)
                if not params:
                    return {
                        "result": {
                            "tools": [{"name": allowed[selected][0], "inputSchema": definitions[selected]}]
                            if selected in definitions
                            else [],
                            "nextCursor": "rest",
                        }
                    }
                tools = [
                    {"name": allowed[alias][0], "inputSchema": schema}
                    for alias, schema in definitions.items()
                    if alias != selected
                ]
                if fault == ["duplicate"]:
                    tools.append({"name": allowed[selected][0], "inputSchema": SCHEMA})
                result = {"tools": tools}
                if fault == ["loop"]:
                    result["nextCursor"] = "rest"
                return {"result": result}
            assert method == "tools/call"
            calls.append(params)
            return {"result": {"structuredContent": {"key": "APP-42"}}}

    options = {"deadline": time.monotonic() + 20, "transport_factory": Transport}
    pins = {alias: hashlib.sha256(canonical(SCHEMA)).hexdigest() for alias in allowed}
    return {
        "selected": selected,
        "unrelated": unrelated,
        "definitions": definitions,
        "calls": calls,
        "pages": pages,
        "fault": fault,
        "invoke": lambda arguments: (write_tool if writes else read_tool)(
            "fixture-token", selected, arguments, pins, **options
        ),
        "discover": lambda: (discover_writes if writes else discover_reads)("fixture-token", pins, **options),
        "upstream": allowed[selected][0],
    }


@pytest.mark.parametrize("change", ["optional_field", "required_field", "missing"])
def test_unrelated_changed_or_missing_tool_does_not_block_pinned_call(provider, change):
    definitions, unrelated = provider["definitions"], provider["unrelated"]
    if change == "missing":
        del definitions[unrelated]
    else:
        # Reproduces the provider adding an optional Confluence access-link input.
        definitions[unrelated]["properties"]["access_link"] = {"type": "string"}
        if change == "required_field":
            definitions[unrelated]["required"].append("access_link")
    assert provider["invoke"]({"cloudId": "site"}) == {"structuredContent": {"key": "APP-42"}}
    assert provider["calls"] == [{"name": provider["upstream"], "arguments": {"cloudId": "site"}}]
    assert provider["pages"] == [{}, {"cursor": "rest"}]
    # Publishing a whole catalogue still requires every reviewed operation.
    with pytest.raises(ValueError, match="catalogue_incomplete|unverified provider schema"):
        provider["discover"]()
    assert len(provider["calls"]) == 1


@pytest.mark.parametrize("change", ["optional_field", "required_field", "missing"])
def test_selected_changed_or_missing_tool_is_rejected_before_any_effect(provider, change):
    definitions, selected = provider["definitions"], provider["selected"]
    if change == "missing":
        del definitions[selected]
    else:
        definitions[selected]["properties"]["access_link"] = {"type": "string"}
        if change == "required_field":
            definitions[selected]["required"].append("access_link")
    with pytest.raises(ValueError, match="catalogue_incomplete|unverified provider schema"):
        provider["invoke"]({"cloudId": "site"})
    assert provider["calls"] == []


@pytest.mark.parametrize("fault", ["duplicate", "loop"])
def test_selected_tool_on_first_page_does_not_bypass_complete_catalogue_validation(provider, fault):
    provider["fault"].append(fault)
    with pytest.raises(ValueError, match="catalogue_incomplete"):
        provider["invoke"]({"cloudId": "site"})
    assert provider["calls"] == []


def test_call_still_rejects_arguments_outside_selected_reviewed_schema(provider):
    with pytest.raises(ValueError, match="invalid (read|write) arguments"):
        provider["invoke"]({"cloudId": "site", "access_link": "https://example.test/"})
    assert provider["calls"] == []
