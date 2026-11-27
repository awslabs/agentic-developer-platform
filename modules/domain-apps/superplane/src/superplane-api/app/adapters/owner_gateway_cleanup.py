"""Observe a real operator cleanup receipt without inventing a native plan step."""

import json
from datetime import datetime

from app.services.nebius_execution import gateway_command, require


def invocation_time(value):
    require(isinstance(value, str) and value, "Gateway command chronology unavailable")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        require(False, "Gateway command chronology invalid")
    require(
        result.tzinfo is not None, "Gateway command chronology must include timezone"
    )
    return result


async def observed_cleanup(provider, resource):
    original = resource.provider_reference.rsplit("/", 1)[1]
    matches = [
        (action, step)
        for action, step in provider.meta.get("steps", {}).items()
        if action.startswith("wireguard-gateway-")
        and step.get("request_id") == original
    ]
    require(len(matches) == 1, "Original gateway binding unavailable")
    action, step = matches[0]
    index = int(action.rsplit("-", 1)[1])
    gateway = provider.plan.hybrid["gateway"]["instance_id"]
    command, payload = gateway_command(
        provider.plan, provider.scope, provider.meta, index, remove=True
    )
    require(
        step.get("gateway_instance_id") == gateway
        and step.get("node_public_key") == payload["node_public_key"],
        "Original gateway cleanup target changed",
    )
    applied = await provider.aws(
        "ssm", "get_command_invocation", CommandId=original, InstanceId=gateway
    )
    require(
        applied.get("CommandId") == original
        and applied.get("InstanceId") == gateway
        and applied.get("Status") == "Success"
        and applied.get("ResponseCode") == 0,
        "Original gateway apply receipt unavailable",
    )
    applied_end = invocation_time(applied.get("ExecutionEndDateTime"))
    expected = {"commands": [command], "executionTimeout": ["120"]}
    token, seen = None, set()
    # SSM returns the exact submitted parameters; neither a matching comment nor
    # successful free-text output alone proves the approved peer was removed.
    for _ in range(20):
        response = await provider.aws(
            "ssm",
            "list_commands",
            InstanceId=gateway,
            Filters=[{"key": "DocumentName", "value": "AWS-RunShellScript"}],
            MaxResults=50,
            **({"NextToken": token} if token else {}),
        )
        require(
            isinstance(response.get("Commands"), list),
            "Gateway receipt listing incomplete",
        )
        for item in response["Commands"]:
            if (
                item.get("DocumentName") != "AWS-RunShellScript"
                or item.get("InstanceIds") != [gateway]
                or item.get("Targets")
                or item.get("Parameters") != expected
                or item.get("Status") != "Success"
            ):
                continue
            invocation = await provider.aws(
                "ssm",
                "get_command_invocation",
                CommandId=item["CommandId"],
                InstanceId=gateway,
            )
            require(
                invocation.get("CommandId") == item["CommandId"]
                and invocation.get("InstanceId") == gateway,
                "Gateway receipt identity changed",
            )
            if (
                invocation.get("Status") != "Success"
                or invocation.get("ResponseCode") != 0
            ):
                continue
            # An earlier successful removal cannot prove absence if the original
            # apply completed afterward. Both timestamps come from exact SSM
            # invocations, never command comments or operator-supplied output.
            if invocation_time(invocation.get("ExecutionStartDateTime")) < applied_end:
                continue
            output = invocation.get("StandardOutputContent", "")
            require(
                isinstance(output, str) and len(output) <= 16384,
                "Gateway receipt output invalid",
            )
            if json.loads(output) == {
                "status": "gateway-peer-removed",
                "shared_gateway_preserved": True,
            }:
                return True
        token = response.get("NextToken")
        if not token:
            return False
        require(token not in seen, "Gateway receipt pagination repeated")
        seen.add(token)
    require(False, "Gateway receipt listing did not complete")
