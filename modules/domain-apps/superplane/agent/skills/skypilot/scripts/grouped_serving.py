#!/usr/bin/env python3
"""Apply and clean up server-rendered group objects with original UID receipts.

Uses the worker's existing registered-cluster kubeconfig. It never provisions
capacity, resolves credentials, changes a child identity or adopts an existing
object without its saved receipt. Keep the private receipt with the original run.
"""

import argparse
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
import select
import subprocess
import urllib.error
import urllib.request
from urllib.parse import quote

GROUP = "superplane.io/capacity-group"
WORKSPACE = "superplane.io/workspace"
FINGERPRINT = "superplane.io/group-workload-sha256"
ROOTS = {"Deployment": "/apis/apps/v1", "Service": "/api/v1"}
RESOURCES = {"Deployment": "deployments", "Service": "services"}


def require(value, message):
    if not value:
        raise ValueError(message)


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def write(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.chmod(0o600)
    temporary.replace(path)


def document(value):
    value = value.get("detail", value)
    require(
        isinstance(value, dict) and value.get("group_id") and value.get("workspace_id"),
        "Use the original capacity workload response",
    )
    require(
        re.fullmatch(r"[a-f0-9]{64}", value.get("workload_sha256", "")),
        "Missing approved workload fingerprint",
    )
    objects = value.get("workload")
    require(
        isinstance(objects, list) and len(objects) >= 2,
        "Expected admitted Deployments and one group Service",
    )
    require(
        sum(o.get("kind") == "Service" for o in objects) == 1,
        "Expected exactly one private Service",
    )
    identities = set()
    for obj in objects:
        require(obj.get("kind") in ROOTS, "Only grouped serving objects are supported")
        metadata = obj["metadata"]
        require(
            metadata["namespace"] == value["target"]["namespace"],
            "Workspace namespace differs",
        )
        require(
            metadata.get("labels", {}).get(GROUP) == value["group_id"]
            and metadata.get("labels", {}).get(WORKSPACE) == value["workspace_id"],
            "Object group ownership differs",
        )
        require(
            metadata.get("annotations", {}).get(FINGERPRINT)
            == value["workload_sha256"],
            "Object approval fingerprint differs",
        )
        identity = (obj["kind"], metadata["namespace"], metadata["name"])
        require(identity not in identities, "Duplicate object identity")
        identities.add(identity)
        if obj["kind"] == "Service":
            require(
                obj["spec"]["type"] == "ClusterIP"
                and not obj["spec"].get("externalIPs"),
                "Endpoint must remain private",
            )
    return value


def resource(kind, namespace, name=None):
    result = (
        ROOTS[kind] + "/namespaces/" + quote(namespace, safe="") + "/" + RESOURCES[kind]
    )
    return result + ("/" + quote(name, safe="") if name else "")


def owned(actual, receipt, entry):
    metadata = actual.get("metadata", {})
    require(
        metadata.get("uid") == entry["uid"] and bool(entry["uid"]),
        "Original object UID changed or create outcome is unknown",
    )
    require(
        metadata.get("name") == entry["name"]
        and metadata.get("namespace") == entry["namespace"],
        "Original object name changed",
    )
    require(
        metadata.get("labels", {}).get(GROUP) == receipt["group_id"]
        and metadata.get("labels", {}).get(WORKSPACE) == receipt["workspace_id"],
        "Original object group changed",
    )
    require(
        metadata.get("annotations", {}).get(FINGERPRINT) == receipt["workload_sha256"],
        "Original workload fingerprint changed",
    )


def quantity(value):
    """Compare API-normalized resource quantities without float rounding."""
    if type(value) not in (str, int):
        return None
    match = re.fullmatch(
        r"([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+))"
        r"([eE][+-]?[0-9]+|[numkMGTPE]|[KMGTPE]i)?",
        str(value),
    )
    if not match:
        return None
    number, suffix = match.groups()
    suffix = suffix or ""
    try:
        result = Decimal(number)
        if suffix.endswith("i"):
            return result * (1024 ** ("KMGTPE".index(suffix[0]) + 1))
        if len(suffix) > 1 and suffix[0] in "eE":
            return Decimal(number + suffix)
        exponent = {
            "n": -9,
            "u": -6,
            "m": -3,
            "": 0,
            "k": 3,
            "M": 6,
            "G": 9,
            "T": 12,
            "P": 15,
            "E": 18,
        }[suffix]
        return result * (Decimal(10) ** exponent)
    except (InvalidOperation, OverflowError, ValueError):
        return None


def matches(actual, expected, path=()):
    """Allow API defaulted fields, never changed approved fields or extra items."""
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            k in actual and matches(actual[k], v, path + (k,))
            for k, v in expected.items()
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(actual) == len(expected)
            and all(
                matches(a, b, path + (i,))
                for i, (a, b) in enumerate(zip(actual, expected))
            )
        )
    if (
        len(path) >= 3
        and path[-3] == "resources"
        and path[-2] in {"requests", "limits"}
    ):
        left, right = quantity(actual), quantity(expected)
        return left is not None and right is not None and left == right
    return actual == expected


def pod_matches(actual, expected):
    """Accept standard admission tolerations only on concrete Pods."""
    remaining = list(actual.get("tolerations", []))
    for approved in expected.get("tolerations", []):
        found = next(
            (i for i, item in enumerate(remaining) if matches(item, approved)), None
        )
        if found is None:
            return False
        remaining.pop(found)
    defaults = [
        {
            "key": "node.kubernetes.io/" + key,
            "operator": "Exists",
            "effect": "NoExecute",
            "tolerationSeconds": 300,
        }
        for key in ("not-ready", "unreachable")
    ]
    # ExtendedResourceToleration admission adds this for GPU Pods.
    if any(
        "nvidia.com/gpu" in c.get("resources", {}).get("limits", {})
        for c in expected.get("containers", [])
    ):
        defaults.append(
            {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}
        )
    for item in remaining:
        if item not in defaults:
            return False
        defaults.remove(item)
    normalized = dict(actual)
    if "tolerations" in expected:
        normalized["tolerations"] = expected["tolerations"]
    return matches(normalized, expected)


def apply(value, receipt, request, persist):
    value = document(value)
    require(
        value.get("authorization_current") is True,
        "Fetch a current authorized workload before applying objects",
    )
    try:
        deadline = datetime.fromisoformat(value["deadline_utc"].replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise ValueError("Missing approved capacity deadline") from None
    require(
        deadline.tzinfo is not None and deadline > datetime.now(UTC),
        "Capacity deadline expired; only observation and cleanup are permitted",
    )
    identity = {
        k: value[k] for k in ("group_id", "workspace_id", "target", "workload_sha256")
    }
    if receipt is None:
        receipt = {**identity, "objects": []}
    require(
        all(receipt.get(k) == v for k, v in identity.items()),
        "Receipt belongs to another request or target",
    )
    for obj in value["workload"]:
        key = {
            "kind": obj["kind"],
            **{k: obj["metadata"][k] for k in ("name", "namespace")},
        }
        entries = [
            e for e in receipt["objects"] if all(e[k] == v for k, v in key.items())
        ]
        require(len(entries) <= 1, "Duplicate saved object receipt")
        if entries:
            entry = entries[0]
            require(
                entry.get("uid") and entry["manifest_sha256"] == digest(obj),
                "Prior create is uncertain or the approved object changed",
            )
            status, actual = request("GET", resource(**key))
            require(
                status == 200,
                "Previously created object is unavailable; do not recreate it automatically",
            )
            owned(actual, receipt, entry)
            require(
                matches(actual["spec"], obj["spec"]),
                "Previously created object no longer matches the approved workload",
            )
            # A prior API receipt write may have failed after Kubernetes create
            # succeeded. Republish the verified local UID before continuing.
            persist(receipt)
            continue
        entry = {
            **key,
            "apiVersion": obj["apiVersion"],
            "uid": None,
            "manifest_sha256": digest(obj),
        }
        receipt["objects"].append(entry)
        # Preserve the intent before POST. A lost response must be examined,
        # never converted into a duplicate create or an untracked object.
        persist(receipt)
        status, actual = request("POST", resource(key["kind"], key["namespace"]), obj)
        require(
            status == 201,
            "Create was not confirmed; retain the receipt and inspect the original object",
        )
        entry["uid"] = actual.get("metadata", {}).get("uid")
        owned(actual, receipt, entry)
        persist(receipt)
    return receipt


def cleanup(receipt, request, persist):
    # Remove the shared endpoint first, then every recorded child Deployment.
    for entry in sorted(receipt["objects"], key=lambda e: e["kind"] != "Service"):
        require(entry.get("uid"), "Uncertain create must be resolved before cleanup")
        path = resource(entry["kind"], entry["namespace"], entry["name"])
        status, actual = request("GET", path)
        if status == 404:
            entry["absent"] = True
            persist(receipt)
            continue
        require(status == 200, "Original object cannot be verified")
        owned(actual, receipt, entry)
        status, _ = request(
            "DELETE",
            path,
            {
                "apiVersion": "v1",
                "kind": "DeleteOptions",
                "preconditions": {"uid": entry["uid"]},
                "propagationPolicy": "Foreground",
            },
        )
        require(
            status in (200, 202, 404),
            "UID-fenced delete refused; do not retry with another identity",
        )
        entry["delete_requested"] = True
        status, _ = request("GET", path)
        entry["absent"] = status == 404
        persist(receipt)
    return {
        "group_id": receipt["group_id"],
        "objects_absent": all(e.get("absent") for e in receipt["objects"]),
    }


def observe(receipt, nodes, request, workload):
    """Read real Pod owners and original live Node UIDs; labels alone are not proof."""
    expected_nodes = {n["name"]: n for n in nodes}
    require(len(expected_nodes) == len(nodes), "Original node receipts overlap")
    workload = document(workload)
    require(
        all(
            receipt[k] == workload[k]
            for k in ("group_id", "workspace_id", "target", "workload_sha256")
        ),
        "Approved manifest and receipt belong to different requests",
    )
    expected_objects = {
        (o["kind"], o["metadata"]["namespace"], o["metadata"]["name"]): o
        for o in workload["workload"]
    }
    deployments = {}
    for entry in receipt["objects"]:
        status, actual = request(
            "GET", resource(entry["kind"], entry["namespace"], entry["name"])
        )
        require(status == 200, "Original serving object unavailable")
        owned(actual, receipt, entry)
        expected = expected_objects.get(
            (entry["kind"], entry["namespace"], entry["name"])
        )
        require(
            expected and digest(expected) == entry["manifest_sha256"],
            "Original manifest receipt differs",
        )
        require(
            matches(actual["spec"], expected["spec"]),
            "Original serving object configuration changed",
        )
        if entry["kind"] == "Deployment":
            deployments[entry["uid"]] = actual
        else:
            require(
                not actual["spec"].get("externalIPs")
                and not actual["spec"].get("loadBalancerIP"),
                "Shared endpoint exposure changed",
            )
    namespace = receipt["target"]["namespace"]
    selector = quote(
        GROUP
        + "="
        + receipt["group_id"]
        + ","
        + WORKSPACE
        + "="
        + receipt["workspace_id"],
        safe="",
    )
    status, listing = request(
        "GET",
        "/api/v1/namespaces/"
        + quote(namespace, safe="")
        + "/pods?labelSelector="
        + selector,
    )
    require(
        status == 200 and not listing.get("metadata", {}).get("continue"),
        "Group Pod inventory incomplete",
    )
    ready = []
    for pod in listing.get("items", []):
        metadata = pod["metadata"]
        if metadata.get("deletionTimestamp"):
            continue
        owners = [o for o in metadata.get("ownerReferences", []) if o.get("controller")]
        require(
            len(owners) == 1 and owners[0]["kind"] == "ReplicaSet",
            "Unexpected group Pod controller",
        )
        status, replica_set = request(
            "GET",
            "/apis/apps/v1/namespaces/"
            + quote(namespace, safe="")
            + "/replicasets/"
            + quote(owners[0]["name"], safe=""),
        )
        require(
            status == 200 and replica_set["metadata"]["uid"] == owners[0]["uid"],
            "Original Pod ReplicaSet changed",
        )
        parents = [
            o
            for o in replica_set["metadata"].get("ownerReferences", [])
            if o.get("controller")
        ]
        require(
            len(parents) == 1
            and parents[0]["kind"] == "Deployment"
            and parents[0]["uid"] in deployments,
            "Pod is not owned by an admitted child",
        )
        deployment = deployments[parents[0]["uid"]]
        require(
            parents[0]["name"] == deployment["metadata"]["name"],
            "Pod Deployment identity differs",
        )
        require(
            pod_matches(pod["spec"], deployment["spec"]["template"]["spec"]),
            "Pod no longer runs the approved child workload",
        )
        node_name = pod["spec"].get("nodeName")
        if not node_name or not any(
            c.get("type") == "Ready" and c.get("status") == "True"
            for c in pod.get("status", {}).get("conditions", [])
        ):
            continue
        expected = expected_nodes.get(node_name)
        require(expected, "Ready Pod is on a node without an original child receipt")
        status, node = request("GET", "/api/v1/nodes/" + quote(node_name, safe=""))
        require(
            status == 200
            and node["metadata"]["uid"] == expected["uid"]
            and node["spec"].get("providerID") == expected["provider_id"],
            "Original node UID/provider changed",
        )
        require(
            node["metadata"].get("labels", {}).get("superplane.ai/capacity")
            == deployment["metadata"]["labels"]["superplane.ai/capacity"],
            "Pod crossed child allocation ownership",
        )
        require(
            any(
                c.get("type") == "Ready" and c.get("status") == "True"
                for c in node["status"].get("conditions", [])
            ),
            "Original GPU node is not Ready",
        )
        ready.append(
            {
                "pod": metadata["name"],
                "pod_uid": metadata["uid"],
                "node": node_name,
                "node_uid": expected["uid"],
                "deployment_uid": parents[0]["uid"],
            }
        )
    distinct = len({p["node_uid"] for p in ready})
    return {
        "group_id": receipt["group_id"],
        "ready_replicas": len(ready),
        "distinct_ready_nodes": distinct,
        "pods": ready,
    }


@contextmanager
def connection(context):
    # kubectl retains its normal TLS/authentication. A loopback-only ephemeral
    # proxy allows a real DELETE body; kubectl delete --raw discards that body.
    process = subprocess.Popen(
        [
            "kubectl",
            "--context",
            context,
            "proxy",
            "--address=127.0.0.1",
            "--port=0",
            "--accept-hosts=^127\\.0\\.0\\.1$",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        require(
            select.select([process.stdout], [], [], 15)[0],
            "kubectl transport did not start",
        )
        line = process.stdout.readline()
        match = re.search(r"Starting to serve on 127\.0\.0\.1:(\d+)", line)
        require(match, "kubectl transport unavailable")
        base = "http://127.0.0.1:" + match[1]
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def request(method, path, body=None):
            data = None if body is None else json.dumps(body).encode()
            req = urllib.request.Request(
                base + path,
                method=method,
                data=data,
                headers={"Content-Type": "application/json"},
            )
            try:
                with opener.open(req, timeout=25) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as error:
                return error.code, {}

        yield request
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def management_node_request(request, executions, receipt, *, refresh=False):
    """Fresh service-owned Node reads; namespace kubeconfigs never list Nodes."""
    originals = []
    for value in executions:
        value = value.get("detail", value)
        require(
            value.get("management_namespace") is True,
            "Use original management execution receipts",
        )
        require(
            all(
                value["target"][k] == receipt["target"][k]
                for k in ("cluster_arn", "namespace")
            ),
            "Child target differs from workload",
        )
        originals.append(value)

    observed = {}

    def execution(original):
        result = subprocess.run(
            [
                "adp",
                "superplane",
                "deploy",
                "execution",
                "--workspace",
                receipt["workspace_id"],
                "--id",
                original["deployment_id"],
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        require(
            result.returncode == 0, "Fresh original execution observation unavailable"
        )
        value = json.loads(result.stdout)
        value = value.get("detail", value)
        require(
            value.get("management_namespace") is True
            and all(
                value.get(k) == original[k]
                for k in ("deployment_id", "operation_id", "cluster_name", "target")
            ),
            "Original execution identity changed",
        )
        return value

    if refresh:
        # Loading Pods are not Ready, so observe() may never request their Nodes.
        # Refresh every child on each finite status poll to keep its native lease
        # alive through model loading. Cleanup must not depend on these reads.
        for original in originals:
            observed[original["deployment_id"]] = execution(original)

    def current(method, path, body=None):
        if not path.startswith("/api/v1/nodes/"):
            return request(method, path, body)
        require(method == "GET" and body is None, "Node access is observation-only")
        name = path.removeprefix("/api/v1/nodes/")
        selected = [
            value
            for value in originals
            if any(n["name"] == name for n in value.get("nodes", []))
        ]
        require(len(selected) == 1, "Node lacks one original child execution")
        original = selected[0]
        value = observed.get(original["deployment_id"])
        if value is None:
            value = execution(original)
        found = [
            node
            for node in value.get("node_observations", [])
            if node.get("metadata", {}).get("name") == name
        ]
        require(len(found) <= 1, "Ambiguous original Node observation")
        return (200, found[0]) if found else (404, {})

    return current


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("apply", "status", "cleanup"))
    parser.add_argument("--context", required=True)
    parser.add_argument("--manifest-file")
    parser.add_argument("--receipt-file", required=True)
    parser.add_argument(
        "--nodes-file",
        help="Original node receipts from each admitted child's execution response",
    )
    parser.add_argument(
        "--execution-file",
        action="append",
        default=[],
        help="Original management child execution response; repeat for each child",
    )
    args = parser.parse_args()
    path = Path(args.receipt_file)
    receipt = json.loads(path.read_text()) if path.exists() else None
    value = None
    if args.action == "apply":
        require(args.manifest_file, "Apply requires the server workload response")
        value = document(json.loads(Path(args.manifest_file).read_text()))
    else:
        require(receipt, "Cleanup requires the original UID receipt")
    target = (value or receipt)["target"]
    require(
        args.context == target["cluster_arn"],
        "Kubeconfig context differs from registered target",
    )

    def persist(updated):
        write(path, updated)
        reported = {
            "workload_sha256": updated["workload_sha256"],
            "objects": [
                {
                    k: obj[k]
                    for k in (
                        "apiVersion",
                        "kind",
                        "namespace",
                        "name",
                        "uid",
                        "manifest_sha256",
                    )
                }
                for obj in updated["objects"]
            ],
        }
        report_file = path.with_name(path.name + ".reported.json")
        write(report_file, reported)
        result = subprocess.run(
            [
                "adp",
                "superplane",
                "capacity",
                "receipt",
                "--workspace",
                updated["workspace_id"],
                "--id",
                updated["group_id"],
                "--request-file",
                str(report_file),
                "--yes",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=40,
        )
        require(
            result.returncode == 0,
            "Parent receipt was not durably recorded; inspect the same request before continuing",
        )

    with connection(args.context) as request:
        if args.execution_file:
            request = management_node_request(
                request,
                [json.loads(Path(p).read_text()) for p in args.execution_file],
                value or receipt,
                refresh=args.action == "status",
            )
        if value:
            result = apply(value, receipt, request, persist)
        elif args.action == "status":
            require(args.nodes_file, "Status requires original child node receipts")
            require(
                args.manifest_file,
                "Status requires the server-approved workload manifest",
            )
            result = observe(
                receipt,
                json.loads(Path(args.nodes_file).read_text()),
                request,
                json.loads(Path(args.manifest_file).read_text()),
            )
        else:
            result = cleanup(receipt, request, persist)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
