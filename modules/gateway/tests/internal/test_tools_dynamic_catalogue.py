"""Synthetic control-plane fixtures prove provenance and metadata-only sync."""

import copy
import json
import threading
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from src.internal import tools_catalogue
from src.internal import tools_dynamic_catalogue as dynamic

ROLE = "arn:aws:iam::123456789012:role/fixture-tools"
GATEWAY_ID = "fixture-gateway"
TARGET_ID = "fixture-target"
ENDPOINT = "https://fixture.execute-api.us-east-1.amazonaws.com/dev/internal/v1/tools/knowledge/mcp"
TOOLS = [
    {
        "name": "search",
        "description": "Fixture search",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    }
]


@pytest.fixture
def deployed(monkeypatch):
    for name, value in {
        "ADP_TOOLS_KNOWLEDGE_MEDIATOR_ENABLED": "true",
        "ADP_TOOLS_KNOWLEDGE_SOURCE_REVISION": "a" * 40,
        "ADP_TOOLS_KNOWLEDGE_MEDIATOR_URL": ENDPOINT,
        "ADP_TOOLS_KNOWLEDGE_GATEWAY_ID": GATEWAY_ID,
        "ADP_TOOLS_KNOWLEDGE_TARGET_ID": TARGET_ID,
        "ADP_TOOLS_GATEWAY_ROLE_ARN": ROLE,
        "AWS_REGION": "us-east-1",
        "AGENT_AUTHORITY_TABLE": "fixture-authority",
    }.items():
        monkeypatch.setenv(name, value)
    gateway = {
        "gatewayId": GATEWAY_ID,
        "gatewayArn": "fixture-gateway-arn",
        "roleArn": ROLE,
        "status": "READY",
        "authorizerType": "AWS_IAM",
        "interceptorConfigurations": [{"fixture": "interceptor"}],
        "updatedAt": "2026-01-01T00:00:00Z",
    }
    target = {
        "targetId": TARGET_ID,
        "gatewayArn": gateway["gatewayArn"],
        "name": "knowledge",
        "status": "READY",
        "updatedAt": "2026-01-01T00:00:00Z",
        "targetConfiguration": {"mcp": {"mcpServer": {"endpoint": ENDPOINT, "listingMode": "DYNAMIC"}}},
        "privateEndpoint": {"managedVpcResource": {"vpcIdentifier": "vpc-00000000"}},
        "credentialProviderConfigurations": [
            {
                "credentialProviderType": "GATEWAY_IAM_ROLE",
                "credentialProvider": {
                    "iamCredentialProvider": {"service": "execute-api"},
                },
            }
        ],
    }
    writes = []
    items = {}
    lock = threading.Lock()

    def key(values):
        return values["pk"]["S"], values["sk"]["S"]

    def put(**kwargs):
        with lock:
            if kwargs.get("ConditionExpression") == "attribute_not_exists(pk)" and key(kwargs["Item"]) in items:
                raise ClientError(
                    {"Error": {"Code": "ConditionalCheckFailedException", "Message": "fixture replay"}},
                    "PutItem",
                )
            writes.append(kwargs)
            items[key(kwargs["Item"])] = copy.deepcopy(kwargs["Item"])

    store = SimpleNamespace(put_item=put, get_item=lambda **kwargs: {"Item": items.get(key(kwargs["Key"]))})
    control = SimpleNamespace(
        get_gateway=lambda **kwargs: copy.deepcopy(gateway),
        get_gateway_target=lambda **kwargs: copy.deepcopy(target),
        get_paginator=lambda operation: SimpleNamespace(
            paginate=lambda **kwargs: [
                {
                    "items": [
                        {"name": "adp-tools", "gatewayId": GATEWAY_ID}
                        if operation == "list_gateways"
                        else {"name": "knowledge", "targetId": TARGET_ID, "status": target["status"]}
                    ]
                }
            ]
        ),
    )
    monkeypatch.setattr(dynamic.boto3, "client", lambda name, **kwargs: store if name == "dynamodb" else control)
    monkeypatch.setattr(dynamic.time, "time", lambda: 1000)
    return SimpleNamespace(gateway=gateway, target=target, store=store, control=control, writes=writes, items=items)


def publish(deployed):
    binding = dynamic.target_binding(GATEWAY_ID, deployed.target, deployed.gateway)
    dynamic.publish_catalogue(binding=binding, tools=TOOLS, client=deployed.store, table_name="fixture-authority", now=1000)


def test_knowledge_tools_stay_listed_after_five_minutes_but_expire_at_the_bound(deployed, monkeypatch):
    from src.internal.tools_catalogue import gateway_catalogue

    publish(deployed)
    monkeypatch.setattr(dynamic.time, "time", lambda: 1301)
    tools_catalogue.invalidate_catalogue_cache()
    assert [tool["name"] for tool in gateway_catalogue()["tools"]] == ["knowledge.search"]
    monkeypatch.setattr(dynamic.time, "time", lambda: 1000 + dynamic.KNOWLEDGE_TTL_SECONDS)
    tools_catalogue.invalidate_catalogue_cache()
    result = gateway_catalogue()
    assert result["tools"] == []
    assert result["connectors"][0]["discovery_status"] == "unavailable"


def test_seven_knowledge_tools_survive_five_idle_minutes_without_refresh_probes(deployed, monkeypatch):
    names = {"search", "understand", "impact", "browse", "secure", "remember", "experience"}
    tools = [{"name": name, "description": "Offline knowledge fixture", "inputSchema": {"type": "object"}} for name in sorted(names)]
    binding = dynamic.target_binding(GATEWAY_ID, deployed.target, deployed.gateway)
    dynamic.publish_catalogue(binding=binding, tools=tools, client=deployed.store, table_name="fixture-authority", now=1000)
    clock = {"wall": 1000, "elapsed": 0}
    monkeypatch.setattr(dynamic.time, "time", lambda: clock["wall"])
    monkeypatch.setattr(tools_catalogue.time, "monotonic", lambda: clock["elapsed"])
    tools_catalogue.invalidate_catalogue_cache()
    try:
        initial = tools_catalogue.gateway_catalogue()
        assert {tool["name"] for tool in initial["tools"]} == {"knowledge." + name for name in names}
        clock.update(wall=1301, elapsed=301)
        after_idle = tools_catalogue.gateway_catalogue()
        assert {tool["name"] for tool in after_idle["tools"]} == {"knowledge." + name for name in names}
        assert after_idle["connectors"][0]["discovery_status"] == "ready"
    finally:
        tools_catalogue.invalidate_catalogue_cache()


def test_stale_knowledge_provenance_recovers_after_producer_refresh_without_hiding_static_tools(deployed, monkeypatch):
    from copy import deepcopy
    from types import SimpleNamespace

    from src.internal import tools_catalogue
    from src.internal import tools_dynamic_catalogue as dynamic

    publish(deployed)
    static = {
        "name": "websearch",
        "targetConfiguration": {
            "mcp": {
                "lambda": {
                    "toolSchema": {
                        "inlinePayload": [
                            {"name": "search", "description": "Offline search", "inputSchema": {"type": "object"}},
                        ]
                    }
                }
            }
        },
    }
    original_paginator = deployed.control.get_paginator
    monkeypatch.setattr(
        deployed.control,
        "get_paginator",
        lambda operation: (
            SimpleNamespace(
                paginate=lambda **kwargs: [
                    {
                        "items": [
                            {"targetId": TARGET_ID, "status": "READY"},
                            {"targetId": "static-target", "status": "READY"},
                        ]
                    }
                ]
            )
            if operation == "list_gateway_targets"
            else original_paginator(operation)
        ),
    )
    monkeypatch.setattr(
        deployed.control,
        "get_gateway_target",
        lambda **kwargs: (deepcopy(static) if kwargs["targetId"] == "static-target" else deepcopy(deployed.target)),
    )
    clock = {"wall": 1000, "elapsed": 0}
    monkeypatch.setattr(dynamic.time, "time", lambda: clock["wall"])
    monkeypatch.setattr(tools_catalogue.time, "monotonic", lambda: clock["elapsed"])
    tools_catalogue.invalidate_catalogue_cache()
    try:
        assert {tool["name"] for tool in tools_catalogue.gateway_catalogue()["tools"]} == {"knowledge.search", "websearch.search"}
        clock.update(wall=1301, elapsed=301)
        assert {tool["name"] for tool in tools_catalogue.gateway_catalogue()["tools"]} == {"knowledge.search", "websearch.search"}
        clock.update(wall=1601, elapsed=601)
        stale = tools_catalogue.gateway_catalogue()
        assert [tool["name"] for tool in stale["tools"]] == ["websearch.search"]
        assert next(entry for entry in stale["connectors"] if entry["name"] == "knowledge")["discovery_reason"] == (
            "dynamic_catalogue_provenance_unavailable"
        )
        dynamic.publish_catalogue(
            binding=dynamic.target_binding(GATEWAY_ID, deployed.target, deployed.gateway),
            tools=[{"name": "search", "description": "Fixture search", "inputSchema": {"type": "object"}}],
            client=deployed.store,
            table_name="fixture-authority",
            now=1601,
        )
        clock.update(wall=1722, elapsed=722)
        refreshed = tools_catalogue.gateway_catalogue()
        assert {tool["name"] for tool in refreshed["tools"]} == {"knowledge.search", "websearch.search"}
        assert next(entry for entry in refreshed["connectors"] if entry["name"] == "knowledge")["discovery_status"] == "ready"
    finally:
        tools_catalogue.invalidate_catalogue_cache()


def test_other_private_connectors_keep_shorter_provenance_lifetime(deployed, monkeypatch):
    endpoint = ENDPOINT.replace("/knowledge/mcp", "/github/mcp")
    for name, value in {
        "ADP_TOOLS_GITHUB_MEDIATOR_ENABLED": "true",
        "ADP_TOOLS_GITHUB_SOURCE_REVISION": "a" * 40,
        "ADP_TOOLS_GITHUB_MEDIATOR_URL": endpoint,
        "ADP_TOOLS_GITHUB_GATEWAY_ID": GATEWAY_ID,
        "ADP_TOOLS_GITHUB_TARGET_ID": TARGET_ID,
    }.items():
        monkeypatch.setenv(name, value)
    deployed.target["name"] = "github"
    deployed.target["targetConfiguration"]["mcp"]["mcpServer"]["endpoint"] = endpoint
    binding = dynamic.target_binding(GATEWAY_ID, deployed.target, deployed.gateway)
    dynamic.publish_catalogue(binding=binding, tools=TOOLS, client=deployed.store, table_name="fixture-authority", now=1000)
    monkeypatch.setattr(dynamic.time, "time", lambda: 1000 + dynamic.TTL_SECONDS)
    assert dynamic.read_catalogue(GATEWAY_ID, deployed.target, deployed.gateway) is None


def test_only_fresh_authentic_producer_metadata_becomes_callable(deployed):
    assert dynamic.read_catalogue(GATEWAY_ID, deployed.target, deployed.gateway) is None
    publish(deployed)
    assert dynamic.read_catalogue(GATEWAY_ID, deployed.target, deployed.gateway) == TOOLS
    assert len(deployed.writes) == 1
    item = deployed.writes[0]["Item"]
    assert item["pk"]["S"].startswith("TOOLS_DYNAMIC_CATALOGUE#")
    assert not any(field in item for field in ("allowed_tools", "consented_tools", "tool_max_cost_usd", "tenant_id", "owner_id"))


@pytest.mark.parametrize("namespace", ["github", "jira", "slack"])
def test_vendor_uses_its_own_pinned_private_target_and_catalogue(deployed, monkeypatch, namespace):
    endpoint = ENDPOINT.replace("/knowledge/mcp", f"/{namespace}/mcp")
    for name, value in {
        f"ADP_TOOLS_{namespace.upper()}_MEDIATOR_ENABLED": "true",
        f"ADP_TOOLS_{namespace.upper()}_SOURCE_REVISION": "a" * 40,
        f"ADP_TOOLS_{namespace.upper()}_MEDIATOR_URL": endpoint,
        f"ADP_TOOLS_{namespace.upper()}_GATEWAY_ID": GATEWAY_ID,
        f"ADP_TOOLS_{namespace.upper()}_TARGET_ID": TARGET_ID,
    }.items():
        monkeypatch.setenv(name, value)
    deployed.target["name"] = namespace
    deployed.target["targetConfiguration"]["mcp"]["mcpServer"]["endpoint"] = endpoint
    assert dynamic.read_catalogue(GATEWAY_ID, deployed.target, deployed.gateway) is None
    binding = dynamic.target_binding(GATEWAY_ID, deployed.target, deployed.gateway)
    dynamic.publish_catalogue(binding=binding, tools=TOOLS, client=deployed.store, table_name="fixture-authority", now=1000)
    assert dynamic.read_catalogue(GATEWAY_ID, deployed.target, deployed.gateway) == TOOLS
    monkeypatch.setenv(f"ADP_TOOLS_{namespace.upper()}_TARGET_ID", "other-target")
    assert dynamic.read_catalogue(GATEWAY_ID, deployed.target, deployed.gateway) is None


@pytest.mark.parametrize(
    "change",
    ["expired", "future", "source", "endpoint", "target", "target_update", "gateway_update", "gateway_config", "removed", "static", "hash", "issuer"],
)
def test_changed_or_stale_provenance_never_produces_tools(deployed, monkeypatch, change):
    publish(deployed)
    if change == "expired":
        monkeypatch.setattr(dynamic.time, "time", lambda: 1000 + dynamic.KNOWLEDGE_TTL_SECONDS)
    elif change == "future":
        monkeypatch.setattr(dynamic.time, "time", lambda: 999)
    elif change == "source":
        monkeypatch.setenv("ADP_TOOLS_KNOWLEDGE_SOURCE_REVISION", "b" * 40)
    elif change == "endpoint":
        deployed.target["targetConfiguration"]["mcp"]["mcpServer"]["endpoint"] += "/changed"
    elif change == "target":
        deployed.target["targetId"] = "other-target"
    elif change == "target_update":
        deployed.target["updatedAt"] = "changed"
    elif change == "gateway_update":
        deployed.gateway["updatedAt"] = "changed"
    elif change == "gateway_config":
        deployed.gateway["interceptorConfigurations"] = [{"different": "interceptor"}]
    elif change == "removed":
        deployed.target["status"] = "DELETING"
    elif change == "static":
        deployed.target["targetConfiguration"]["mcp"]["mcpServer"]["listingMode"] = "DEFAULT"
    else:
        item = next(iter(deployed.items.values()))
        document = json.loads(item["document"]["S"])
        document["tools_sha256" if change == "hash" else "issuer"] = "forged"
        item["document"]["S"] = json.dumps(document)
    assert dynamic.read_catalogue(GATEWAY_ID, deployed.target, deployed.gateway) is None


@pytest.mark.parametrize("status", ["CREATING", "UPDATING", "SYNCHRONIZING"])
def test_bootstrap_has_no_callable_authority(deployed, monkeypatch, status):
    deployed.target["status"] = status
    monkeypatch.delenv("ADP_TOOLS_KNOWLEDGE_TARGET_ID")
    binding = dynamic.target_binding(GATEWAY_ID, deployed.target, deployed.gateway, metadata_only=True)
    assert binding["target_status"] == status
    with pytest.raises(ValueError):
        dynamic.target_binding(GATEWAY_ID, deployed.target, deployed.gateway)


@pytest.mark.parametrize("change", ["duplicate", "authority", "foreign_name", "not_object", "oversized"])
def test_malformed_metadata_cannot_be_published(deployed, change):
    tools = copy.deepcopy(TOOLS)
    if change == "duplicate":
        tools *= 2
    elif change == "authority":
        tools[0]["inputSchema"]["properties"]["tenant_id"] = {"type": "string"}
    elif change == "foreign_name":
        tools[0]["name"] = "browser___start"
    elif change == "not_object":
        tools[0]["inputSchema"]["type"] = "string"
    else:
        tools[0]["description"] = "a" * dynamic.MAX_BYTES
    with pytest.raises(ValueError):
        dynamic.publish_catalogue(binding={}, tools=tools, client=deployed.store, table_name="fixture-authority")
    assert deployed.writes == []


def test_gateway_consumer_uses_producer_and_removes_stale_target(deployed):
    from src.internal.tools_catalogue import gateway_catalogue

    publish(deployed)
    result = gateway_catalogue()
    assert [entry["name"] for entry in result["tools"]] == ["knowledge.search"]
    assert result["connectors"][0]["discovery_status"] == "ready"
    deployed.target["status"] = "DELETING"
    tools_catalogue.invalidate_catalogue_cache()  # a tools deploy; the cache is at most CATALOGUE_TTL_SECONDS stale
    assert gateway_catalogue() == {"tools": [], "connectors": []}


def test_removed_target_drops_stored_schema_without_hiding_engine(deployed, monkeypatch):
    from src.internal.tools_catalogue import gateway_catalogue

    publish(deployed)
    original_paginator = deployed.control.get_paginator
    original_target = deployed.control.get_gateway_target
    present = [True]
    core = {
        "name": "websearch",
        "targetConfiguration": {
            "mcp": {
                "lambda": {"toolSchema": {"inlinePayload": [{"name": "search", "description": "Engine search", "inputSchema": {"type": "object"}}]}}
            }
        },
    }

    def paginator(operation):
        if operation != "list_gateway_targets":
            return original_paginator(operation)
        items = [{"targetId": "fixture-core", "status": "READY"}]
        if present[0]:
            items.append({"targetId": TARGET_ID, "status": "READY"})
        return SimpleNamespace(paginate=lambda **kwargs: [{"items": items}])

    def target(**kwargs):
        if kwargs["targetId"] == "fixture-core":
            return copy.deepcopy(core)
        return original_target(**kwargs)

    monkeypatch.setattr(deployed.control, "get_paginator", paginator)
    monkeypatch.setattr(deployed.control, "get_gateway_target", target)
    before = gateway_catalogue()
    assert [tool["name"] for tool in before["tools"]] == ["knowledge.search", "websearch.search"]
    assert next(connector for connector in before["connectors"] if connector["name"] == "knowledge")["discovery_status"] == "ready"

    present[0] = False
    tools_catalogue.invalidate_catalogue_cache()
    after = gateway_catalogue()
    assert [tool["name"] for tool in after["tools"]] == ["websearch.search"]
