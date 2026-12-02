"""Read back retained Context services without changing their release state."""

import argparse
import json
import re
import subprocess
from pathlib import Path


RETAINED = {"zoekt-webserver": None, "litellm-proxy": "litellm-config",
            "deepwiki": "deepwiki-config"}
IMMUTABLE = re.compile(r"@sha256:[0-9a-f]{64}$")


def observe(namespace, *, include_deepwiki=True, read=None):
    read = read or subprocess.check_output
    result = {}
    for name, config_name in RETAINED.items():
        if name == "deepwiki" and not include_deepwiki:
            optional = read(["kubectl", "get", "deployment", name, "-n", namespace,
                             "--ignore-not-found", "-o", "json"])
            if not optional.strip():
                continue
            deployment = json.loads(optional)
        else:
            deployment = json.loads(read(["kubectl", "get", "deployment", name, "-n", namespace, "-o", "json"]))
        spec = deployment["spec"]
        status = deployment["status"]
        desired = spec.get("replicas", 1)
        if not isinstance(desired, int) or desired < 1 or any(
            status.get(key) != desired for key in ("readyReplicas", "availableReplicas", "updatedReplicas")
        ) or status.get("observedGeneration") != deployment["metadata"].get("generation"):
            raise ValueError(f"Retained {name} deployment is not settled")
        selector = spec["selector"]["matchLabels"]
        labels = ",".join(f"{key}={value}" for key, value in sorted(selector.items()))
        pods = json.loads(read(["kubectl", "get", "pods", "-l", labels, "-n", namespace, "-o", "json"]))["items"]
        images = []
        expected_names = {container["name"] for container in spec["template"]["spec"]["containers"]}
        if len(pods) != desired:
            raise ValueError(f"Retained {name} replicas changed")
        for pod in pods:
            if (any(pod["metadata"].get("labels", {}).get(key) != value for key, value in selector.items())
                    or {container["name"]: container["image"] for container in pod["spec"]["containers"]}
                    != {container["name"]: container["image"] for container in spec["template"]["spec"]["containers"]}):
                raise ValueError(f"Retained {name} pod differs from deployment")
            if not any(condition.get("type") == "Ready" and condition.get("status") == "True"
                   for condition in pod["status"].get("conditions", [])):
                raise ValueError(f"Retained {name} pod is not ready")
            containers = pod["status"].get("containerStatuses", [])
            if {container.get("name") for container in containers} != expected_names or not all(
                container.get("ready") is True and isinstance(container.get("imageID"), str)
                and IMMUTABLE.search(container["imageID"]) for container in containers
            ):
                raise ValueError(f"Retained {name} image is not verified")
            images.append({container["name"]: container["imageID"] for container in containers})
        if any(image != images[0] for image in images[1:]):
            raise ValueError(f"Retained {name} has mixed runtime images")
        config = None
        if config_name:
            config = json.loads(read(["kubectl", "get", "configmap", config_name, "-n", namespace, "-o", "json"]))
            config = {key: config.get(key, {}) for key in ("data", "binaryData")}
        result[name] = {"template": spec["template"], "images": images[0], "config": config}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--record", type=Path, required=True)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--skip-deepwiki", action="store_true")
    args = parser.parse_args()
    observed = observe(args.namespace, include_deepwiki=not args.skip_deepwiki)
    if args.verify:
        if json.loads(args.record.read_text()) != observed:
            raise ValueError("Retained component changed during grouped promotion")
        args.record.unlink()
    else:
        with args.record.open("x") as record:
            json.dump(observed, record, sort_keys=True)


if __name__ == "__main__":
    main()
