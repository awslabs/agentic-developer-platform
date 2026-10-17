"""Public OpenAPI inputs retain parameters alongside request-body fields."""

from src.internal.tools_catalogue import openapi_tool_schema, public_tool_schema


def test_path_parameters_operation_overrides_and_body_share_public_schema():
    path = {
        "parameters": [
            {"in": "path", "name": "site", "required": True, "schema": {"type": "string", "pattern": "^[a-z]+$"}},
            {"in": "query", "name": "limit", "required": True, "schema": {"type": "integer", "maximum": 100}},
            {"in": "query", "name": "verbose", "schema": {"type": "boolean"}},
            {"in": "header", "name": "adp_assertion", "required": True, "schema": {"type": "string"}},
        ]
    }
    action = {
        "parameters": [
            {"in": "query", "name": "limit", "schema": {"type": "integer", "minimum": 1, "maximum": 10}},
            {
                "in": "query",
                "name": "tags",
                "required": True,
                "description": "Selected tags",
                "schema": {"type": "array", "items": {"type": "string"}},
            },
            {"in": "query", "name": "verbose", "required": True, "schema": {"type": "boolean"}},
            {"in": "query", "name": "request_id", "required": True, "schema": {"type": "string"}},
        ],
        "requestBody": {
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {"text": {"type": "string", "minLength": 1}, "execution_id": {"type": "string"}},
                        "required": ["text", "execution_id"],
                    }
                }
            }
        },
    }
    schema = public_tool_schema(openapi_tool_schema(path, action))
    assert schema == {
        "type": "object",
        "properties": {
            "text": {"type": "string", "minLength": 1},
            "site": {"type": "string", "pattern": "^[a-z]+$"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 10},
            "verbose": {"type": "boolean"},
            "tags": {"type": "array", "items": {"type": "string"}, "description": "Selected tags"},
        },
        "required": ["text", "site", "verbose", "tags"],
    }
    assert path["parameters"][1]["required"] is True
    assert "description" not in action["parameters"][1]["schema"]
    assert action["requestBody"]["content"]["application/json"]["schema"]["required"] == ["text", "execution_id"]
