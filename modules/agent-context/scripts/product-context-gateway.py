#!/usr/bin/env python3
"""Declare only installed Product Context engines after grouped migration and image readback."""

import argparse
import hashlib
import json
import os
import re
import runpy
import subprocess
import time
from pathlib import Path


CONFIG_MAP = "adp-product-context-engines"
SCHEMA_READ = """import asyncio, json
from sqlalchemy import text
from src.shared.database import get_engine
async def read():
    async with get_engine().connect() as connection:
        result = await connection.execute(text('SELECT version_num FROM alembic_version ORDER BY version_num'))
        print(json.dumps(list(result.scalars())))
asyncio.run(read())"""


def command(args):
    return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=60)


class ReplicaInventoryPending(ValueError):
    """The complete selected pod inventory has not converged yet."""


def deployment_replicas(name, namespace, image, read, container_name=None, deployment=None):
    container_name = container_name or name
    deployment = deployment or json.loads(read(["kubectl", "get", "deployment", name, "-n", namespace, "-o", "json"]))
    spec, status = deployment["spec"], deployment["status"]
    desired = spec.get("replicas", 1)
    if (not isinstance(desired, int) or desired < 1
            or any(status.get(key) != desired for key in ("readyReplicas", "availableReplicas", "updatedReplicas"))
            or status.get("observedGeneration") != deployment["metadata"].get("generation")
            or not any(container.get("name") == container_name and container.get("image") == image
                       for container in spec["template"]["spec"]["containers"])):
        raise ValueError(f"{name} deployment differs from the selected release")
    selector = spec["selector"]["matchLabels"]
    labels = ",".join(f"{key}={value}" for key, value in sorted(selector.items()))
    pods = json.loads(read(["kubectl", "get", "pods", "-l", labels, "-n", namespace, "-o", "json"]))["items"]
    if len(pods) != desired or any(pod["metadata"].get("deletionTimestamp") for pod in pods):
        raise ReplicaInventoryPending(f"{name} replica inventory has extra, missing or terminating pods")
    for pod in pods:
        if (any(pod["metadata"].get("labels", {}).get(key) != value for key, value in selector.items())
                or not any(container.get("name") == container_name and container.get("image") == image
                           for container in pod["spec"]["containers"])
                or not any(container.get("name") == container_name
                           and container.get("imageID", "").endswith("@" + image.rsplit("@", 1)[-1])
                           and container.get("ready") is True for container in pod["status"]["containerStatuses"])):
            raise ValueError(f"{name} replica image is not verified")
    return deployment, pods


def wait_for_deployment_replicas(name, namespace, image, read, container_name=None,
                                 *, timeout=120, clock=None, sleep=None):
    """After rollout, wait for the entire inventory without omitting old pods.

    Kubernetes rollout status can succeed while old pods still terminate. Only
    that inventory convergence is retryable here; image/readiness/authority
    failures retain their immediate refusal. This loop performs reads only.
    """
    clock, sleep = clock or time.monotonic, sleep or time.sleep
    deadline = clock() + timeout
    while True:
        try:
            return deployment_replicas(name, namespace, image, read, container_name)
        except ReplicaInventoryPending as error:
            remaining = deadline - clock()
            if remaining <= 0:
                raise ValueError(f"{name} replica inventory did not converge within {timeout}s") from error
            sleep(min(2, remaining))


def verify_context(receipt, read=command):
    components = receipt["components"]
    deployment_replicas("context-mcp", "agent-context", components["door"]["image"], read)
    cronjob = json.loads(read(["kubectl", "get", "cronjob", "ingestion-refresh", "-n", "agent-context", "-o", "json"]))
    images = [container["image"] for container in cronjob["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]]
    if images != [components["ingestion"]["image"]]:
        raise ValueError("Ingestion worker differs from selected release")
    scaled = read(["kubectl", "get", "scaledjob", "ingestion-worker", "-n", "agent-context",
                   "--ignore-not-found", "-o", "json"])
    if scaled.strip():
        worker = json.loads(scaled)["spec"]["jobTargetRef"]["template"]["spec"]["containers"]
        if [container["image"] for container in worker] != images:
            raise ValueError("Scaled ingestion worker differs from selected release")


def verify_gateway(receipt, engines, read=command, *, qualification=None):
    selected = engines.split(",")
    if (not selected or len(set(selected)) != len(selected)
            or not set(selected) <= {"search-v1", "markdown-v1", "scip-v1"}
            or not receipt.get("schema_heads", {}).get("gateway")):
        raise ValueError("Only independently supported installed engines may be declared")
    if 'scip-v1' in selected:
        verifier = runpy.run_path(str(Path(__file__).with_name('product-parser-qualification.py')))
        verifier['verify'](receipt, qualification, read)
        verify_context(receipt, read)
    elif qualification is not None:
        raise ValueError('Parser qualification requires an explicit structural engine declaration')
    components = receipt["components"]
    gateway, pods = deployment_replicas("bedrockgateway", "adp-gateway", components["gateway"]["image"], read)
    references = next(container for container in gateway["spec"]["template"]["spec"]["containers"]
                      if container["name"] == "bedrockgateway").get("envFrom", [])
    if not any(ref.get("configMapRef", {}).get("name") == CONFIG_MAP
               and ref["configMapRef"].get("optional") is True for ref in references):
        raise ValueError("Gateway must retain the optional engine declaration across normal delivery")
    revisions = json.loads(read(["kubectl", "exec", "-n", "adp-gateway", pods[0]["metadata"]["name"],
                                 "-c", "bedrockgateway", "--", "python3", "-c", SCHEMA_READ]))
    if revisions != receipt["schema_heads"]["gateway"]:
        raise ValueError("Gateway migration head differs from selected release")
    return {"bedrockgateway": (gateway, pods, "bedrockgateway")}


def installed_writers(receipt, inventory, read=command):
    writer_script = Path(__file__).resolve().parents[3] / "modules/gateway/scripts/sync-gateway-writers.py"
    writer_contract = runpy.run_path(str(writer_script))
    bindings = writer_contract["bindings"](inventory)
    image = receipt["components"]["gateway"]["image"]
    registry = image.split("@", 1)[0]
    installed = {}
    for name, binding in bindings.items():
        if name == "bedrockgateway":
            continue
        raw = read(["kubectl", "get", "deployment", name, "-n", "adp-gateway",
                    "--ignore-not-found", "-o", "json"])
        if not raw.strip():
            if binding["enrollment"] == "maintained-chat":
                continue
            raise ValueError(f"Registered Gateway writer is absent: {name}")
        deployment = json.loads(raw)
        metadata = deployment["metadata"]
        containers = deployment["spec"]["template"]["spec"]["containers"]
        matching = [container for container in containers if container.get("name") == binding["container"]]
        if (metadata.get("name") != name or metadata.get("namespace") != "adp-gateway"
                or not metadata.get("uid") or not metadata.get("resourceVersion")
                or metadata.get("deletionTimestamp") or binding.get("uid", metadata["uid"]) != metadata["uid"]
                or deployment["spec"]["template"]["spec"].get("serviceAccountName") != "gateway-service"
                or len(matching) != 1 or matching[0].get("image") != image
                or writer_contract["entrypoint"](matching[0], registry) != binding["entrypoint"]):
            raise ValueError(f"Registered Gateway writer differs from selected release: {name}")
        _, pods = deployment_replicas(name, "adp-gateway", image, read, binding["container"], deployment)
        installed[name] = (deployment, pods, binding["container"])
    return installed


def declare(receipt, engines, read=command, run=subprocess.run, inventory="[]", *, qualification=None):
    installed = verify_gateway(receipt, engines, read, qualification=qualification)
    installed.update(installed_writers(receipt, inventory, read))
    manifest = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {
        "name": CONFIG_MAP, "namespace": "adp-gateway"},
        "data": {"PRODUCT_CONTEXT_AVAILABLE_ENGINES": engines}}
    if qualification is not None:
        manifest['data']['PRODUCT_STRUCTURE_PARSER_IMAGE'] = qualification['image']
    run(["kubectl", "apply", "-n", "adp-gateway", "-f", "-"], input=json.dumps(manifest),
        text=True, check=True, capture_output=True)
    for name, (deployment, _, container_name) in installed.items():
        if name != "bedrockgateway":
            containers = deployment["spec"]["template"]["spec"]["containers"]
            index = next(index for index, container in enumerate(containers) if container["name"] == container_name)
            references = containers[index].get("envFrom", [])
            reference = {"configMapRef": {"name": CONFIG_MAP, "optional": True}}
            if reference not in references:
                path = f"/spec/template/spec/containers/{index}/envFrom"
                patch = [{"op": "test", "path": "/metadata/uid", "value": deployment["metadata"]["uid"]},
                         {"op": "test", "path": "/metadata/resourceVersion", "value": deployment["metadata"]["resourceVersion"]},
                         {"op": "test", "path": f"/spec/template/spec/containers/{index}", "value": containers[index]},
                         {"op": "add", "path": path + "/-" if "envFrom" in containers[index] else path,
                          "value": reference if "envFrom" in containers[index] else [reference]}]
                run(["kubectl", "patch", "deployment", name, "-n", "adp-gateway", "--type=json",
                     "-p", json.dumps(patch)], check=True, capture_output=True)
                continue
        run(["kubectl", "rollout", "restart", f"deployment/{name}", "-n", "adp-gateway"],
            check=True, capture_output=True)
    for name in installed:
        run(["kubectl", "rollout", "status", f"deployment/{name}", "-n", "adp-gateway", "--timeout=1200s"],
            check=True, capture_output=True)
    config = json.loads(read(["kubectl", "get", "configmap", CONFIG_MAP, "-n", "adp-gateway", "-o", "json"]))
    if config.get("data") != manifest["data"]:
        raise ValueError("Gateway engine declaration was not retained")
    for name, (original, _, container_name) in installed.items():
        deployment, pods = wait_for_deployment_replicas(name, "adp-gateway", receipt["components"]["gateway"]["image"],
                                              read, container_name)
        if deployment["metadata"].get("uid") != original["metadata"].get("uid"):
            raise ValueError("Gateway writer identity changed during declaration")
        container = next(item for item in deployment["spec"]["template"]["spec"]["containers"]
                         if item["name"] == container_name)
        if {"configMapRef": {"name": CONFIG_MAP, "optional": True}} not in container.get("envFrom", []):
            raise ValueError("Gateway writer lost engine declaration reference")
        for pod in pods:
            value = read(["kubectl", "exec", "-n", "adp-gateway", pod["metadata"]["name"],
                          "-c", container_name, "--", "printenv", "PRODUCT_CONTEXT_AVAILABLE_ENGINES"])
            if value.strip() != engines:
                raise ValueError("Gateway replica lacks the declared engines")
            if qualification is not None:
                parser_image = read(['kubectl', 'exec', '-n', 'adp-gateway', pod['metadata']['name'],
                                     '-c', container_name, '--', 'printenv', 'PRODUCT_STRUCTURE_PARSER_IMAGE'])
                if parser_image.strip() != qualification['image']:
                    raise ValueError('Gateway replica lacks the qualified parser image')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--engines", default="")
    parser.add_argument("--verify-context", action="store_true")
    parser.add_argument('--parser-qualification', type=Path)
    parser.add_argument('--parser-qualification-sha256')
    args = parser.parse_args()
    raw = args.receipt.read_bytes()
    if not re.fullmatch(r"[0-9a-f]{64}", args.sha256) or hashlib.sha256(raw).hexdigest() != args.sha256:
        raise ValueError("Selected release receipt digest differs")
    qualification = None
    if args.parser_qualification is not None or args.parser_qualification_sha256 is not None:
        if args.parser_qualification is None or not re.fullmatch(r'[0-9a-f]{64}', args.parser_qualification_sha256 or ''):
            raise ValueError('Both exact parser qualification inputs are required')
        proof = args.parser_qualification.read_bytes()
        if len(proof) > 65536 or hashlib.sha256(proof).hexdigest() != args.parser_qualification_sha256:
            raise ValueError('Parser qualification receipt digest differs')
        qualification = json.loads(proof)
    if args.verify_context:
        verify_context(json.loads(raw))
    else:
        declare(json.loads(raw), args.engines, inventory=os.environ.get("ADP_GATEWAY_WRITER_INVENTORY", "[]"), qualification=qualification)


if __name__ == "__main__":
    main()
