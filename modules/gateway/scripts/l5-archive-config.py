#!/usr/bin/env python3
"""Validate explicit L5 archive selection and verify the serving Gateway declaration."""

import argparse
import json
import os
import re
import subprocess
import time


class GatewayNotReadyError(ValueError):
    """Current declaration matches, but Kubernetes has not finished starting it."""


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
    if deployment.get("metadata", {}).get("name") != "bedrockgateway":
        raise ValueError("Gateway archive readback requires the current observed deployment")
    template = container(deployment["spec"]["template"]["spec"], expected)
    active = [pod for pod in pods.get("items", []) if not pod.get("metadata", {}).get("deletionTimestamp")]
    # Check every declaration before classifying readiness as transient. An
    # unready first pod must not hide a changed archive on a later pod.
    for pod in active:
        running = container(pod["spec"], expected)
        if running.get("image") != template.get("image"):
            raise ValueError("Serving Gateway image differs from the current deployment")
    if deployment.get("status", {}).get("observedGeneration", 0) < deployment["metadata"].get("generation", 1):
        raise GatewayNotReadyError("Gateway archive readback requires the current observed deployment")
    if not active:
        raise GatewayNotReadyError("No serving Gateway pods available for archive readback")
    if any(not any(condition.get("type") == "Ready" and condition.get("status") == "True"
                   for condition in pod.get("status", {}).get("conditions", [])) for pod in active):
        raise GatewayNotReadyError("Gateway rollout must settle before archive readback")
    return {"schema_version": 1, "result": "matched", "archive_configured": bool(expected),
            "deployment_generation": deployment["metadata"]["generation"], "ready_pods": len(active),
            "native_qualification": "not_established"}


def verify_current(read, expected, *, settle_seconds=120, clock=time.monotonic, sleep=time.sleep):
    """Wait only for matching pods to become ready; never retry changed authority."""
    selected_bucket(expected)
    if not isinstance(settle_seconds, int) or isinstance(settle_seconds, bool) or not 0 <= settle_seconds <= 600:
        raise ValueError("Gateway settle time must be between 0 and 600 seconds")
    deadline = clock() + settle_seconds
    initial = None
    while True:
        deployment = read("deployment", "bedrockgateway")
        selector = deployment["spec"]["selector"]["matchLabels"]
        if not selector or deployment["spec"]["selector"].get("matchExpressions"):
            raise ValueError("Gateway archive readback requires its exact deployment selector")
        # HPA may change replica count/generation; it cannot change the selected
        # deployment identity, source template or selector during this readback.
        identity = {"uid": deployment["metadata"]["uid"], "template": deployment["spec"]["template"],
                    "selector": deployment["spec"]["selector"]}
        if not identity["uid"]:
            raise ValueError("Gateway deployment identity is missing")
        if initial is None:
            initial = json.dumps(identity, sort_keys=True)
        elif json.dumps(identity, sort_keys=True) != initial:
            raise ValueError("Gateway deployment changed during archive readback")
        pods = read("pods", "-l", ",".join(f"{key}={value}" for key, value in sorted(selector.items())))
        try:
            return verify(deployment, pods, expected)
        except GatewayNotReadyError:
            remaining = deadline - clock()
            if remaining <= 0:
                raise
            sleep(min(5, remaining))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["validate", "verify"])
    parser.add_argument("--namespace", default="adp-gateway")
    parser.add_argument("--settle-seconds", type=int, default=120)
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

        print(json.dumps(verify_current(read, value, settle_seconds=args.settle_seconds)))
    except (ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
