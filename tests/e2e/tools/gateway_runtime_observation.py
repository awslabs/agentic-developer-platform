"""Observe an installed gateway release without deploying or altering flow history."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CHECKS = ("gateway_rollout", "gateway_schema_cli", "gateway_health", "gateway_writers", "gateway_engine")
PROBE = """import asyncio,hashlib,json,os,urllib.request
from pathlib import Path
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from src.shared.database import get_engine
async def probe():
    engine=get_engine()
    try:
        async with engine.connect() as connection:
            await connection.execute(text('SET TRANSACTION READ ONLY'))
            await connection.execute(text("SET LOCAL statement_timeout = '8s'"))
            await connection.execute(text("SET LOCAL lock_timeout = '3s'"))
            heads=(await connection.execute(text('SELECT version_num FROM alembic_version'))).scalars().all()
        with urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=5) as response:
            health=json.load(response)
        print(json.dumps({
            'database_heads':sorted(heads),
            'image_heads':sorted(ScriptDirectory.from_config(Config('/app/alembic.ini')).get_heads()),
            'cli_manifest_sha256':hashlib.sha256(Path('/app/cli/command-manifest.json').read_bytes()).hexdigest(),
            'product_profile_enabled':os.getenv('BG_PRODUCT_PROFILE_ENABLED'),
            'product_onboarding_enabled':os.getenv('BG_PRODUCT_ONBOARDING_ENABLED'),
            'health':health.get('status'),
        }))
    finally:
        await engine.dispose()
asyncio.run(asyncio.wait_for(probe(), timeout=18))
"""


class ObservationFailed(ValueError):
    pass


def require(condition, code):
    if not condition:
        raise ObservationFailed(code)


def command(args, *, timeout=30, stage="read"):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=True)
    except (subprocess.SubprocessError, OSError) as exc:
        # Child output may contain database/provider diagnostics. Only the stage
        # goes into the public workflow log, never credentials or provider prose.
        raise ObservationFailed(stage + "_failed") from exc
    require(len(result.stdout) <= 8 * 1024 * 1024, stage + "_response_too_large")
    return result.stdout.strip()


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def expected_source(gateway_root, revision):
    checkout = gateway_root.resolve().parents[1]
    require(gateway_root.resolve() == checkout / "modules/gateway", "gateway_checkout_invalid")
    require(command(["git", "-C", str(checkout), "rev-parse", "HEAD"]) == revision, "source_checkout_changed")
    require(not command(["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=all", "--", "modules/gateway"]),
            "source_checkout_dirty")
    build = module("gateway_release_hashes", ROOT / "modules/gateway/scripts/deployment-release-evidence.py")
    return {
        "migration_head": build.migration_head(gateway_root / "alembic/versions"),
        "cli_manifest_sha256": hashlib.sha256((gateway_root / "cli/command-manifest.json").read_bytes()).hexdigest(),
    }


def serving_snapshot(deployment, replicas, pods, image):
    metadata, spec, status = deployment["metadata"], deployment["spec"], deployment.get("status", {})
    desired = spec.get("replicas", 1)
    containers = [c for c in spec["template"]["spec"]["containers"] if c["name"] == "bedrockgateway"]
    require(metadata.get("uid") and not metadata.get("deletionTimestamp") and type(desired) is int and 0 < desired <= 100
            and status.get("observedGeneration", 0) >= metadata["generation"]
            and all(status.get(k) == desired for k in ("updatedReplicas", "availableReplicas", "readyReplicas"))
            and len(containers) == 1 and containers[0]["image"] == image, "gateway_rollout_not_ready")
    owners = {r["metadata"]["uid"] for r in replicas["items"] if any(
        ref.get("uid") == metadata["uid"] and ref.get("controller") is True
        for ref in r["metadata"].get("ownerReferences", []))}
    live = [p for p in pods["items"] if not p["metadata"].get("deletionTimestamp")]
    require(len(live) == desired, "gateway_replica_inventory_changed")
    selected = []
    for pod in live:
        meta, state = pod["metadata"], pod.get("status", {})
        container = [c for c in state.get("containerStatuses", []) if c["name"] == "bedrockgateway"]
        require(meta.get("uid") and any(ref.get("uid") in owners and ref.get("controller") is True
                for ref in meta.get("ownerReferences", [])) and len(container) == 1
                and container[0].get("ready") is True and "running" in container[0].get("state", {})
                and isinstance(container[0].get("containerID"), str) and container[0]["containerID"]
                and meta.get("namespace") == metadata.get("namespace")
                and container[0].get("imageID", "").removeprefix("docker-pullable://") == image
                and any(c.get("type") == "Ready" and c.get("status") == "True" for c in state.get("conditions", [])),
                "gateway_pod_not_at_release")
        selected.append({"name": meta["name"], "uid": meta["uid"], "container_id": container[0].get("containerID")})
    return {"deployment_uid": metadata["uid"], "generation": metadata["generation"],
            "replicas": desired, "pods": sorted(selected, key=lambda p: p["name"])}


def verify_schema(proof, expected, profile, onboarding):
    require(proof.get("database_heads") == proof.get("image_heads") == [expected["migration_head"]]
            and proof.get("cli_manifest_sha256") == expected["cli_manifest_sha256"]
            and proof.get("product_profile_enabled") == profile
            and proof.get("product_onboarding_enabled") == onboarding, "gateway_schema_or_cli_mismatch")
    require(proof.get("health") == "healthy", "gateway_health_failed")


def observe(args):
    require(re.fullmatch(r"[0-9]{12}", args.account) and re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", args.region)
            and all(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", value) for value in (args.environment, args.cluster, args.namespace))
            and re.fullmatch(r"[0-9a-f]{40}", args.runtime_revision)
            and re.fullmatch(r"sha256:[0-9a-f]{64}", args.image_digest), "observation_target_invalid")
    image = f"{args.account}.dkr.ecr.{args.region}.amazonaws.com/adp-gateway@{args.image_digest}"

    def aws(*parts):
        return json.loads(command(["aws", *parts, "--region", args.region, "--output", "json"], stage="aws_read"))

    def kube(*parts):
        return json.loads(command(["kubectl", "-n", args.namespace, *parts, "-o", "json"], stage="cluster_read"))

    require(aws("sts", "get-caller-identity")["Account"] == args.account, "account_changed")
    cluster = command(["kubectl", "config", "view", "--minify", "-o", "jsonpath={.contexts[0].context.cluster}"])
    require(cluster == f"arn:aws:eks:{args.region}:{args.account}:cluster/{args.cluster}", "cluster_changed")
    images = aws("ecr", "describe-images", "--repository-name", "adp-gateway", "--image-ids", "imageTag=" + args.runtime_revision)["imageDetails"]
    require(len(images) == 1 and images[0]["imageDigest"] == args.image_digest
            and args.runtime_revision in images[0].get("imageTags", []), "runtime_source_image_mismatch")
    expected = expected_source(args.gateway_root, args.runtime_revision)

    def snapshot():
        deployment = kube("get", "deployment/bedrockgateway")
        selector = deployment["spec"]["selector"]
        require(not selector.get("matchExpressions") and selector.get("matchLabels"), "gateway_selector_changed")
        labels = ",".join(f"{k}={v}" for k, v in sorted(selector["matchLabels"].items()))
        return serving_snapshot(deployment, kube("get", "replicasets", "-l", labels), kube("get", "pods", "-l", labels), image)

    before = snapshot()
    with tempfile.TemporaryDirectory(prefix="adp-runtime-observation-") as temporary:
        report = Path(temporary) / "writers.json"
        command([sys.executable, str(ROOT / "modules/gateway/scripts/sync-gateway-writers.py"), "--verify-only",
                 "--image", image, "--account", args.account, "--region", args.region, "--cluster", args.cluster,
                 "--namespace", args.namespace, "--gateway-root", str(args.gateway_root), "--source-revision", args.runtime_revision,
                 "--report", str(report), "--timeout", "180"], timeout=240, stage="gateway_writers")
        writers = json.loads(report.read_text())
        require(writers.get("status") == "verified" and writers.get("source_revision") == args.runtime_revision
                and writers.get("image") == image and writers.get("worker_trust", {}).get("status") == "verified",
                "gateway_writers_unverified")

    def probe(pod):
        proof = json.loads(command(["kubectl", "-n", args.namespace, "exec", "pod/" + pod["name"],
                                    "-c", "bedrockgateway", "--", "python", "-c", PROBE], timeout=25, stage="gateway_schema"))
        verify_schema(proof, expected, args.profile_enabled, args.onboarding_enabled)
        return {"pod_uid": pod["uid"], **proof}

    with ThreadPoolExecutor(max_workers=4) as pool:
        schemas = list(pool.map(probe, before["pods"]))
    engine = json.loads(command([sys.executable, str(ROOT / "modules/gateway/scripts/sync-gateway-engine.py"),
                                 "--verify-only", "--image", image, "--account", args.account, "--region", args.region,
                                 "--environment", args.environment, "--namespace", args.namespace], timeout=90, stage="gateway_engine"))
    require(engine.get("status") == "verified" and engine.get("image") == image, "gateway_engine_unverified")
    require(snapshot() == before, "gateway_changed_during_observation")
    return {
        "evidence_schema": "gateway-runtime-observation/v1", "component": "gateway-backend",
        "runtime_revision": args.runtime_revision, "image_digest": args.image_digest,
        "account_id": args.account, "region": args.region, "environment": args.environment,
        "resource_id": args.cluster + "/" + args.namespace, "observed_at": datetime.now(UTC).isoformat(),
        "rollout": before, "schemas": schemas, "engine": engine,
        "writers": {"deployments": len(writers["deployments"]), "pods": len(writers["pods"]),
                    "source_hashes": writers["expected_source_hashes"], "status": "verified"},
        "checks": [{"id": name, "outcome": "passed"} for name in CHECKS],
        "cleanup": "not_required", "live_acceptance": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("account", "region", "environment", "cluster", "namespace", "runtime-revision", "image-digest"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--gateway-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--profile-enabled", choices=("true", "false"), required=True)
    parser.add_argument("--onboarding-enabled", choices=("true", "false"), required=True)
    args = parser.parse_args()
    try:
        result = observe(args)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            result.update(source_revision=os.environ["GITHUB_SHA"], definition_revision=os.environ["GITHUB_SHA"],
                          collector_revision=os.environ["ADP_OBSERVER_REVISION"], run_id=os.environ["GITHUB_RUN_ID"],
                          run_attempt=os.environ["GITHUB_RUN_ATTEMPT"], repository_id=int(os.environ["GITHUB_REPOSITORY_ID"]))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x") as output:
            json.dump(result, output, indent=2)
            output.write("\n")
        print(json.dumps({"status": "verified", "runtime_revision": args.runtime_revision, "replicas": result["rollout"]["replicas"]}))
    except (ObservationFailed, ValueError, KeyError, OSError) as exc:
        code = str(exc) if isinstance(exc, ObservationFailed) else "gateway_observation_invalid"
        print(json.dumps({"status": "failed", "reason": code}), file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
