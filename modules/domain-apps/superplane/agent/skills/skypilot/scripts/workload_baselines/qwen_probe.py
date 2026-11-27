"""Run inside the original Qwen pod after /v1/models becomes ready.

Print actual responses and create the completion marker only after all cases
pass. The marker lets the finite approved Job stop its own server cleanly.
"""

import json
import os
from pathlib import Path
import urllib.request

MODEL = "Qwen/Qwen3-Coder-30B-A3B-Instruct-FP8"
MARKER = Path("/tmp/adp-model-verification.ok")


def request(path, body=None):
    payload = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        "http://127.0.0.1:8000" + path,
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=120) as response:
        if response.status != 200:
            raise ValueError("Inference HTTP request failed")
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("Inference response exceeded its bound")
    return json.loads(raw)


def validate_models(value):
    if value.get("object") != "list" or not any(
        item.get("id") == MODEL for item in value.get("data", [])
    ):
        raise ValueError("Expected model is not loaded")


def validate_chat(value):
    choices = value.get("choices", [])
    if (
        value.get("model") != MODEL
        or len(choices) != 1
        or value.get("usage", {}).get("completion_tokens", 0) <= 0
    ):
        raise ValueError("No actual chat completion was produced")
    message = choices[0].get("message", {})
    if (
        message.get("role") != "assistant"
        or not isinstance(message.get("content"), str)
        or "def longest_palindrome" not in message["content"]
    ):
        raise ValueError("Chat did not contain the requested Python function")


def validate_tool(value):
    choices = value.get("choices", [])
    if (
        value.get("model") != MODEL
        or len(choices) != 1
        or choices[0].get("finish_reason") != "tool_calls"
    ):
        raise ValueError("Model did not make an actual tool call")
    calls = choices[0].get("message", {}).get("tool_calls", [])
    if (
        len(calls) != 1
        or calls[0].get("type") != "function"
        or calls[0].get("function", {}).get("name") != "calculator"
    ):
        raise ValueError("Expected calculator tool call")
    arguments = json.loads(calls[0]["function"]["arguments"])
    if (
        set(arguments) != {"expression"}
        or not isinstance(arguments["expression"], str)
        or arguments["expression"].replace(" ", "")
        not in {"sqrt(144)", "math.sqrt(144)", "144**0.5", "144**(1/2)"}
    ):
        raise ValueError("Tool arguments did not request the expected calculation")


def main():
    models = request("/v1/models")
    validate_models(models)
    chat = request(
        "/v1/chat/completions",
        {
            "model": MODEL,
            "messages": [
                {
                    "role": "user",
                    "content": "Write a Python function named longest_palindrome that returns the longest palindromic substring.",
                }
            ],
            "max_tokens": 256,
            "temperature": 0,
        },
    )
    validate_chat(chat)
    tool = request(
        "/v1/chat/completions",
        {
            "model": MODEL,
            "messages": [
                {
                    "role": "user",
                    "content": "Use the calculator tool to compute sqrt(144).",
                }
            ],
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": "calculator",
                        "description": "Perform math calculations",
                        "parameters": {
                            "type": "object",
                            "properties": {"expression": {"type": "string"}},
                            "required": ["expression"],
                        },
                    },
                }
            ],
            "tool_choice": "auto",
            "max_tokens": 128,
            "temperature": 0,
        },
    )
    validate_tool(tool)
    result = {
        "model": MODEL,
        "model_list": models,
        "chat": chat,
        "tool_call": tool,
        "passed": True,
    }
    print("ADP_QWEN_RESULT " + json.dumps(result), flush=True)
    descriptor = os.open(
        MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(descriptor, "w") as output:
        output.write(
            json.dumps(
                {
                    "model": MODEL,
                    "cases": ["models", "chat", "tool_call"],
                    "passed": True,
                }
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
