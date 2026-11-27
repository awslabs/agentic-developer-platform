#!/usr/bin/env python3
"""Prove the handoff reached current Ready Pods, without reading Secret values."""
from __future__ import annotations

import copy
import json
import sys

# Explicit opt-out is needed: dropping inherited annotations allows the workload
# auto-annotator to re-enable injection. Keep namespace admission unchanged.
INSTRUMENTATION_OPT_OUT = {
    prefix + language: "false"
    for prefix in ("cloudwatch.aws.amazon.com/auto-annotate-",
                   "instrumentation.opentelemetry.io/inject-")
    for language in ("java", "nodejs", "python", "dotnet")
}


def instrumentation_patch(deployment: dict) -> list[dict]:
    """Only the owned fixture's workload and Pod-template annotations change."""
    return [
        {"op": "add", "path": path, "value": {
            **(metadata.get("annotations") or {}), **INSTRUMENTATION_OPT_OUT}}
        for path, metadata in (
            ("/metadata/annotations", deployment["metadata"]),
            ("/spec/template/metadata/annotations", deployment["spec"]["template"]["metadata"]),
        )
    ]


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def controller(obj: dict, kind: str, uid: str) -> bool:
    refs = [r for r in obj.get("metadata", {}).get("ownerReferences", []) if r.get("controller") is True]
    return len(refs) == 1 and refs[0].get("kind") == kind and refs[0].get("uid") == uid


def template_without_hash(template: dict) -> dict:
    value = copy.deepcopy(template)
    value.get("metadata", {}).get("labels", {}).pop("pod-template-hash", None)
    return value


def verify_readiness(expected: dict, deployment: dict, replicasets: dict,
                     pods: dict, secret: str) -> dict:
    """Reject availability from a previous revision or a foreign/current-unready Pod."""
    md = deployment["metadata"]
    original = expected["metadata"]
    for key in ("uid", "name", "namespace", "generation"):
        require(md.get(key) == original.get(key) and md.get(key) is not None,
                f"Deployment {key} changed during handoff")
    require(not md.get("deletionTimestamp"), "Deployment is deleting")
    template = deployment["spec"]["template"]
    require(template == expected["spec"]["template"], "Deployment template changed during handoff")
    desired = deployment["spec"].get("replicas", 1)
    require(desired == expected["spec"].get("replicas", 1) == 1, "fixture must have exactly one replica")
    status = deployment.get("status", {})
    require(status.get("observedGeneration", 0) >= md["generation"], "Deployment generation is not observed")
    require(all(status.get(k, 0) == desired for k in
                ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas"))
            and status.get("unavailableReplicas", 0) == 0,
            "Deployment rollout is incomplete; old availability is not current readiness")
    require(not any(c.get("type") == "ReplicaFailure" and c.get("status") == "True"
                    for c in status.get("conditions", [])), "Deployment has ReplicaFailure")
    revision = md.get("annotations", {}).get("deployment.kubernetes.io/revision")
    require(bool(revision), "Deployment has no observed revision")
    owned = [r for r in replicasets.get("items", [])
             if controller(r, "Deployment", md["uid"])
             and r.get("metadata", {}).get("namespace") == md["namespace"]]
    current = [r for r in owned
               if r.get("metadata", {}).get("annotations", {}).get("deployment.kubernetes.io/revision") == revision
               and template_without_hash(r["spec"]["template"]) == template_without_hash(template)]
    require(len(current) == 1, "no unique current ReplicaSet owned by original Deployment")
    rs = current[0]
    require(bool(rs["metadata"].get("uid")) and not rs["metadata"].get("deletionTimestamp"), "current ReplicaSet is deleting or has no UID")
    require(rs.get("spec", {}).get("replicas") == desired, "current ReplicaSet is not scaled to desired replicas")
    active = [p for p in pods.get("items", []) if not p.get("metadata", {}).get("deletionTimestamp")]
    require(len(active) == desired, "fixture selector has missing, extra or old active Pods")
    image = next(c["image"] for c in template["spec"]["containers"] if c["name"] == "bedrockgateway")
    require("@sha256:" in image, "fixture image is not digest-pinned")
    for p in active:
        pm = p["metadata"]
        require(pm.get("namespace") == md["namespace"] and bool(pm.get("uid"))
                and controller(p, "ReplicaSet", rs["metadata"]["uid"]),
                "Pod is not controlled by current original-owned ReplicaSet")
        require(p.get("status", {}).get("phase") == "Running"
                and any(c.get("type") == "Ready" and c.get("status") == "True"
                        for c in p.get("status", {}).get("conditions", [])), "current Pod is not Running and Ready")
        workload_annotations = md.get("annotations", {})
        require(isinstance(workload_annotations, dict)
                and all(workload_annotations.get(k) == v for k, v in INSTRUMENTATION_OPT_OUT.items()),
                "fixture workload instrumentation opt-out is missing or changed")
        # The CloudWatch workload admission webhook consumes explicit workload
        # opt-outs and may remove the corresponding Pod-template annotations.
        # A resulting Ready Pod can therefore have no language annotations.
        # Workload intent remains mandatory; a present template/Pod value must
        # still be exactly "false", and actual injected init-containers fail below.
        for metadata in (template["metadata"], pm):
            annotations = metadata.get("annotations", {})
            require(isinstance(annotations, dict)
                    and all(k not in annotations or annotations[k] == v
                            for k, v in INSTRUMENTATION_OPT_OUT.items()),
                    "fixture template/Pod instrumentation opt-out is enabled or malformed")
        require(not any(c.get("name", "").startswith("opentelemetry-auto-instrumentation-")
                        for c in p["spec"].get("initContainers", [])), "Pod contains auto-injected instrumentation")
        containers = [c for c in p["spec"]["containers"] if c.get("name") == "bedrockgateway"]
        require(len(containers) == 1 and containers[0].get("image") == image, "current Pod gateway image differs")
        env = containers[0].get("env", [])
        provenance = [e for e in env if e.get("name") == "BG_APIGW_PROVENANCE_SECRET"]
        trust = [e for e in env if e.get("name") == "BG_TRUST_APIGW_HEADERS"]
        require(len(provenance) == 1 and provenance[0].get("valueFrom", {}).get("secretKeyRef") ==
                {"name": secret, "key": "BG_APIGW_PROVENANCE_SECRET"}, "current Pod has wrong provenance Secret reference")
        require(len(trust) == 1 and trust[0].get("value") == "true" and "valueFrom" not in trust[0],
                "current Pod does not enable fixture trust")
    return {"status": "current_pod_trust_ready", "deployment_uid": md["uid"],
            "generation": md["generation"], "revision": revision,
            "replicaset_uid": rs["metadata"]["uid"],
            "pod_uids": [p["metadata"]["uid"] for p in active],
            "provenance_secret_name": secret, "provenance_secret_key": "BG_APIGW_PROVENANCE_SECRET",
            "image": image}


if __name__ == "__main__":
    try:
        print(json.dumps(verify_readiness(*(json.load(open(p)) for p in sys.argv[1:5]), sys.argv[5]), indent=2))
    except (ValueError, KeyError, StopIteration) as exc:
        sys.exit(f"fixture handoff readiness failed: {exc}")
