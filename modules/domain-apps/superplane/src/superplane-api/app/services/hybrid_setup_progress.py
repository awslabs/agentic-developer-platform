"""Read-only setup milestones from the original execution receipts."""


def snapshot(meta, observations, node_count, *, routed):
    requests = {item["action"]: item for item in observations}
    nodes = []
    for index in range(node_count):
        key = str(index)
        steps = meta.get("steps", {})
        route = meta.get("pod_routes", {}).get(key, {})
        node = meta.get("nodes", {}).get(key, {})
        phase = "ready"
        current = {}
        for action in (
            "launch",
            *(
                f"{name}-{index}"
                for name in (
                    "wireguard-node",
                    "wireguard-gateway",
                    "join-node",
                    "finalize-node",
                )
            ),
        ):
            current = requests.get(action, {})
            if current.get("observed") is not True:
                phase = action
                break
        if phase.startswith("finalize-node-") and current.get("status") == "SUCCEEDED":
            if not steps.get(phase, {}).get("node_prepared"):
                phase = "node_labels_and_certificates"
            elif routed and not route.get("binding"):
                phase = "waiting_for_pod_range"
            elif routed and not route.get("request_id"):
                phase = "submitting_gateway_pod_route"
            elif routed and not route.get("configured"):
                phase = "waiting_for_gateway_pod_route"
            else:
                phase = "verifying_node_and_gpu"
        nodes.append(
            {
                "index": index,
                "phase": phase,
                "request_id": current.get("request_id"),
                "provider_status": current.get("status"),
                "node_name": node.get("name"),
                "node_ready": node.get("ready", False),
                "gpus": node.get("gpus", 0),
                "pod_cidr": route.get("binding", {}).get("pod_cidr"),
                "pod_route_request_id": route.get("request_id"),
                "pod_route_configured": route.get("configured", False)
                if routed
                else None,
            }
        )
    teardown = any(
        name == "down" or name.startswith("cleanup-node-") for name in requests
    )
    return {
        "ready": bool(nodes)
        and not teardown
        and all(n["phase"] == "ready" for n in nodes),
        "nodes": nodes,
    }
