#!/usr/bin/env python3
"""Validate explicit L5 archive selection and verify the serving Gateway declaration."""

import argparse
import json
import os
import re
import subprocess


def selected_bucket(value):
    if not isinstance(value, str) or (value and not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", value)):
        raise ValueError("ADP_L5_ARCHIVE_BUCKET must name one existing private L5 archive or remain empty")
    return value


def container(document, expected):
    containers = [item for item in document.get("containers", []) if item.get("name") == "bedrockgateway"]
    if len(containers) != 1:
        raise ValueError("Gateway archive readback requires its exact application container")
    entries = [item for item in containers[0].get("env", []) if item.get("name") == "L5_ARCHIVE_BUCKET"]
    # Kubernetes omits the default empty string from EnvVar JSON readback.
    if len(entries) != 1 or "valueFrom" in entries[0] or entries[0].get("value", "") != expected:
        raise ValueError("Serving Gateway archive selection differs from the protected configuration")
    return containers[0]


def verify(deployment, pods, expected):
    selected_bucket(expected)
    if (deployment.get("metadata", {}).get("name") != "bedrockgateway"
            or deployment.get("status", {}).get("observedGeneration", 0) < deployment["metadata"].get("generation", 1)):
        raise ValueError("Gateway archive readback requires the current observed deployment")
    template = container(deployment["spec"]["template"]["spec"], expected)
    active = [pod for pod in pods.get("items", []) if not pod.get("metadata", {}).get("deletionTimestamp")]
    if not active:
        raise ValueError("No serving Gateway pods available for archive readback")
    for pod in active:
        running = container(pod["spec"], expected)
        if (running.get("image") != template.get("image")
                or not any(condition.get("type") == "Ready" and condition.get("status") == "True"
                           for condition in pod.get("status", {}).get("conditions", []))):
            raise ValueError("Gateway rollout must settle before archive readback")
    return {"schema_version": 1, "result": "matched", "archive_configured": bool(expected),
            "deployment_generation": deployment["metadata"]["generation"], "ready_pods": len(active),
            "native_qualification": "not_established"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["validate", "verify"])
    parser.add_argument("--namespace", default="adp-gateway")
    args = parser.parse_args()
    try:
        value = selected_bucket(os.environ.get("ADP_L5_ARCHIVE_BUCKET", ""))
        if args.action == "validate":
            print(value)
            return
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", args.namespace):
            raise ValueError("Invalid Gateway namespace")

        def read(resource, *extra):
            output = subprocess.run(["kubectl", "--request-timeout=30s", "-n", args.namespace,
                                     "get", resource, *extra, "-o", "json"], capture_output=True, text=True, timeout=40)
            if output.returncode:
                raise ValueError("Gateway archive deployment readback is unavailable")
            return json.loads(output.stdout)

        deployment = read("deployment", "bedrockgateway")
        selector = deployment["spec"]["selector"]["matchLabels"]
        if not selector or deployment["spec"]["selector"].get("matchExpressions"):
            raise ValueError("Gateway archive readback requires its exact deployment selector")
        pods = read("pods", "-l", ",".join(f"{key}={value}" for key, value in sorted(selector.items())))
        print(json.dumps(verify(deployment, pods, value)))
    except (ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
