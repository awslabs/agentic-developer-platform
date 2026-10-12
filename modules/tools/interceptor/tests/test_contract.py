import json
from pathlib import Path

import pytest
from tools_interceptor.handler import handler

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize("fixture", ["request.json", "response.json"])
def test_documented_gateway_payload_denied_until_policy_is_installed(fixture):
    event = json.loads((FIXTURES / fixture).read_text())
    result = handler(event, None)

    assert result["interceptorOutputVersion"] == "1.0"
    assert result["mcp"]["transformedGatewayResponse"] == {
        "statusCode": 403,
        "body": {
            "jsonrpc": "2.0",
            "id": event["mcp"]["gatewayRequest"]["body"]["id"],
            "error": {"code": -32000, "message": "Tool access denied"},
        },
    }
    assert "transformedGatewayRequest" not in result["mcp"]


@pytest.mark.parametrize("event", [{}, {"mcp": {"gatewayRequest": {"body": "not JSON"}}}])
def test_malformed_payload_cannot_forward(event):
    result = handler(event, None)
    assert result["mcp"]["transformedGatewayResponse"]["statusCode"] == 403
    assert "transformedGatewayRequest" not in result["mcp"]
