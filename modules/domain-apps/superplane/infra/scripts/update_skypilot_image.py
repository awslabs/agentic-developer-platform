"""Update existing SkyPilot containers with optimistic concurrency checks.

The workflow validates the requested image against the reviewed release lock
before invoking this helper. It does not create infrastructure or change RBAC.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess


def update(
    namespace,
    image,
    dry_run=False,
    run=subprocess.run,
    transport_image=None,
    bootstrap_source=None,
    nebius_guard_source=None,
):
    if nebius_guard_source is not None and bootstrap_source is None:
        raise ValueError("Nebius guard maintenance requires bootstrap source")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", namespace):
        raise ValueError("invalid namespace")
    if not re.fullmatch(r"[^\s@]+@sha256:[0-9a-f]{64}", image):
        raise ValueError("image must be digest-pinned")
    if transport_image and not re.fullmatch(
        r"[^\s@]+@sha256:[0-9a-f]{64}", transport_image
    ):
        raise ValueError("transport image must be digest-pinned")
    base = ["kubectl", "-n", namespace]

    def command(args):
        return run(base + args, check=True, text=True, capture_output=True)

    current = json.loads(
        command(["get", "deployment/skypilot-api", "-o", "json"]).stdout
    )
    containers = current["spec"]["template"]["spec"]["containers"]
    indices = [i for i, c in enumerate(containers) if c["name"] == "skypilot-api"]
    if len(indices) != 1:
        raise ValueError("existing deployment must contain one skypilot-api container")
    path = f"/spec/template/spec/containers/{indices[0]}/image"
    previous = containers[indices[0]]["image"]
    patch = [
        {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": current["metadata"]["resourceVersion"],
        },
        {"op": "test", "path": path, "value": previous},
        {"op": "replace", "path": path, "value": image},
    ]
    transport_changes = []
    if transport_image:
        transport = [
            i
            for i, c in enumerate(containers)
            if c["name"] == "authenticated-transport"
        ]
        if len(transport) != 1:
            raise ValueError(
                "existing deployment must contain one authenticated-transport container"
            )
        transport_path = f"/spec/template/spec/containers/{transport[0]}/image"
        transport_previous = containers[transport[0]]["image"]
        transport_changes = [
            {"op": "test", "path": transport_path, "value": transport_previous},
            {"op": "replace", "path": transport_path, "value": transport_image},
        ]
        patch.extend(transport_changes)
    args = [
        "patch",
        "deployment/skypilot-api",
        "--type=json",
        "-p",
        json.dumps(patch),
        "-o",
        "json",
    ]
    if dry_run:
        args.append("--dry-run=server")
    bootstrap = None
    if bootstrap_source is not None:
        # These are executable bootstrap files, not provider configuration or
        # credentials. Keep the same key mapping as installation.manifests.
        source = Path(bootstrap_source)
        files = {
            "sitecustomize.py": source / "skypilot_runtime.py",
            "bootstrap.py": source / "skypilot_bootstrap.py",
        }
        wanted = {key: path.read_text() for key, path in files.items()}
        if nebius_guard_source is not None:
            wanted["skypilot_nebius_guard.py"] = Path(nebius_guard_source).read_text()
        for key, text in wanted.items():
            compile(text, key, "exec")
        volumes = current["spec"]["template"]["spec"].get("volumes", [])
        mounts = containers[indices[0]].get("volumeMounts", [])
        names = {
            m["name"] for m in mounts if m.get("mountPath") == "/skypilot-bootstrap"
        }
        if not any(
            v["name"] in names
            and v.get("configMap", {}).get("name") == "skypilot-config"
            for v in volumes
        ):
            raise ValueError(
                "deployment does not use the installed bootstrap ConfigMap"
            )
        config = json.loads(
            command(["get", "configmap/skypilot-config", "-o", "json"]).stdout
        )
        data = config.get("data", {})
        if not all(key in data for key in wanted):
            raise ValueError("existing bootstrap source keys are required")
        changed = {key: value for key, value in wanted.items() if data[key] != value}
        guard_with_transport_rollout = (
            set(changed) == {"skypilot_nebius_guard.py"}
            and transport_image is not None
            and transport_image != transport_previous
        )
        if changed and previous == image and not guard_with_transport_rollout:
            raise ValueError(
                "bootstrap source changes require a new qualified SkyPilot image; "
                "a guard-only update may accompany a qualified transport rollout"
            )
        if changed:
            source_patch = [
                {
                    "op": "test",
                    "path": "/metadata/uid",
                    "value": config["metadata"]["uid"],
                },
                {
                    "op": "test",
                    "path": "/metadata/resourceVersion",
                    "value": config["metadata"]["resourceVersion"],
                },
                {"op": "test", "path": "/data", "value": data},
                *[
                    {"op": "replace", "path": "/data/" + key, "value": value}
                    for key, value in changed.items()
                ],
            ]
            source_args = [
                "patch",
                "configmap/skypilot-config",
                "--type=json",
                "-p",
                json.dumps(source_patch),
                "-o",
                "json",
            ]
            if dry_run:
                source_args.append("--dry-run=server")
            command(source_args)
        # Source must be qualified against both retained and selected images.
        # It remains installed if the image update fails. The native-placement
        # capability stays unavailable until a compatible image is running.
        bootstrap = {
            key: hashlib.sha256(value.encode()).hexdigest()
            for key, value in wanted.items()
        }
    applied = json.loads(command(args).stdout)
    if not dry_run:
        try:
            command(["rollout", "status", "deployment/skypilot-api", "--timeout=300s"])
        except subprocess.CalledProcessError:
            # Refuse to overwrite a later deployment or another operator's image.
            rollback = [
                {
                    "op": "test",
                    "path": "/metadata/generation",
                    "value": applied["metadata"]["generation"],
                },
                {"op": "test", "path": path, "value": image},
                {"op": "replace", "path": path, "value": previous},
            ]
            if transport_changes:
                rollback.extend(
                    [
                        {
                            "op": "test",
                            "path": transport_path,
                            "value": transport_image,
                        },
                        {
                            "op": "replace",
                            "path": transport_path,
                            "value": transport_previous,
                        },
                    ]
                )
            command(
                [
                    "patch",
                    "deployment/skypilot-api",
                    "--type=json",
                    "-p",
                    json.dumps(rollback),
                ]
            )
            command(["rollout", "status", "deployment/skypilot-api", "--timeout=300s"])
            raise
    if bootstrap is not None and not dry_run:
        observed = json.loads(
            command(["get", "configmap/skypilot-config", "-o", "json"]).stdout
        )
        if observed["metadata"]["uid"] != config["metadata"]["uid"] or any(
            observed.get("data", {}).get(key) != value for key, value in wanted.items()
        ):
            raise RuntimeError("SkyPilot bootstrap source changed during rollout")
    return {
        "namespace": namespace,
        "deployment": "skypilot-api",
        "previous_image": previous,
        "image": image,
        "transport_image": transport_image,
        "bootstrap_sha256": bootstrap,
        "dry_run": dry_run,
        "rollout_verified": not dry_run,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--namespace", required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--transport-image")
    parser.add_argument(
        "--nebius-guard-source",
        help="Reviewed optional Nebius guard file to update in the existing bootstrap ConfigMap.",
    )
    parser.add_argument(
        "--bootstrap-source",
        help="Reviewed installation directory; updates only bootstrap.py and sitecustomize.py. Source is retained if image rollout fails.",
    )
    args = parser.parse_args()
    print(
        json.dumps(
            update(
                args.namespace,
                args.image,
                args.dry_run,
                transport_image=args.transport_image,
                bootstrap_source=args.bootstrap_source,
                nebius_guard_source=args.nebius_guard_source,
            )
        )
    )
