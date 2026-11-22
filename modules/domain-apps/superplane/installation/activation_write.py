"""Conditional native activation deltas, shared by activation and rollback."""

import copy
import json

from .config import LABEL, digest, require
from .lifecycle_worker import projection_matches


FLAGS = {"SUPERPLANE_OPERATION_DISPATCH_ENABLED", "SUPERPLANE_MANAGEMENT_ONLY"}
ANNOTATIONS = {"autoscaling.keda.sh/paused", "adp.aws-e.io/preparation-only"}


def identity(doc):
    return doc["kind"], doc["metadata"].get("namespace"), doc["metadata"]["name"]


def canonical(doc):
    doc = copy.deepcopy(doc)
    for key in (
        "uid",
        "resourceVersion",
        "managedFields",
        "creationTimestamp",
        "generation",
    ):
        doc["metadata"].pop(key, None)
    doc.pop("status", None)
    if doc["kind"] == "Deployment":
        pod = doc["spec"]["template"]["spec"]
        for container in pod["containers"]:
            defaults = {
                "terminationMessagePath": "/dev/termination-log",
                "terminationMessagePolicy": "File",
                "resources": {},
            }
            image = container.get("image", "")
            defaults["imagePullPolicy"] = (
                "Always"
                if "@" not in image
                and (":" not in image.rsplit("/", 1)[-1] or image.endswith(":latest"))
                else "IfNotPresent"
            )
            for key, default in defaults.items():
                if container.get(key) == default:
                    container.pop(key, None)
            for port in container.get("ports", []):
                if port.get("protocol") == "TCP":
                    port.pop("protocol")
            for mount in container.get("volumeMounts", []):
                if mount.get("readOnly") is False:
                    mount.pop("readOnly")
            if "env" in container:
                entries = container["env"]
                require(
                    len({v["name"] for v in entries}) == len(entries)
                    and not any("$(" in v.get("value", "") for v in entries),
                    "Activation environment order is not independent",
                )
                container["env"] = sorted(entries, key=lambda value: value["name"])
        for volume in pod.get("volumes", []):
            for kind in ("secret", "configMap", "projected"):
                if volume.get(kind, {}).get("defaultMode") == 420:
                    volume[kind].pop("defaultMode")
    return doc


def fields(doc):
    """Return only the closed set of fields native activation owns."""
    kind, _, name = identity(doc)
    if kind == "Deployment" and name == "superplane-api":
        containers = doc["spec"]["template"]["spec"]["containers"]
        index = next(n for n, c in enumerate(containers) if c["name"] == name)
        values = containers[index]["env"]
        selected = {
            f"/spec/template/spec/containers/{index}/env/{n}/value": v["value"]
            for n, v in enumerate(values)
            if v["name"] in FLAGS and set(v) == {"name", "value"}
        }
        require(
            len(selected) == 2 and set(selected.values()) == {"true", "false"},
            "Invalid API activation flags",
        )
        return selected
    if kind == "ScaledJob" and name == "superplane-paid-worker":
        annotations = doc["metadata"].get("annotations", {})
        require(
            annotations.get("autoscaling.keda.sh/paused") in {"true", "false"},
            "Invalid worker pause flag",
        )
        return {
            **{
                "/metadata/annotations/" + key.replace("/", "~1"): annotations[key]
                for key in ANNOTATIONS
                if key in annotations
            },
            "/spec/maxReplicaCount": doc["spec"]["maxReplicaCount"],
        }
    if kind == "NetworkPolicy" and name == "superplane-paid-worker-preparation-deny":
        return {"/spec/egress": doc["spec"].get("egress", [])}
    require(
        (kind, name)
        in {
            ("ServiceAccount", "superplane-paid-worker"),
            ("ConfigMap", "superplane-paid-worker-config"),
            ("TriggerAuthentication", "superplane-paid-worker-queue-observer"),
        },
        "Unreviewed native activation object",
    )
    return {}


def parent(doc, path):
    parts = [v.replace("~1", "/").replace("~0", "~") for v in path.split("/")[1:]]
    value = doc
    for part in parts[:-1]:
        value = value[int(part)] if isinstance(value, list) else value[part]
    return value, parts[-1]


def stripped(doc):
    doc = canonical(doc)
    for path in fields(doc):
        target, name = parent(doc, path)
        target.pop(name, None)
    return doc


def align_environment(installer, wanted, actual):
    """Keep the legacy readiness comparison aligned to proven equivalent order."""
    if wanted["kind"] != "Deployment":
        return
    observed = {c["name"]: c for c in actual["spec"]["template"]["spec"]["containers"]}
    for doc in [wanted, *getattr(installer, "docs", [])]:
        if identity(doc) == identity(wanted):
            for container in doc["spec"]["template"]["spec"]["containers"]:
                if "env" in container:
                    container["env"] = copy.deepcopy(observed[container["name"]]["env"])


def apply(installer, previous, desired):
    """Do not issue SSA after a conditional patch; Update and Apply can conflict."""
    require(
        installer.receipt.get("remote_lock"),
        "Native activation requires installer lock",
    )
    before = {identity(doc): doc for doc in previous}
    require(
        len(before) == len(previous) == len(desired)
        and set(before) == {identity(doc) for doc in desired},
        "Activation object set changed",
    )
    for wanted in desired:
        prior = before[identity(wanted)]
        require(
            stripped(prior) == stripped(wanted),
            "Activation changes unreviewed configuration",
        )
        actual = installer.existing(wanted)
        require(
            actual is not None
            and actual["metadata"].get("labels", {}).get(LABEL) == installer.owner
            and actual["metadata"].get("uid")
            and actual["metadata"].get("resourceVersion")
            and not actual["metadata"].get("deletionTimestamp"),
            "Native activation object identity unavailable",
        )
        current = canonical(actual)
        require(
            any(projection_matches(current, canonical(doc)) for doc in (prior, wanted)),
            "Native activation object differs from reviewed states",
        )
        if wanted["kind"] == "ConfigMap":
            require(
                actual.get("data") == wanted.get("data")
                and not actual.get("binaryData"),
                "Native configuration has unreviewed values",
            )
        # Canonical environment ordering keeps path indices stable for comparison;
        # use the live order for patches so unrelated environment entries do not move.
        target = copy.deepcopy(actual)
        if wanted["kind"] == "Deployment":
            by_name = {
                v["name"]: v
                for c in wanted["spec"]["template"]["spec"]["containers"]
                if c["name"] == "superplane-api"
                for v in c["env"]
            }
            for c in target["spec"]["template"]["spec"]["containers"]:
                if c["name"] == "superplane-api":
                    for v in c["env"]:
                        if v["name"] in FLAGS:
                            v["value"] = by_name[v["name"]]["value"]
            goal = fields(target)
        else:
            goal = fields(wanted)
        old = fields(actual)
        changes = []
        for path in sorted(old.keys() | goal.keys()):
            container, key = parent(actual, path)
            exists = key in container
            if path in goal and exists and container[key] == goal[path]:
                continue
            if exists:
                changes.append({"op": "test", "path": path, "value": container[key]})
            changes.append(
                {"op": "remove", "path": path}
                if path not in goal
                else {
                    "op": "replace" if exists else "add",
                    "path": path,
                    "value": goal[path],
                }
            )
        if not changes:
            align_environment(installer, wanted, actual)
            continue
        if installer.receipt.get("promotion"):
            from .release_fence import ReleaseFence

            ReleaseFence(installer).guard()
        metadata = actual["metadata"]
        patch = [
            {"op": "test", "path": "/metadata/" + key, "value": metadata[key]}
            for key in ("uid", "resourceVersion")
        ] + changes
        receipt = {
            "kind": wanted["kind"],
            "name": metadata["name"],
            "uid": metadata["uid"],
            "before_sha256": digest(current),
            "desired_sha256": digest(canonical(wanted)),
            "state": "pending",
        }
        installer.receipt.setdefault("native_activation_writes", []).append(receipt)
        installer.save()
        installer.kube(
            "patch",
            wanted["kind"],
            metadata["name"],
            "-n",
            metadata["namespace"],
            "--type=json",
            "--field-manager=superplane-installer",
            "-p",
            json.dumps(patch),
        )
        observed = installer.existing(wanted)
        require(
            observed["metadata"]["uid"] == metadata["uid"]
            and projection_matches(canonical(observed), canonical(wanted)),
            "Native activation write differs from reviewed projection",
        )
        align_environment(installer, wanted, observed)
        receipt["state"] = "verified"
        installer.save()
