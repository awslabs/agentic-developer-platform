"""Recognize frozen setup tools without loading the optional L5 integration."""

SETUP_PERSONAS = frozenset({"agent-task-l5-setup", "agent-task-gpt-l5-service-setup"})

SETUP_TOOLS = frozenset({"l5_setup.inspect"})


def admitted_setup_tools(task):
    context = task.get("input_payload", {}).get("inputs", {}).get("l5_setup", {})
    discovery = context.get("discovery") if isinstance(context, dict) else None
    return (
        prepared_tools(context)
        if task.get("persona") in SETUP_PERSONAS and isinstance(discovery, dict) and discovery.get("version") in {1, 2}
        else frozenset()
    )


def prepared_tools(context):
    return SETUP_TOOLS | (
        {"l5_setup.execute"}
        if context.get("discovery", {}).get("version") == 2 and context.get("execution", {}).get("mode") == "configure_and_test"
        else set()
    )
