def handler(event, context):
    request = event.get("mcp", {}).get("gatewayRequest", {}).get("body", {})
    request_id = request.get("id") if isinstance(request, dict) else None
    return {
        "interceptorOutputVersion": "1.0",
        "mcp": {
            "transformedGatewayResponse": {
                "statusCode": 403,
                "body": {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32000, "message": "Tool access denied"},
                },
            }
        },
    }
