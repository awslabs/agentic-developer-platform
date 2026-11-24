"""Recognize the approved AWS registration path independently of purchase mode."""

import json


def is_registered_aws_request(parameters):
    mode = parameters.get("registered_spot")
    if mode not in ("true", "false"):
        return False
    # Existing Spot records predate native placement and remain byte-compatible.
    if mode == "true":
        try:
            plan = json.loads(parameters.get("controller_plan", "{}"))
            native = plan.get("aws_native_placement")
            return native is None or native.get("spot", True) is True
        except (AttributeError, TypeError, ValueError):
            return False
    try:
        plan = json.loads(parameters["controller_plan"])
        native = plan["aws_native_placement"]
        return (
            parameters.get("provider") == "aws"
            and parameters.get("registered_execution_mode") == "issue-agent"
            and parameters.get("registered_bootstrap") == "skypilot-hybrid"
            and type(plan["version"]) is int
            and plan["version"] == 4
            and type(native["version"]) is int
            and native["version"] == 1
            and native.get("spot") is False
        )
    except (KeyError, TypeError, ValueError):
        return False
