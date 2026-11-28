"""Recognize frozen setup tools without loading the optional L5 integration."""

SETUP_PERSONAS = frozenset({"agent-task-l5-setup", "agent-task-gpt-l5-service-setup"})

SETUP_TOOLS = frozenset({"l5_setup.inspect"})


def admitted_setup_tools(task):
    context = task.get("input_payload", {}).get("inputs", {}).get("l5_setup", {})
    discovery = context.get("discovery") if isinstance(context, dict) else None
    return (
        prepared_tools(context)
        if task.get("persona") in SETUP_PERSONAS and isinstance(discovery, dict) and discovery.get("version") in {1, 2, 3}
        else frozenset()
    )


def prepared_tools(context):
    if context.get("discovery", {}).get("version") == 3:
        return (
            SETUP_TOOLS
            if context.get("service_id") == "security"
            and context.get("capability") in {"threat_model", "code_review", "vulnerability_remediation"}
            and not context.get("execution")
            else frozenset()
        )
    return SETUP_TOOLS | (
        {"l5_setup.execute"}
        if context.get("discovery", {}).get("version") == 2 and context.get("execution", {}).get("mode") in {"configure_and_test", "configure_access"}
        else set()
    )


def codex_setup_without_validation(task, grant):
    """Recognize the frozen intrinsic-only SDK contract, never arbitrary tools."""
    from src.agentauth.task_model_input import TASK_MODEL_INPUT_REQUEST_SHAPE
    from src.agentauth.task_responses_contract import TASK_RESPONSES_TRANSPORT

    tools = task.get("tool_grants")
    model = grant.get("model_binding") or {}
    return (
        task.get("persona") == "agent-task-gpt-l5-service-setup"
        and grant.get("persona") == task["persona"]
        and isinstance(tools, list)
        and len(tools) == len(set(tools))
        and set(tools) in ({"l5_setup.inspect"}, {"l5_setup.inspect", "l5_setup.execute"})
        and set(tools) == admitted_setup_tools(task)
        and grant.get("tool_grants") == tools
        and model.get("transport") == TASK_RESPONSES_TRANSPORT
        and model.get("request_shape_version") == TASK_MODEL_INPUT_REQUEST_SHAPE
    )
