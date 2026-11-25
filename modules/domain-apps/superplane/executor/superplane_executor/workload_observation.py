"""Namespace-scoped completion evidence for the original approved batch Pod."""

import ipaddress
import re
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

from harness_jobs.identity import OperationRefused


def _resources_equal(actual, expected):
    # Kubernetes canonicalizes quantities (1000m -> 1, 1024Mi -> 1Gi).
    # Compare values, preserving the exact approved resource keys and scopes.
    factors = {
        "": 1,
        "n": Decimal("1e-9"),
        "u": Decimal("1e-6"),
        "m": Decimal("1e-3"),
        "k": 1000,
        "M": 1000**2,
        "G": 1000**3,
        "T": 1000**4,
        "P": 1000**5,
        "E": 1000**6,
        **{suffix + "i": 1024**index for index, suffix in enumerate("KMGTPE", 1)},
    }

    def quantity(raw):
        if type(raw) not in {str, int} or len(str(raw)) > 64:
            raise ValueError("invalid quantity")
        match = re.fullmatch(
            r"([0-9]+(?:\.[0-9]*)?|\.[0-9]+)([numkMGTPE]|[KMGTPE]i)?", str(raw)
        )
        if match is None:
            raise ValueError("unsupported quantity")
        return Decimal(match[1]) * factors[match[2] or ""]

    try:
        return set(actual) == set(expected) and all(
            set(actual[scope]) == set(resources)
            and all(
                quantity(actual[scope][name]) == quantity(value)
                for name, value in resources.items()
            )
            for scope, resources in expected.items()
        )
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return False


async def completed_batch(
    workspace, operation, target, plan, job, authorize, *, verify_placement=None
):
    """A Job counter alone is not proof the approved ordinary Pod executed.

    This observes no cluster-wide resources and claims no DNS/Service traffic
    proof. Exact node identity is rechecked through the dedicated provider verifier.
    """
    workspace.require_dedicated_node_authority(target)
    if not callable(verify_placement):
        raise OperationRefused("governed batch requires trusted placement verification")
    uid = job["metadata"]["uid"]
    spec = plan.data["workload"]
    await authorize()
    selector = quote("batch.kubernetes.io/controller-uid=" + uid, safe="")
    response = await workspace.request(
        operation,
        target,
        "GET",
        workspace.path(target, "Pod") + "?limit=32&labelSelector=" + selector,
    )
    if response.status_code != 200:
        return False
    listing = response.json()
    items = listing.get("items")
    if (
        not isinstance(items, list)
        or len(items) > 32
        or listing.get("metadata", {}).get("continue")
    ):
        raise OperationRefused("completed Pod inventory is incomplete")
    completed = []
    try:
        for pod in items:
            metadata = pod.get("metadata", {})
            controllers = [
                owner
                for owner in metadata.get("ownerReferences", [])
                if owner.get("controller") is True
            ]
            if not any(owner.get("uid") == uid for owner in controllers):
                continue
            if len(controllers) != 1 or any(
                controllers[0].get(key) != value
                for key, value in {
                    "apiVersion": "batch/v1",
                    "kind": "Job",
                    "name": spec["name"],
                    "uid": uid,
                }.items()
            ):
                raise ValueError("owner changed")
            if pod.get("status", {}).get("phase") != "Succeeded":
                continue
            actual = pod["spec"]
            labels = metadata.get("labels", {})
            containers = actual.get("containers", [])
            statuses = pod["status"].get("containerStatuses", [])
            expected = workspace.objects(operation, target, plan)[0]["spec"][
                "template"
            ]["spec"]
            if (
                metadata.get("namespace") != target["namespace"]
                or not metadata.get("uid")
                or not metadata.get("name")
                or metadata.get("deletionTimestamp") is not None
                or labels.get("superplane.ai/capacity") != plan.cluster_name
                or labels.get("superplane.io/workspace")
                != operation.grant.lease.workspace_id
                or any(
                    actual.get(key, False) is not False
                    for key in ("hostNetwork", "hostPID", "hostIPC")
                )
                or actual.get("dnsPolicy", "ClusterFirst") != "ClusterFirst"
                or not isinstance(actual.get("nodeName"), str)
                or not actual["nodeName"]
                or actual.get("nodeSelector") != expected["nodeSelector"]
                or any(
                    t not in actual.get("tolerations", [])
                    for t in expected["tolerations"]
                )
                or len(containers) != 1
                or any(
                    containers[0].get(key, [] if key == "args" else None) != value
                    for key, value in {
                        "name": "workload",
                        "image": spec["image"],
                        "command": spec["command"],
                        "args": spec["args"],
                    }.items()
                )
                or not _resources_equal(
                    containers[0].get("resources"),
                    expected["containers"][0]["resources"],
                )
                or len(statuses) != 1
                or statuses[0].get("name") != "workload"
                or type(
                    statuses[0].get("state", {}).get("terminated", {}).get("exitCode")
                )
                is not int
                or statuses[0]["state"]["terminated"]["exitCode"] != 0
            ):
                raise ValueError("Pod invocation or placement changed")
            ipaddress.ip_address(pod["status"]["podIP"])
            completed.append(pod)
    except (KeyError, TypeError, AttributeError, ValueError):
        raise OperationRefused("completed ordinary Pod evidence invalid") from None
    if len(completed) != 1:
        if completed:
            raise OperationRefused("completed Pod identity is ambiguous")
        return False
    pod = completed[0]
    placement = await verify_placement(pod)
    if not placement:
        raise OperationRefused("completed Pod placement proof unavailable")
    for kind, name, original in (
        ("Pod", pod["metadata"]["name"], pod),
        ("Job", spec["name"], job),
    ):
        current = await workspace.request(
            operation, target, "GET", workspace.path(target, kind, name)
        )
        if current.status_code != 200 or current.json() != original:
            raise OperationRefused("completed workload changed during observation")
    if await verify_placement(pod) != placement:
        raise OperationRefused("completed Pod placement changed during observation")
    await authorize()
    return True


async def serving_pod(
    workspace, operation, target, plan, deployment, authorize, verify_placement
):
    """Verify the original serving replica and its allocated instance before success."""
    workspace.require_dedicated_node_authority(target)
    if not callable(verify_placement):
        raise OperationRefused("serving requires trusted placement verification")
    namespace = target["namespace"]
    spec = plan.data["workload"]
    expected = workspace.objects(operation, target, plan)[0]["spec"]["template"]["spec"]
    deployment_uid = deployment["metadata"]["uid"]
    selector = quote("superplane.ai/capacity=" + plan.cluster_name, safe="")

    def approved_spec(actual, *, scheduled=False):
        if not isinstance(actual, dict):
            return False
        observed = deepcopy(actual)
        if scheduled and not observed.pop("nodeName", None):
            return False
        defaults = {
            "dnsPolicy": "ClusterFirst",
            "schedulerName": "default-scheduler",
            "terminationGracePeriodSeconds": 30,
            "enableServiceLinks": True,
            "serviceAccountName": "default",
            "serviceAccount": "default",
            "priority": 0,
            "preemptionPolicy": "PreemptLowerPriority",
        }
        for key, value in defaults.items():
            if key not in expected and observed.get(key) == value:
                observed.pop(key)
        if scheduled:
            tolerations = observed.get("tolerations")
            if not isinstance(tolerations, list):
                return False
            for key in (
                "node.kubernetes.io/not-ready",
                "node.kubernetes.io/unreachable",
            ):
                default = {
                    "key": key,
                    "operator": "Exists",
                    "effect": "NoExecute",
                    "tolerationSeconds": 300,
                }
                if default in tolerations:
                    tolerations.remove(default)
        containers = observed.get("containers", [])
        if len(containers) != 1:
            return False
        container = containers[0]
        if expected["containers"][0].get("args") == [] and "args" not in container:
            container["args"] = []
        for key, value in {
            "imagePullPolicy": "IfNotPresent",
            "terminationMessagePath": "/dev/termination-log",
            "terminationMessagePolicy": "File",
            "stdin": False,
            "stdinOnce": False,
            "tty": False,
        }.items():
            if key not in expected["containers"][0] and container.get(key) == value:
                container.pop(key)
        for name in ("readinessProbe", "startupProbe", "livenessProbe"):
            if name in expected["containers"][0] and isinstance(
                container.get(name), dict
            ):
                for key, value in {
                    "initialDelaySeconds": 0,
                    "successThreshold": 1,
                    "timeoutSeconds": 1,
                    "periodSeconds": 10,
                    "failureThreshold": 3,
                }.items():
                    if (
                        key not in expected["containers"][0][name]
                        and container[name].get(key) == value
                    ):
                        container[name].pop(key)
        for port in container.get("ports", []):
            if port.get("protocol") == "TCP":
                port.pop("protocol")
        if not _resources_equal(
            container.get("resources"), expected["containers"][0]["resources"]
        ):
            return False
        container["resources"] = expected["containers"][0]["resources"]
        return observed == expected

    count = plan.data.get("serving_replicas", 1)
    inventory_limit = max(32, count * 2)

    async def inventory(kind):
        await authorize()
        response = await workspace.request(
            operation,
            target,
            "GET",
            workspace.path(target, kind)
            + f"?limit={inventory_limit}&labelSelector="
            + selector,
        )
        if response.status_code != 200:
            return None
        document = response.json()
        if (
            not isinstance(document.get("items"), list)
            or len(document["items"]) > inventory_limit
            or document.get("metadata", {}).get("continue")
        ):
            raise OperationRefused("serving inventory incomplete")
        return document["items"]

    replicas = await inventory("ReplicaSet")
    pods = await inventory("Pod")
    if replicas is None or pods is None:
        return False
    try:
        owned = [
            replica
            for replica in replicas
            if any(
                owner.get("controller") is True
                and owner.get("uid") == deployment_uid
                and owner.get("name") == spec["name"]
                and owner.get("kind") == "Deployment"
                and owner.get("apiVersion") == "apps/v1"
                for owner in replica.get("metadata", {}).get("ownerReferences", [])
            )
        ]
        if len(owned) != 1 or len(pods) > count:
            raise ValueError("ambiguous serving replicas")
        if len(pods) < count:
            return False
        replica = owned[0]
        replica_meta = replica["metadata"]
        if len({pod["metadata"]["uid"] for pod in pods}) != count:
            raise ValueError("duplicate serving Pod identity")
        for pod in pods:
            pod_meta = pod["metadata"]
            owners = pod_meta["ownerReferences"]
            if (
                replica_meta.get("namespace") != namespace
                or pod_meta.get("namespace") != namespace
                or not replica_meta.get("uid")
                or not replica_meta.get("name")
                or not pod_meta.get("uid")
                or not pod_meta.get("name")
                or replica_meta.get("deletionTimestamp") is not None
                or pod_meta.get("deletionTimestamp") is not None
                or len(owners) != 1
                or owners[0].get("controller") is not True
                or owners[0].get("uid") != replica_meta["uid"]
                or owners[0].get("name") != replica_meta["name"]
                or owners[0].get("kind") != "ReplicaSet"
                or owners[0].get("apiVersion") != "apps/v1"
                or not approved_spec(replica["spec"]["template"]["spec"])
                or pod_meta.get("labels", {}).get("superplane.ai/capacity")
                != plan.cluster_name
                or pod_meta.get("labels", {}).get("superplane.io/workspace")
                != operation.grant.lease.workspace_id
                or not approved_spec(pod["spec"], scheduled=True)
            ):
                raise ValueError("serving Pod does not match approved replica")
            status = pod.get("status", {})
            if status.get("phase") != "Running" or not any(
                condition.get("type") == "Ready" and condition.get("status") == "True"
                for condition in status.get("conditions", [])
            ):
                return False
    except (KeyError, TypeError, AttributeError, ValueError):
        raise OperationRefused("original serving Pod evidence invalid") from None

    async def unchanged(kind, name, original):
        await authorize()
        response = await workspace.request(
            operation, target, "GET", workspace.path(target, kind, name)
        )
        if response.status_code != 200:
            raise OperationRefused("serving Pod changed during observation")
        current = response.json()
        old_meta, new_meta = original["metadata"], current.get("metadata", {})
        if (
            any(
                new_meta.get(key) != old_meta.get(key)
                for key in (
                    "uid",
                    "namespace",
                    "name",
                    "generation",
                    "deletionTimestamp",
                    "ownerReferences",
                    "labels",
                    "annotations",
                )
            )
            or (kind == "Deployment" and current.get("spec") != original.get("spec"))
            or (
                kind == "ReplicaSet"
                and not approved_spec(
                    current.get("spec", {}).get("template", {}).get("spec")
                )
            )
            or (
                kind == "Pod" and not approved_spec(current.get("spec"), scheduled=True)
            )
            or (
                kind == "Pod"
                and (
                    current.get("status", {}).get("phase") != "Running"
                    or not any(
                        condition.get("type") == "Ready"
                        and condition.get("status") == "True"
                        for condition in current.get("status", {}).get("conditions", [])
                    )
                )
            )
        ):
            raise OperationRefused("serving Pod changed during observation")

    for pod in sorted(pods, key=lambda value: value["metadata"]["uid"]):
        placement = await verify_placement(pod)
        if not placement:
            raise OperationRefused("serving Pod placement proof unavailable")
        await unchanged("Pod", pod["metadata"]["name"], pod)
        if await verify_placement(pod) != placement:
            raise OperationRefused("serving Pod placement changed during observation")
    await unchanged("ReplicaSet", replica_meta["name"], replica)
    await unchanged("Deployment", spec["name"], deployment)
    await authorize()
    return True
