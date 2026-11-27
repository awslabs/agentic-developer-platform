#!/usr/bin/env python3
"""Complete the canonical Product checkpoint after matching schema and clients."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

from product_profile_inputs import live_setting

ROOT = Path(__file__).resolve().parents[2]
NAMESPACE = "adp-gateway"
FLAG = "BG_PRODUCT_PROFILE_ENABLED"
ONBOARDING_FLAG = "BG_PRODUCT_ONBOARDING_ENABLED"
CLI_FILES = ("command-manifest.json", "adp", "adp_common.py", "adp-login.py", "adp-admin.py", "adp-product.py", "adp-onboard.py", "install.sh")
PROOF = ("import asyncio,json,os; from src.products.runtime_proof_routes import process_proof; "
         "print(json.dumps({**asyncio.run(process_proof()),'source_revision':os.getenv('GATEWAY_RELEASE')}))")


def require(value, message):
    if not value:
        raise ValueError(message)


def command(argv, *, timeout=60):
    result = subprocess.run(argv, text=True, capture_output=True, timeout=timeout)
    require(result.returncode == 0, "Product checkpoint command failed; retain the checkpoint and reconcile before retrying")
    return result.stdout


def kubectl(*args):
    return json.loads(command(["kubectl", "-n", NAMESPACE, *args, "-o", "json"]))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def download(url):
    with build_opener(NoRedirect()).open(Request(url, headers={"Cache-Control": "no-cache"}), timeout=30) as response:
        payload = response.read(8 * 1024 * 1024 + 1)
    require(len(payload) <= 8 * 1024 * 1024, "Product client artifact exceeds its bound")
    return payload


def client_assets(root, origin):
    dist = root / "modules/gateway/frontend/dist"
    assets = {}
    size = 0
    for path in sorted(dist.rglob("*")):
        require(not path.is_symlink(), "Frontend artifacts must not be symlinks")
        if path.is_file():
            size += path.stat().st_size
            require(len(assets) < 256 and size <= 32 * 1024 * 1024 and path.stat().st_size <= 8 * 1024 * 1024,
                    "Frontend artifact inventory exceeds the release evidence bounds")
            assets[origin + "/" + quote(path.relative_to(dist).as_posix(), safe="/")] = hashlib.sha256(path.read_bytes()).hexdigest()
    require(origin + "/index.html" in assets, "Matching frontend build is missing; replay the frontend checkpoint")
    # Check the public entry point too: a stale default root object must not pass.
    assets[origin + "/"] = assets[origin + "/index.html"]
    for name in CLI_FILES:
        assets[origin + "/api/cli/" + name] = hashlib.sha256((root / "modules/gateway/cli" / name).read_bytes()).hexdigest()
    return assets


def verify_clients(assets, *, read=download, deadline_seconds=180):
    deadline = time.monotonic() + deadline_seconds
    def matches(item):
        url, digest = item
        try:
            return hashlib.sha256(read(url)).hexdigest() == digest
        except (OSError, ValueError):
            return False
    while True:
        with ThreadPoolExecutor(max_workers=8) as pool:
            if all(pool.map(matches, assets.items())):
                return
        require(time.monotonic() < deadline, "Served frontend or CLI differs from the selected release; Product admissions remain closed")
        time.sleep(3)


def container(document):
    values = [item for item in document["spec"]["template"]["spec"]["containers"] if item["name"] == "bedrockgateway"]
    require(len(values) == 1, "Gateway container is ambiguous")
    return values[0]


def flags(value):
    env = value.get("env", [])
    found = {key: [item for item in env if item.get("name") == key]
             for key in (FLAG, "BG_PRODUCT_ONBOARDING_ENABLED")}
    require(all(len(items) == 1 and items[0].get("value") in ("true", "false") and "valueFrom" not in items[0]
                for items in found.values()), "Product admission flags are ambiguous")
    return {key: items[0]["value"] for key, items in found.items()}


def check_deployment(value, image):
    require(value.get("kind") == "Deployment" and value["metadata"].get("namespace") == NAMESPACE
            and value["metadata"].get("name") == "bedrockgateway" and not value["metadata"].get("deletionTimestamp"),
            "Product checkpoint Gateway identity differs")
    replicas = value["spec"].get("replicas")
    status = value.get("status", {})
    require(type(replicas) is int and replicas > 0 and status.get("observedGeneration") == value["metadata"]["generation"]
            and status.get("updatedReplicas") == replicas and status.get("readyReplicas") == replicas
            and status.get("replicas") == replicas and container(value).get("image") == image,
            "Product checkpoint requires the ready selected Gateway image")
    return flags(container(value))


def check_proof(proof, source, head, cli_hash, expected_flags):
    require(proof.get("source_revision") == source and proof.get("database_heads") == [head]
            and proof.get("image_heads") == [head] and proof.get("cli_manifest_sha256") == cli_hash
            and proof.get("product_profile_enabled") == expected_flags[FLAG]
            and proof.get("product_onboarding_enabled") == expected_flags["BG_PRODUCT_ONBOARDING_ENABLED"],
            "Product schema, image, CLI contract or admissions differ from the selected release")


def activation_patch(deployment, desired=None):
    desired = desired if desired is not None else {FLAG: "true"}
    require(set(desired) <= {FLAG, ONBOARDING_FLAG} and all(value in ("true", "false") for value in desired.values()),
            "Invalid Product admission patch")
    target = container(deployment)
    index = deployment["spec"]["template"]["spec"]["containers"].index(target)
    before = flags(target)
    patch = [{"op": "test", "path": "/metadata/uid", "value": deployment["metadata"]["uid"]},
             {"op": "test", "path": "/metadata/resourceVersion", "value": deployment["metadata"]["resourceVersion"]}]
    for name, value in desired.items():
        if before[name] != value:
            env_index = next(i for i, entry in enumerate(target["env"]) if entry["name"] == name)
            patch.append({"op": "replace", "path": f"/spec/template/spec/containers/{index}/env/{env_index}/value", "value": value})
    return patch


def selected_onboarding(args, before, profile_selected, run):
    path = Path(str(args.checkpoint) + ".product-onboarding.json")
    require(path.exists() or not getattr(args, "require_onboarding_selection", False),
            "Product onboarding requires its canonical selection receipt")
    if not path.exists():
        # Older profile-only callers may preserve an already-running setting.
        # They cannot turn onboarding on without a bound selection receipt.
        return before[ONBOARDING_FLAG] == "true"
    selection = json.loads(path.read_text())
    require(all(selection.get("binding", {}).get(key) == getattr(args, key)
                for key in ("account", "region", "environment"))
            and selection.get("binding", {}).get("product_profile_selected") == str(profile_selected).lower(),
            "Product onboarding selection belongs to a different target or Product profile selection")
    name = f"/adp/{args.environment}/gateway/product-onboarding-enabled"
    setting = live_setting(json.loads(run(["aws", "ssm", "get-parameters", "--region", args.region,
                                          "--names", name, "--output", "json"])), name)
    require(type(setting) is bool and setting is selection.get("selected"),
            "Product onboarding setting changed after its selected Terraform apply")
    require(not setting or profile_selected, "Product onboarding requires Product profile admission")
    return setting


def activate(args, *, run=command, get=kubectl, read=download):
    require(re.fullmatch(r"[0-9]{12}", args.account) and re.fullmatch(r"[a-f0-9]{40}", args.source)
            and re.fullmatch(re.escape(args.account) + r"\.dkr\.ecr\." + re.escape(args.region)
                             + r"\.amazonaws\.com/adp-gateway@sha256:[a-f0-9]{64}", args.image),
            "Product checkpoint needs the exact account and immutable Gateway image")
    checkpoint = json.loads(args.checkpoint.read_text())
    require(all(checkpoint.get("binding", {}).get(key) == expected for key, expected in
                (("account", args.account), ("region", args.region), ("environment", args.environment), ("source", args.source))),
            "Product checkpoint target or source differs")
    name = f"/adp/{args.environment}/gateway/product-profile-enabled"
    setting = live_setting(json.loads(run(["aws", "ssm", "get-parameters", "--region", args.region,
                                          "--names", name, "--output", "json"])), name)
    selection = json.loads(Path(str(args.checkpoint) + ".product-profile.json").read_text())
    require(type(setting) is bool and setting is selection.get("selected"), "Product setting changed after its selected Terraform apply")
    deployment = get("get", "deployment", "bedrockgateway")
    before = check_deployment(deployment, args.image)
    onboarding = selected_onboarding(args, before, setting, run)
    desired = {FLAG: str(setting).lower(), ONBOARDING_FLAG: str(onboarding).lower()}
    result = {"source_revision": args.source, "image": args.image, "product_profile_enabled": setting,
              "product_onboarding_enabled": onboarding, "status": "verified"}
    if not setting:
        require(before == desired, "Product admission differs from the disabled selection")
        return result
    require(all(checkpoint.get("phases", {}).get(phase) == "complete" for phase in ("gateway", "frontend")),
            "Product activation requires completed Gateway and frontend checkpoints")
    helper = args.root / "modules/gateway/scripts/deployment-release-evidence.py"
    spec = importlib.util.spec_from_file_location("product_release_hashes", helper)
    evidence = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(evidence)
    head = evidence.migration_head(args.root / "modules/gateway/alembic/versions")
    cli_hash = hashlib.sha256((args.root / "modules/gateway/cli/command-manifest.json").read_bytes()).hexdigest()
    pods = get("get", "pods", "-l", "app=bedrockgateway")["items"]
    active = [pod for pod in pods if not pod["metadata"].get("deletionTimestamp")]
    require(len(active) == deployment["spec"]["replicas"], "Gateway replica inventory changed before Product activation")
    for pod in active:
        require(any(condition.get("type") == "Ready" and condition.get("status") == "True"
                    for condition in pod.get("status", {}).get("conditions", [])), "A Gateway pod is not Ready")
        proof = json.loads(run(["kubectl", "-n", NAMESPACE, "exec", pod["metadata"]["name"], "-c", "bedrockgateway",
                               "--", "python", "-c", PROOF]))
        check_proof(proof, args.source, head, cli_hash, before)
    domain = json.loads(run(["aws", "ssm", "get-parameter", "--region", args.region, "--name",
                             f"/adp/{args.environment}/gateway/cloudfront-domain", "--output", "json"]))["Parameter"]["Value"]
    require(re.fullmatch(r"[a-z0-9]+\.cloudfront\.net", domain), "Product client origin is not the selected CloudFront domain")
    assets = client_assets(args.root, "https://" + domain)
    verify_clients(assets, read=read)
    if before != desired:
        # Atomically update the two bounded admission fields; concurrency tests
        # refuse changed deployments and every other setting is preserved.
        # On an unknown outcome the checkpoint fails instead of replaying the patch.
        run(["kubectl", "-n", NAMESPACE, "patch", "deployment", "bedrockgateway", "--type=json",
             "-p", json.dumps(activation_patch(deployment, desired))])
        run(["kubectl", "-n", NAMESPACE, "rollout", "status", "deployment/bedrockgateway", "--timeout=300s"], timeout=330)
    after = get("get", "deployment", "bedrockgateway")
    observed = check_deployment(after, args.image)
    require(after["metadata"]["uid"] == deployment["metadata"]["uid"] and observed == desired,
            "Product activation readback differs from the selected admission settings")
    result.update(migration_head=head, cli_manifest_sha256=cli_hash, client_artifact_count=len(assets))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("account", "region", "environment", "source", "image"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--checkpoint", required=True, type=Path)
    parser.add_argument("--root", default=ROOT, type=Path)
    parser.add_argument("--require-onboarding-selection", action="store_true")
    args = parser.parse_args()
    try:
        result = activate(args)
        receipt = Path(str(args.checkpoint) + ".product-profile-activation.json")
        receipt.write_text(json.dumps(result, indent=2) + "\n")
        receipt.chmod(0o600)
        print("Product profile checkpoint verified; receipt: " + str(receipt))
    except (ValueError, OSError, KeyError, TypeError, subprocess.TimeoutExpired):
        parser.exit(1, "Product profile checkpoint failed. Preserve its evidence and reconcile before retrying; no model or Product create was dispatched.\n")
