"""Clients discover the exact site accepted by their current ADP connection."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from src.internal import tool_adapter_authority, tools_authorize
from tests.internal.test_tools_authorize import HEADERS, HUMAN
from tests.internal.test_tools_authorize import decision_api as decision_api_fixture
from tests.internal.test_tools_authorize_host import HOST_HEADERS, host_identity

decision_api = decision_api_fixture
SITE = "00000000-0000-4000-8000-000000000010"
OTHER_SITE = "00000000-0000-4000-8000-000000000020"


@pytest.mark.parametrize("transport", ["laptop", "devbox", "worker"])
def test_discovery_uses_current_owned_site_without_changing_provider_schema(decision_api, monkeypatch, transport):
    client, _, _, policy, _, db = decision_api
    headers = HEADERS
    if transport == "devbox":
        headers = HOST_HEADERS
        monkeypatch.setattr(tools_authorize, "authenticate_crew_host", AsyncMock(return_value=host_identity()))
    elif transport == "laptop":
        headers = {"x-adp-user-authorization": "Bearer synthetic-owner-jwt"}
        context = SimpleNamespace(account_type="human", auth_source="jwt", org_id="tenant-one", user_id=HUMAN)
        owner = SimpleNamespace(id=HUMAN, team_id="team-one", user_kind="human", is_shadow=False)
        monkeypatch.setattr(tools_authorize, "authenticate_human", AsyncMock(return_value=(context, owner, "team-one")))

    aliases = (
        "get_jira_issue",
        "search_jira",
        "get_confluence_page",
        "search_confluence",
        "get_project_context",
        "create_jira_issue",
        "update_jira_issue",
        "comment_jira_issue",
        "transition_jira_issue",
    )
    schema = {
        "type": "object",
        "properties": {"cloudId": {"type": "string", "description": "Cloud ID or site URL"}, "query": {"type": "string"}},
        "required": ["cloudId"],
        "additionalProperties": False,
    }
    context_schema = {"type": "object", "properties": {"product_id": {"type": "string"}}, "required": ["product_id"]}
    catalogue = {
        "tools": [
            {
                "name": "atlassian." + alias,
                "connector": "atlassian",
                "description": alias,
                "inputSchema": deepcopy(context_schema if alias == "get_project_context" else schema),
            }
            for alias in aliases
        ]
    }
    catalogue["tools"].append({"name": "websearch.search", "connector": "websearch", "inputSchema": deepcopy(schema)})
    policy["catalog"] = [{"name": "websearch___search", "description": "Search the web", "inputSchema": deepcopy(schema)}]
    for alias in aliases:
        # A current connection must not reveal a tool the owner has not consented to.
        if alias != "search_confluence":
            permission = "atlassian." + alias
            policy["allowed_tools"].append(permission)
            policy["consented_tools"].append(permission)
            policy["tool_max_cost_usd"][permission] = "0.05"
    original = deepcopy(catalogue)
    for feature in ("MEDIATOR", "SYSTEM", "WRITES"):
        monkeypatch.setenv(f"ADP_TOOLS_ATLASSIAN_{feature}_ENABLED", "true")
    monkeypatch.setattr(tools_authorize, "gateway_catalogue", lambda: catalogue)
    selected_site = SITE

    async def current_connection(session, *, tenant_id, owner_id, operation):
        assert session is db and tenant_id == "tenant-one" and owner_id == HUMAN
        if selected_site is None:
            raise HTTPException(403, "connection_changed")
        # Keep each operation's selection even if another operation selects a different site.
        site = OTHER_SITE if operation == "get_confluence_page" else selected_site
        return {"id": "owned-connection", "revision": "revision-one", "site_id": site}, ["fixture-scope"]

    monkeypatch.setattr(tool_adapter_authority, "current_atlassian_read", current_connection)

    def discover():
        response = client.post("/internal/v1/tools/authorize", json={"schema_version": "1.0", "action": "list"}, headers=headers)
        assert response.status_code == 200, response.text
        return {entry["name"]: entry["inputSchema"] for entry in response.json()["tools"]}

    for selected_site in (SITE, OTHER_SITE):
        listing = discover()
        assert set(listing) == {"websearch___search", *("atlassian___" + alias for alias in aliases if alias != "search_confluence")}
        assert listing["websearch___search"] == schema
        assert listing["atlassian___get_project_context"] == context_schema
        for alias in aliases:
            if alias in {"search_confluence", "get_project_context"}:
                continue
            described = deepcopy(listing["atlassian___" + alias])
            cloud_id = described["properties"]["cloudId"]
            expected_site = OTHER_SITE if alias == "get_confluence_page" else selected_site
            assert cloud_id.pop("enum") == [expected_site]
            assert cloud_id.pop("default") == expected_site
            assert expected_site in cloud_id["description"]
            cloud_id["description"] = schema["properties"]["cloudId"]["description"]
            assert described == schema
        assert catalogue == original
    selected_site = None
    assert discover() == {"websearch___search": schema}
    assert catalogue == original
