"""Compose admitted serving children without changing their capacity ownership.

The API calls this with persisted parent identity and server-rendered child
workloads. This module grants no authority and never accepts a caller's labels
as evidence of admission. Native child operations still own capacity cleanup.
"""

from copy import deepcopy
import hashlib
import json
import re
import uuid

from harness_jobs.identity import OperationRefused

GROUP_LABEL = "superplane.io/capacity-group"
WORKSPACE_LABEL = "superplane.io/workspace"
FINGERPRINT_ANNOTATION = "superplane.io/group-workload-sha256"


def _refuse(message):
    raise OperationRefused(message)


def _uuid(value):
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        _refuse("group ownership requires canonical UUIDs")
    return value


def _serving(target, objects):
    if not isinstance(objects, (list, tuple)) or len(objects) != 2:
        _refuse("group child requires its approved Deployment and Service")
    deployment, service = objects
    if deployment.get("kind") != "Deployment" or service.get("kind") != "Service":
        _refuse("capacity groups support serving workloads only")
    if any(x["metadata"]["namespace"] != target["namespace"] for x in objects):
        _refuse("group child namespace differs")
    if service["spec"].get("type") != "ClusterIP":
        _refuse("group serving endpoint must remain private")
    pod = deployment["spec"]["template"]["spec"]
    if len(pod["containers"]) != 1:
        _refuse("group child requires one approved serving container")
    return deployment, service, pod


def workload_fingerprint(target, workload_objects):
    """Bind runtime, model argv, auth and private protocol, excluding placement.

    CPU/memory/GPU requests and the known vLLM tensor-parallel sizing argument may
    differ. Model/security argv, authentication and serving protocol may not.
    Native child validation still binds every child's complete original argv.
    """
    try:
        _, service, pod = _serving(target, workload_objects)
        container = deepcopy(pod["containers"][0])
        container.pop("resources", None)
        if container.get("command") == ["python3", "/opt/adp-serving/serve.py"]:
            args = container.get("args", [])
            positions = [
                i for i, arg in enumerate(args) if arg == "--tensor-parallel-size"
            ]
            if positions:
                if len(positions) != 1:
                    _refuse("ambiguous serving tensor-parallel sizing")
                index = positions[0]
                if index + 1 >= len(args) or not re.fullmatch(
                    r"[1-9][0-9]*", args[index + 1]
                ):
                    _refuse("invalid serving tensor-parallel sizing")
                container["args"] = args[:index] + args[index + 2 :]
        document = {
            "target": {k: target[k] for k in ("cluster_arn", "namespace")},
            "container": container,
            "volumes": pod.get("volumes", []),
            "securityContext": pod.get("securityContext"),
            "automountServiceAccountToken": pod.get("automountServiceAccountToken"),
            "ports": service["spec"]["ports"],
        }
        return hashlib.sha256(
            json.dumps(
                document, sort_keys=True, separators=(",", ":"), allow_nan=False
            ).encode()
        ).hexdigest()
    except (KeyError, TypeError, ValueError, AttributeError):
        _refuse("group serving workload is incomplete")


def compose_serving_workload(
    *, group_id, workspace_id, name, target, children, workload_sha256
):
    """One stable Service, allocation-owned Deployments, one replica per node.

    Partial capacity is useful: composing additional admitted children does not
    rename, resize or delete successful siblings. An empty group has no endpoint
    manifest until a compatible child establishes its approved serving runtime.
    """
    try:
        _uuid(group_id)
        _uuid(workspace_id)
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", name):
            _refuse("invalid group service name")
        # The readable name is not a namespace-wide reservation. Bind the private
        # endpoint to this immutable parent so repeated requests cannot collide
        # after their independently owned capacity has already been provisioned.
        service_name = name[:30] + "-" + uuid.UUID(group_id).hex
        if not isinstance(children, list) or not children:
            _refuse("group workload requires admitted serving capacity")
        if not re.fullmatch(r"[0-9a-f]{64}", workload_sha256):
            _refuse("group workload fingerprint is missing")
        labels = {GROUP_LABEL: group_id, WORKSPACE_LABEL: workspace_id}
        manifests, ownership = [], []
        seen = {
            key: set()
            for key in (
                "deployment_id",
                "operation_id",
                "allocation_id",
                "cluster_name",
                "name",
            )
        }
        for child in children:
            for key in ("deployment_id", "operation_id", "allocation_id"):
                _uuid(child[key])
            cluster = child["cluster_name"]
            if not re.fullmatch(r"sp-[a-f0-9]{32}", cluster):
                _refuse("group child capacity identity is invalid")
            if workload_fingerprint(target, child["workload"]) != workload_sha256:
                _refuse("group child model, runtime, authentication or target differs")
            deployment, service, _ = _serving(target, child["workload"])
            deployment = deepcopy(deployment)
            metadata = deployment["metadata"]
            annotations = metadata.get("annotations", {})
            if (
                metadata.get("labels", {}).get("superplane.ai/capacity") != cluster
                or metadata.get("labels", {}).get(WORKSPACE_LABEL) != workspace_id
                or annotations.get("superplane.io/deployment") != child["deployment_id"]
                or not re.fullmatch(
                    r"[a-f0-9]{64}",
                    annotations.get("superplane.io/approved-request", ""),
                )
                or deployment["spec"]["selector"]
                != {"matchLabels": {"superplane.ai/capacity": cluster}}
                or deployment["spec"]["template"]["spec"]["nodeSelector"]
                != {"superplane.ai/capacity": cluster}
            ):
                _refuse("group child manifest differs from its original allocation")
            for key, value in {
                **{k: child[k] for k in seen if k != "name"},
                "name": metadata["name"],
            }.items():
                if value in seen[key]:
                    _refuse("group child identity is duplicated")
                seen[key].add(value)
            replicas = deployment["spec"]["replicas"]
            if type(replicas) is not int or replicas < 1:
                _refuse("invalid group child replica count")
            metadata["labels"].update(labels)
            metadata["annotations"][FINGERPRINT_ANNOTATION] = workload_sha256
            template = deployment["spec"]["template"]
            template["metadata"]["labels"].update(labels)
            # The native nodeSelector/taint stays child-owned. This group-wide
            # anti-affinity prevents four replicas landing on one 4-GPU node.
            affinity = template["spec"].setdefault("affinity", {})
            affinity.setdefault("podAntiAffinity", {}).setdefault(
                "requiredDuringSchedulingIgnoredDuringExecution", []
            ).append(
                {
                    "labelSelector": {"matchLabels": labels},
                    "topologyKey": "kubernetes.io/hostname",
                }
            )
            manifests.append(deployment)
            ownership.append(
                {
                    **{
                        key: child[key]
                        for key in (
                            "deployment_id",
                            "operation_id",
                            "allocation_id",
                            "cluster_name",
                        )
                    },
                    "kind": "Deployment",
                    "name": metadata["name"],
                    "namespace": target["namespace"],
                    "replicas": replicas,
                }
            )
        shared = {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {
                "name": service_name,
                "namespace": target["namespace"],
                "labels": labels,
                "annotations": {FINGERPRINT_ANNOTATION: workload_sha256},
            },
            "spec": {
                "type": "ClusterIP",
                "selector": labels,
                "ports": deepcopy(service["spec"]["ports"]),
            },
        }
        manifests.append(shared)
        ownership.append(
            {
                "group_id": group_id,
                "kind": "Service",
                "name": service_name,
                "namespace": target["namespace"],
            }
        )
        return {
            "group_id": group_id,
            "workspace_id": workspace_id,
            "target": deepcopy(target),
            "workload_sha256": workload_sha256,
            "workload": manifests,
            "ownership": ownership,
            "replicas": sum(
                x["replicas"] for x in ownership if x["kind"] == "Deployment"
            ),
            "endpoint": f"http://{service_name}.{target['namespace']}.svc.cluster.local:{shared['spec']['ports'][0]['port']}",
        }
    except (KeyError, TypeError, ValueError, AttributeError):
        _refuse("group serving composition is incomplete")
