"""Product-attempt-bound, offline Kubernetes parser transport.

The Gateway alone holds Kubernetes authority. Callers cannot choose a command,
image, namespace, service account, mount, URL or container. Source and result
bytes cross the API exec channel; the parser Pod has no network or credentials.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import ssl
from pathlib import Path
from urllib.parse import urlencode

import httpx
from fastapi import HTTPException
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

NAMESPACE = "agent-context-parser"
CHUNK = 1024 * 1024
MAX_BYTES = 512 * 1024 * 1024  # Source admission remains unchanged.
MAX_OUTPUT_BYTES = 1024 * 1024 * 1024
IMAGE = re.compile(r"[a-zA-Z0-9./:_-]+@sha256:[0-9a-f]{64}")
SHA = re.compile(r"[0-9a-f]{64}")
SECURITY = {
    "runAsNonRoot": True,
    "runAsUser": 1001,
    "runAsGroup": 1001,
    "readOnlyRootFilesystem": True,
    "allowPrivilegeEscalation": False,
    "privileged": False,
    "capabilities": {"drop": ["ALL"]},
    "seccompProfile": {"type": "RuntimeDefault"},
}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def require(condition, message="Structural parser request refused"):
    if not condition:
        raise HTTPException(409, message)


def descriptor(authority, plan, args, image):
    require(IMAGE.fullmatch(image or ""), "Structural parser runtime is not installed")
    require(isinstance(plan, dict) and plan.get("attempt_id") == authority.attempt_id)
    config = plan["configuration"]
    require(
        authority.product_id
        and authority.asset_type == "repo"
        and config["engines"]["structure"] == "scip-v1"
        and (config["capabilities"]["structure"] or config["capabilities"]["impact"])
    )
    require(set(args) == {"source_digest", "archive_sha256", "archive_bytes", "languages", "deadline_seconds"})
    require(all(isinstance(args[key], str) and SHA.fullmatch(args[key]) for key in ("source_digest", "archive_sha256")))
    require(type(args["archive_bytes"]) is int and 0 < args["archive_bytes"] <= MAX_BYTES)
    languages = args["languages"]
    require(
        isinstance(languages, list)
        and 0 < len(languages) <= 3
        and all(isinstance(lang, str) and lang in {"python", "typescript", "javascript"} for lang in languages)
        and len(set(languages)) == len(languages)
    )
    deadline = args["deadline_seconds"]
    require(type(deadline) is int and 1 <= deadline <= min(7200, config["limits"]["compute_seconds"]))
    manifest = {
        "invocation_id": authority.attempt_id,
        "asset_id": authority.asset_id,
        "attempt_id": authority.attempt_id,
        "source_dir": "/source",
        "output_dir": "/output",
        "source_digest": args["source_digest"],
        "allowed_languages": sorted(languages),
        "resource_limits": {"cpu_millicores": 2000, "memory_mib": 4096, "deadline_seconds": deadline, "output_bytes_max": MAX_OUTPUT_BYTES},
    }
    return {
        "manifest": manifest,
        "archive_bytes": args["archive_bytes"],
        "archive_sha256": args["archive_sha256"],
        "image": image,
        "source_revision": plan["source_revision"],
        "configuration_revision": plan["configuration_revision"],
        "binding_generation": plan["binding_generation"],
    }


def job_name(authority):
    return "parser-" + hashlib.sha256((authority.asset_id + ":" + authority.attempt_id).encode()).hexdigest()[:40]


def job_manifest(authority, selected):
    name = job_name(authority)
    label = {"app.kubernetes.io/name": "product-structural-parser", "adp.io/parser-attempt": name}
    # JSONB does not preserve object key order between start and status calls.
    transfer = json.dumps(selected, sort_keys=True, separators=(",", ":"))

    def container(name, command, mounts):
        return {
            "name": name,
            "image": selected["image"],
            "imagePullPolicy": "IfNotPresent",
            "command": ["python3", "-P", "/app/parser_transport.py", command],
            "env": [{"name": "PARSER_TRANSFER", "value": transfer}],
            "securityContext": SECURITY,
            "resources": {"requests": {"cpu": "500m", "memory": "512Mi"}, "limits": {"cpu": "2", "memory": "4Gi", "ephemeral-storage": "8Gi"}},
            "volumeMounts": [{"name": volume, "mountPath": "/" + volume, "readOnly": readonly} for volume, readonly in mounts],
        }

    stage = container("stage", "stage", [("stage", False), ("source", False), ("input", False)])
    parser = container("parser", "unused", [("source", True), ("input", True), ("output", False), ("tmp", False), ("home", False)])
    parser["command"] = ["python3", "-P", "/app/isolated_parser.py"]
    parser["env"] = [
        {"name": "PARSER_INPUT_MANIFEST", "value": "/input/input_manifest.json"},
        {"name": "SCIP_SOURCE_ONLY", "value": "1"},
        {"name": "HOME", "value": "/home"},
    ]
    exporter = container("export", "export", [("output", True), ("export", False)])
    exporter["readinessProbe"] = {"exec": {"command": ["test", "-f", "/export/receipt.json"]}, "periodSeconds": 1, "failureThreshold": 3}
    volumes = {"stage": "512Mi", "source": "512Mi", "input": "1Mi", "output": "1Gi", "tmp": "2Gi", "home": "512Mi", "export": "1025Mi"}
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": name, "namespace": NAMESPACE, "labels": label, "annotations": {"adp.io/parser-descriptor": digest(selected)}},
        "spec": {
            "activeDeadlineSeconds": selected["manifest"]["resource_limits"]["deadline_seconds"],
            "backoffLimit": 0,
            "ttlSecondsAfterFinished": 600,
            "template": {
                "metadata": {"labels": label},
                "spec": {
                    "serviceAccountName": "isolated-parser",
                    "automountServiceAccountToken": False,
                    "enableServiceLinks": False,
                    "hostNetwork": False,
                    "hostPID": False,
                    "hostIPC": False,
                    "restartPolicy": "Never",
                    "nodeSelector": {"adp.io/product-parser": "isolated-v1"},
                    "tolerations": [{"key": "adp.io/product-parser", "operator": "Equal", "value": "only", "effect": "NoSchedule"}],
                    "terminationGracePeriodSeconds": 5,
                    "securityContext": {"runAsUser": 1001, "runAsGroup": 1001, "fsGroup": 1001, "seccompProfile": {"type": "RuntimeDefault"}},
                    "initContainers": [stage, parser],
                    "containers": [exporter],
                    "volumes": [{"name": name, "emptyDir": {"sizeLimit": size}} for name, size in volumes.items()],
                },
            },
        },
    }


class KubernetesParser:
    def __init__(self):
        directory = Path("/var/run/secrets/kubernetes.io/serviceaccount")
        self.ssl = ssl.create_default_context(cafile=str(directory / "ca.crt"))
        self.token_path = directory / "token"

    def request(self, method, path, body=None, allowed=(200,)):
        with httpx.Client(base_url="https://kubernetes.default.svc", verify=self.ssl, timeout=30, trust_env=False, follow_redirects=False) as client:
            response = client.request(method, path, json=body, headers={"Authorization": "Bearer " + self.token_path.read_text().strip()})
        require(response.status_code in allowed, "Structural parser Kubernetes operation failed")
        return response.status_code, response.json()

    def job(self, authority, selected, *, create=False):
        manifest = job_manifest(authority, selected)
        path = f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs"
        code, value = self.request("GET", path + "/" + job_name(authority), allowed=(200, 404))
        if code == 404:
            require(create, "Structural parser job is absent; a new native attempt is required")
            code, value = self.request("POST", path, manifest, allowed=(201, 409))
            if code == 409:
                _, value = self.request("GET", path + "/" + job_name(authority))
        require(value["metadata"].get("annotations", {}).get("adp.io/parser-descriptor") == digest(selected))
        require(not value["metadata"].get("deletionTimestamp"))
        return value

    def pod(self, authority, selected, job):
        _, result = self.request(
            "GET", f"/api/v1/namespaces/{NAMESPACE}/pods?" + urlencode({"labelSelector": "adp.io/parser-attempt=" + job_name(authority)})
        )
        require(len(result["items"]) <= 1, "Structural parser attempt has multiple Pods")
        if not result["items"]:
            return None
        pod = result["items"][0]
        require(
            not pod["metadata"].get("deletionTimestamp")
            and any(
                owner.get("uid") == job["metadata"]["uid"] and owner.get("kind") == "Job" and owner.get("controller") is True
                for owner in pod["metadata"].get("ownerReferences", [])
            )
        )
        expected = job_manifest(authority, selected)["spec"]["template"]["spec"]
        spec = pod["spec"]
        for key in ("serviceAccountName", "automountServiceAccountToken", "enableServiceLinks", "restartPolicy", "nodeSelector"):
            require(spec.get(key) == expected[key], "Structural parser Pod isolation changed")
        # Kubernetes omits false-valued, non-pointer fields in its JSON readback.
        for key in ("hostNetwork", "hostPID", "hostIPC"):
            require(spec.get(key, False) is False, "Structural parser Pod isolation changed")
        require(spec["volumes"] == expected["volumes"] and not spec.get("ephemeralContainers"))
        require(all(spec.get("securityContext", {}).get(k) == v for k, v in expected["securityContext"].items()))
        for key in ("initContainers", "containers"):
            require(len(spec[key]) == len(expected[key]))
            for actual, wanted in zip(spec[key], expected[key], strict=True):
                for field in ("name", "image", "command", "env"):
                    require(actual.get(field) == wanted[field], "Structural parser container changed")
                mounts = [{**mount, "readOnly": mount.get("readOnly", False)} for mount in actual.get("volumeMounts", [])]
                require(mounts == wanted["volumeMounts"], "Structural parser mounts changed")
                require(all(actual.get("securityContext", {}).get(k, False if k == "privileged" else None) == v for k, v in SECURITY.items()))
                require(not any(actual.get(field) for field in ("envFrom", "restartPolicy", "args", "lifecycle", "volumeDevices", "workingDir")))
                require(actual["resources"]["limits"] == wanted["resources"]["limits"])
        for status in pod.get("status", {}).get("initContainerStatuses", []) + pod.get("status", {}).get("containerStatuses", []):
            if status.get("state", {}).get("running") or status.get("state", {}).get("terminated"):
                require(
                    status.get("imageID", "").endswith("@" + selected["image"].split("@", 1)[1]), "Structural parser image digest is not verified"
                )
        return pod

    def execute(self, pod, container, command, payload=b""):
        # All commands are server-selected; payload is bounded source bytes, never shell input.
        query = [("container", container), ("stdin", "true" if payload else "false"), ("stdout", "true"), ("stderr", "true"), ("tty", "false")]
        query += [("command", arg) for arg in ["python3", "-P", "/app/parser_transport.py", *command]]
        url = f"wss://kubernetes.default.svc/api/v1/namespaces/{NAMESPACE}/pods/{pod['metadata']['name']}/exec?" + urlencode(query)
        output, error, status = bytearray(), bytearray(), None
        with connect(
            url,
            ssl=self.ssl,
            subprotocols=["v4.channel.k8s.io"],
            proxy=None,
            additional_headers={"Authorization": "Bearer " + self.token_path.read_text().strip()},
            open_timeout=15,
            close_timeout=5,
            max_size=2 * CHUNK,
        ) as stream:
            if payload:
                for offset in range(0, len(payload), 65536):
                    stream.send(b"\x00" + payload[offset : offset + 65536])
            while status is None:
                frame = stream.recv(timeout=30)
                require(isinstance(frame, bytes) and frame, "Invalid parser transfer frame")
                if frame[0] == 1:
                    output.extend(frame[1:])
                elif frame[0] == 2:
                    error.extend(frame[1:])
                elif frame[0] == 3:
                    status = json.loads(frame[1:])
                require(len(output) <= 2 * CHUNK and len(error) <= 8192, "Parser transfer response exceeds limit")
        require(status.get("status") == "Success", "Structural parser transfer failed")
        return json.loads(output)

    def remove(self, authority, uid):
        self.request(
            "DELETE",
            f"/apis/batch/v1/namespaces/{NAMESPACE}/jobs/{job_name(authority)}",
            {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Foreground", "preconditions": {"uid": uid}},
            allowed=(200, 202, 404),
        )


def transfer(runtime, authority, selected, operation, args, *, expected_uid):
    # Reads and exact source chunks can repeat after an uncertain transport
    # result. receive() verifies stored bytes at the original offset. Every
    # attempt rechecks the original Job UID and Pod isolation; never recreate a
    # Job, repeat finalization, or retry a validation/admission refusal.
    attempts = 2 if operation in {"status", "stage", "receipt", "read"} else 1
    for attempt in range(attempts):
        try:
            return _transfer(runtime, authority, selected, operation, args, expected_uid=expected_uid)
        except (OSError, ConnectionClosed, httpx.TransportError):
            if attempt + 1 == attempts:
                raise


def _transfer(runtime, authority, selected, operation, args, *, expected_uid):
    job = runtime.job(authority, selected)
    require(job["metadata"]["uid"] == expected_uid, "Structural parser Job was replaced")
    pod = runtime.pod(authority, selected, job)
    if pod is None:
        require(operation == "status")
        return {"status": "pending"}
    states = {item["name"]: item.get("state", {}) for item in pod.get("status", {}).get("initContainerStatuses", [])}
    parsed = states.get("parser", {}).get("terminated")
    staged = states.get("stage", {}).get("terminated")
    failed = pod.get("status", {}).get("phase") == "Failed" or any(state.get("terminated", {}).get("exitCode", 0) != 0 for state in states.values())
    ready = (
        parsed is not None
        and parsed.get("exitCode") == 0
        and any(
            item["name"] == "export" and item.get("ready") is True and item.get("state", {}).get("running")
            for item in pod.get("status", {}).get("containerStatuses", [])
        )
    )
    if operation == "status":
        require(not args)
        return {
            "status": "failed"
            if failed
            else "complete"
            if ready
            else "parsing"
            if staged
            else "staging"
            if states.get("stage", {}).get("running")
            else "pending"
        }
    require(not failed)
    if operation == "stage":
        require(not staged and set(args) == {"offset", "data"} and type(args["offset"]) is int and isinstance(args["data"], str))
        require(len(args["data"]) <= 4 * ((CHUNK + 2) // 3))
        try:
            payload = base64.b64decode(args["data"], validate=True)
        except ValueError:
            raise HTTPException(409, "Invalid parser source encoding") from None
        require(
            payload
            and len(payload) <= CHUNK
            and 0 <= args["offset"] < selected["archive_bytes"]
            and args["offset"] + len(payload) <= selected["archive_bytes"]
        )
        return runtime.execute(pod, "stage", ["receive", str(args["offset"]), str(len(payload))], payload)
    if operation == "finalize":
        require(not args)
        if staged:
            require(staged.get("exitCode") == 0)
            return {"staged": True}
        return runtime.execute(pod, "stage", ["finalize"])
    require(ready, "Structural parser result is not ready")
    if operation == "receipt":
        require(not args)
        return runtime.execute(pod, "export", ["receipt"])
    if operation == "read":
        require(set(args) == {"offset"} and type(args["offset"]) is int and 0 <= args["offset"] <= MAX_OUTPUT_BYTES + CHUNK)
        return runtime.execute(pod, "export", ["read", str(args["offset"])])
    raise HTTPException(409, "Unknown structural parser operation")
