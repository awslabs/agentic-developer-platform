"""The deployed Task catalogue admits native developer tools without report drift."""

import json
from pathlib import Path

import pytest

from src.agentauth.task_harness import TaskHarnessError, freeze_harness
from src.agentauth.task_model_binding import TASK_RESPONSES_TOOLS_REQUEST_SHAPE
from src.agentauth.task_tool_policy import freeze_tools

ROOT = Path(__file__).resolve().parents[4]
CATALOGUE = ROOT / "modules/gateway/src/agentauth/codex-task-catalogue.json"
TOOLS = [
    "repository.read",
    "repository.list",
    "repository.write",
    "repository.commit",
    "repository.state",
    "validation.run",
    "change.create",
]


def test_production_developer_catalogue_and_existing_reports():
    catalogue = json.loads(CATALOGUE.read_text())
    existing = json.loads(
        (CATALOGUE.parent / "codex-github-catalogue.json").read_text()
    )
    report_count = len(existing["snapshots"])
    assert catalogue["snapshots"][:report_count] == existing["snapshots"]
    task_definitions = [
        json.loads(snapshot["definition"])
        for snapshot in catalogue["snapshots"][report_count:]
    ]
    assert [definition["key"] for definition in task_definitions] == [
        "gpt-developer",
        "gpt-l5-service-setup",
    ]
    assert [tool["permission"] for tool in catalogue["tools"]] == [
        "l5_setup.inspect",
        "l5_setup.execute",
        *TOOLS[:-1],
        "release.inspect",
        "release.dispatch",
        TOOLS[-1],
    ]
    policy = {
        "allowed_personas": ["agent-task-gpt-developer"],
        "allowed_tools": TOOLS,
        "limits": {"max_duration_minutes": 120},
    }
    model = {
        "model_id": "openai.gpt-6-sol",
        "transport": "openai_responses",
        "invocability_verified": True,
        "request_shape_version": TASK_RESPONSES_TOOLS_REQUEST_SHAPE,
    }
    arguments = dict(
        persona="agent-task-gpt-developer",
        model_binding=model,
        limits={"deadline_at": "2026-11-12T12:00:00Z", "max_turns": 400},
        service_policy=policy,
        env={"ADP_CODEX_PERSONA_CATALOG_FILE": str(CATALOGUE)},
    )
    # Missing deployment permission means deny; owner policy alone is insufficient.
    assert freeze_tools("agent-task-gpt-developer", policy, env={}) == ()
    grants = freeze_tools(
        "agent-task-gpt-developer",
        policy,
        env={"ADP_TASK_PERSONA_TOOLS": json.dumps({"agent-task-gpt-developer": TOOLS})},
    )
    value = freeze_harness(**arguments, tool_grants=grants)
    assert (
        json.loads(value["snapshot"]["definition"])["completionPolicy"]
        == "validated-change"
    )
    assert {tool["permission"] for tool in value["tools"]} == set(TOOLS)
    assert not {"actions.read", "actions.write"} & set(
        value["policy"]["capabilityLayers"]["runtime"]
    )
    assert "change.merge" not in value["policy"]["capabilityLayers"]["runtime"]
    with pytest.raises(TaskHarnessError):
        freeze_harness(
            **arguments,
            tool_grants=tuple(tool for tool in grants if tool != "validation.run"),
        )
