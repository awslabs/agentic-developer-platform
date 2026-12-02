#!/usr/bin/env python3
"""Render protected Transform references and verify the serving declaration."""

import argparse
import json
import os
import re
import subprocess

BUCKET = "L5_TRANSFORM_ARTIFACT_BUCKET"
REFERENCES = {
    "L5_TRANSFORM_QUALIFICATION_REF": "l5/transform/qualification/catalog.json",
    "L5_TRANSFORM_OPERATOR_CANDIDATE_REF": "l5/transform/qualification/operator-candidate.json",
}


def selected(environ):
    bucket = environ.get("ADP_" + BUCKET, "")
    if not isinstance(bucket, str) or (
        bucket and (not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket) or ".." in bucket or re.fullmatch(r"[0-9]+(?:\.[0-9]+){3}", bucket))
    ):
        raise ValueError("Transform artifact bucket must name one existing private bucket or remain empty")
    result = {BUCKET: bucket}
    for name, key in REFERENCES.items():
        raw = environ.get("ADP_" + name, "")
        if raw == "":
            result[name] = ""
            continue
        try:
            if not isinstance(raw, str) or len(raw) > 4096:
                raise ValueError()
            ref = json.loads(raw)
            if (
                not isinstance(ref, dict)
                or set(ref) != {"bucket", "key", "version", "sha256"}
                or not bucket
                or ref["bucket"] != bucket
                or ref["key"] != key
                or any(not isinstance(value, str) for value in ref.values())
                or ref["version"] == "null"
                or not re.fullmatch(r"[A-Za-z0-9_.+/=-]{1,1024}", ref["version"])
                or not re.fullmatch(r"[a-f0-9]{64}", ref["sha256"])
            ):
                raise ValueError()
        except (ValueError, TypeError):
            raise ValueError(f"{name} requires the exact private key, bucket, immutable version and SHA-256") from None
        # Every string is constrained above. Compact JSON is safe inside the
        # template's single-quoted YAML and the renderer's | sed delimiter.
        result[name] = json.dumps(ref, sort_keys=True, separators=(",", ":"))
    return result


def container(document, expected):
    containers = [item for item in document.get("containers", []) if item.get("name") == "bedrockgateway"]
    if len(containers) != 1:
        raise ValueError("Transform readback requires the exact Gateway application container")
    for name, value in expected.items():
        entries = [entry for entry in containers[0].get("env", []) if entry.get("name") == name]
        # Kubernetes omits an empty value, but the explicit declaration remains.
        if len(entries) != 1 or "valueFrom" in entries[0] or entries[0].get("value", "") != value:
            raise ValueError("Serving Gateway Transform declaration differs from protected configuration")
    return containers[0]


def verify(deployment, pods, expected):
    if deployment.get("metadata", {}).get("name") != "bedrockgateway" or deployment.get("status", {}).get("observedGeneration", 0) < deployment[
        "metadata"
    ].get("generation", 1):
        raise ValueError("Transform readback requires the current observed Gateway deployment")
    template = container(deployment["spec"]["template"]["spec"], expected)
    active = [pod for pod in pods.get("items", []) if not pod.get("metadata", {}).get("deletionTimestamp")]
    if not active:
        raise ValueError("No serving Gateway pods available for Transform readback")
    for pod in active:
        actual = container(pod["spec"], expected)
        if actual.get("image") != template.get("image") or not any(
            condition.get("type") == "Ready" and condition.get("status") == "True" for condition in pod.get("status", {}).get("conditions", [])
        ):
            raise ValueError("Gateway rollout must settle before Transform readback")
    return {
        "schema_version": 1,
        "result": "matched",
        "configured": {name: bool(value) for name, value in expected.items()},
        "deployment_generation": deployment["metadata"]["generation"],
        "ready_pods": len(active),
        "native_qualification": "not_established",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["validate", "verify"])
    parser.add_argument("--field", choices=[BUCKET, *REFERENCES])
    parser.add_argument("--namespace", default="adp-gateway")
    args = parser.parse_args()
    try:
        values = selected(os.environ)
        if args.action == "validate":
            if args.field is None:
                raise ValueError("Select the exact Transform deployment field")
            print(values[args.field])
            return
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", args.namespace):
            raise ValueError("Invalid Gateway namespace")

        def read(resource, *extra):
            response = subprocess.run(
                ["kubectl", "--request-timeout=30s", "-n", args.namespace, "get", resource, *extra, "-o", "json"],
                text=True,
                capture_output=True,
                timeout=40,
            )
            if response.returncode:
                raise ValueError("Gateway Transform declaration readback is unavailable")
            return json.loads(response.stdout)

        deployment = read("deployment", "bedrockgateway")
        selector = deployment["spec"]["selector"]["matchLabels"]
        if not selector or deployment["spec"]["selector"].get("matchExpressions"):
            raise ValueError("Transform readback requires the exact Gateway deployment selector")
        pods = read("pods", "-l", ",".join(f"{key}={value}" for key, value in sorted(selector.items())))
        print(json.dumps(verify(deployment, pods, values)))
    except (ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()
