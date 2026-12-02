"""Registered serving status requires the original, provider-bound GPU Pod."""

import base64
from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest
from harness_jobs.identity import OperationRefused
from superplane_executor.workspace import Workspace
from test_workload_boundaries import serving_plan


@pytest.mark.parametrize("replicas", [1, 4, 40])
@pytest.mark.parametrize(
    "change,expected",
    [
        ("none", True),
        ("not_ready", False),
        ("foreign_owner", None),
        ("wrong_image", None),
        ("wrong_node", None),
        ("replacement", None),
        ("changed_placement", None),
        ("revoked", None),
        ("defaulted", True),
        ("status_update", True),
        ("privileged", None),
        ("unapproved_toleration", None),
        ("changed_command", None),
    ],
)
async def test_registered_serving_requires_original_pod_and_stable_placement(
    change, expected, replicas
):
    workspace = Workspace("/unused", "https://management.example")
    plan = serving_plan()
    if replicas != 1:
        plan.data["serving_replicas"] = replicas
    operation = SimpleNamespace(
        request=SimpleNamespace(
            parameters={
                "controller_deployment_id": "deployment-1",
                "registered_spot": "true",
            }
        ),
        grant=SimpleNamespace(lease=SimpleNamespace(workspace_id="workspace-a")),
        plan_digest="a" * 64,
    )
    target = {"namespace": "tenant"}
    resources = {}
    for resource in workspace.objects(operation, target, plan):
        resource = deepcopy(resource)
        resource["metadata"].update(uid="original-" + resource["kind"], generation=1)
        resource["status"] = {"observedGeneration": 1, "availableReplicas": replicas}
        resources[workspace.path(target, resource["kind"], "service")] = resource
    deployment = resources[workspace.path(target, "Deployment", "service")]
    replica = {
        "metadata": {
            "uid": "replica-1",
            "name": "replica-1",
            "namespace": "tenant",
            "ownerReferences": [
                {
                    "uid": "original-Deployment",
                    "controller": True,
                    "name": "service",
                    "kind": "Deployment",
                    "apiVersion": "apps/v1",
                }
            ],
        },
        "spec": {"template": deepcopy(deployment["spec"]["template"])},
    }
    pod = {
        "metadata": {
            "uid": "pod-1",
            "name": "pod-1",
            "namespace": "tenant",
            "labels": {
                "superplane.ai/capacity": plan.cluster_name,
                "superplane.io/workspace": "workspace-a",
            },
            "ownerReferences": [
                {
                    "uid": "replica-1",
                    "controller": True,
                    "name": "replica-1",
                    "kind": "ReplicaSet",
                    "apiVersion": "apps/v1",
                }
            ],
        },
        "spec": {
            **deepcopy(deployment["spec"]["template"]["spec"]),
            "nodeName": "gpu-1",
        },
        "status": {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "True"}],
        },
    }
    if change == "not_ready":
        pod["status"]["conditions"] = []
    elif change == "foreign_owner":
        pod["metadata"]["ownerReferences"][0]["uid"] = "foreign"
    elif change == "wrong_image":
        pod["spec"]["containers"][0]["image"] = "unapproved:latest"
    elif change == "wrong_node":
        pod["spec"]["nodeName"] = "foreign-node"
    elif change == "privileged":
        pod["spec"]["containers"][0]["securityContext"]["privileged"] = True
    elif change in {"defaulted", "unapproved_toleration", "changed_command"}:
        for observed in (replica["spec"]["template"]["spec"], pod["spec"]):
            observed.update(
                dnsPolicy="ClusterFirst",
                schedulerName="default-scheduler",
                terminationGracePeriodSeconds=30,
                enableServiceLinks=True,
                serviceAccountName="default",
            )
            container = observed["containers"][0]
            container.update(
                imagePullPolicy="IfNotPresent",
                terminationMessagePath="/dev/termination-log",
                terminationMessagePolicy="File",
            )
            container["ports"][0]["protocol"] = "TCP"
            container.pop("args")
            for quantities in container["resources"].values():
                quantities["cpu"] = "1000m"
                quantities["memory"] = "1024Mi"
        pod["spec"]["tolerations"].extend(
            {
                "key": key,
                "operator": "Exists",
                "effect": "NoExecute",
                "tolerationSeconds": 300,
            }
            for key in (
                "node.kubernetes.io/not-ready",
                "node.kubernetes.io/unreachable",
            )
        )
        if change == "unapproved_toleration":
            pod["spec"]["tolerations"].append(
                {
                    "key": "foreign",
                    "operator": "Exists",
                    "effect": "NoExecute",
                    "tolerationSeconds": 300,
                }
            )
        elif change == "changed_command":
            pod["spec"]["containers"][0]["command"] = ["unapproved"]

    pods = [pod]
    for index in range(2, replicas + 1):
        extra = deepcopy(pod)
        extra["metadata"].update(name=f"pod-{index}", uid=f"pod-{index}")
        extra["spec"]["nodeName"] = f"gpu-{index}"
        pods.append(extra)
    reads = 0

    async def authorize():
        if change == "revoked" and reads >= 2:
            raise OperationRefused("authority revoked")

    async def placement(observed):
        nonlocal reads
        reads += 1
        if observed["spec"]["nodeName"] not in {
            f"gpu-{i}" for i in range(1, replicas + 1)
        }:
            raise OperationRefused("foreign GPU node")
        return (
            observed["spec"]["nodeName"],
            "i-11111111111111111"
            if reads == 1 or change != "changed_placement"
            else "i-22222222222222222",
        )

    async def request(operation, target, method, path, **kwargs):
        assert method == "GET"
        if "/proxy/healthz" in path:
            return httpx.Response(200 if kwargs.get("headers") else 401)
        if "/secrets/" in path:
            return httpx.Response(
                200, json={"data": {"token": base64.b64encode(b"x" * 32).decode()}}
            )
        if "/replicasets?" in path:
            return httpx.Response(200, json={"items": [replica]})
        if "/pods?" in path:
            return httpx.Response(200, json={"items": pods})
        if change == "replacement" and path.endswith("/pods/pod-1"):
            replaced = deepcopy(pod)
            replaced["metadata"]["uid"] = "pod-2"
            return httpx.Response(200, json=replaced)
        if path.endswith("/pods/pod-1"):
            if change == "status_update":
                updated = deepcopy(pod)
                updated["metadata"]["resourceVersion"] = "2"
                updated["status"]["additionalStatus"] = "controller-update"
                return httpx.Response(200, json=updated)
            return httpx.Response(200, json=pod)
        for extra in pods[1:]:
            if path.endswith("/pods/" + extra["metadata"]["name"]):
                return httpx.Response(200, json=extra)
        if "/replicasets/replica-1" in path:
            return httpx.Response(200, json=replica)
        if path in resources:
            return httpx.Response(200, json=resources[path])
        raise AssertionError(path)

    workspace.request = request
    known = {
        workspace.reference(resource["kind"], resource)
        for resource in resources.values()
    }

    async def observe():
        return await workspace.workload_ready(
            operation,
            target,
            plan,
            known_references=known,
            authorize=authorize,
            verify_placement=placement,
        )

    if expected is None:
        with pytest.raises(OperationRefused):
            await observe()
    else:
        assert await observe() is expected
