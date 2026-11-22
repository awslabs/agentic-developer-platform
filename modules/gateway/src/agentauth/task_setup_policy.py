"""Recognize frozen setup tools without loading the optional L5 integration."""

SETUP_TOOLS = frozenset({"l5_setup.inspect"})


def admitted_setup_tools(task):
    context = task.get("input_payload", {}).get("inputs", {}).get("l5_setup", {})
    discovery = context.get("discovery") if isinstance(context, dict) else None
    return (
        SETUP_TOOLS if task.get("persona") == "agent-task-l5-setup" and isinstance(discovery, dict) and discovery.get("version") == 1 else frozenset()
    )
