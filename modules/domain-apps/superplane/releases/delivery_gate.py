"""Read-only compatibility gate for independently owned dev delivery lanes."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.request import Request, urlopen

MODULE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE))
sys.path.insert(0, str(MODULE.parents[1] / "gateway"))

from deployment_evidence.store import EvidenceStore  # noqa: E402
from installation.config import Refusal, require  # noqa: E402
from releases.release_artifact import verify_files  # noqa: E402
from releases.worker_package import expected_package, verify_image  # noqa: E402

GATEWAY_INPUTS = (
    "modules/gateway/src/",
    "modules/gateway/cli/",
    "modules/gateway/Dockerfile",
    "modules/gateway/deployment_evidence/",
    "modules/gateway/scripts/",
    ".github/workflows/gateway-deploy.yml",
    "modules/agent-factory/skills/",
    "modules/domain-apps/superplane/auth/",
    "contracts/",
    "libs/python/adp-common/",
    "libs/python/adp-provider-metadata/",
)
WORKER_INPUTS = (
    "modules/agent-factory/agent-worker-image/",
    "modules/agent-factory/agent/",
    "modules/agent-factory/codex-harness/",
    "modules/agent-factory/codex-reviewer/",
    "modules/agent-factory/rules/",
    "modules/agent-factory/skills/",
    "modules/agent-factory/task-agents/investigator/",
    "modules/domain-apps/superplane/agent/",
    "modules/gateway/src/admin/persona_models/",
    "modules/gateway/scripts/sync-gateway-writers.py",
    "modules/gateway/security/stdlib/",
    "modules/tools/task-sdk/",
    "modules/harness/jobs/",
    "platform/scripts/rollout-worker-image.py",
    "platform/scripts/publish-shared-image.sh",
    "modules/domain-apps/superplane/releases/worker_package.py",
    "codebuild/bs-agent-runtime.yml",
    ".github/workflows/agent-worker-image.yml",
    "contracts/",
    "libs/python/adp-common/",
)
SHA = r"[a-f0-9]{40}"
DIGEST = r"sha256:[a-f0-9]{64}"


def command(*args):
    return subprocess.check_output(args, text=True, timeout=30)


def json_command(*args):
    return json.loads(command(*args))


def compatible(previous, source, paths, git=command):
    require(
        isinstance(previous, str) and re.fullmatch(SHA, previous),
        "Delivery source must be immutable",
    )
    require(
        subprocess.run(
            ["git", "merge-base", "--is-ancestor", previous, source],
            check=False,
            capture_output=True,
            timeout=30,
        ).returncode
        == 0,
        "Delivery source does not precede the selected release",
    )
    require(
        not git("git", "diff", "--name-only", previous, source, "--", *paths),
        "Retained delivery changed incompatible inputs",
    )


def validate(
    lock, selected, gateway, worker, observed, *, account, region, git=command
):
    source = lock["source_revision"]
    require(
        isinstance(selected, list) and all(isinstance(item, str) for item in selected),
        "Release selection is invalid",
    )
    require(
        gateway.get("component") == "gateway-backend"
        and gateway.get("account_id") == account
        and gateway.get("region") == region
        and re.fullmatch(DIGEST, str(gateway.get("image_digest")))
        and observed.get("gateway_image")
        == f"{account}.dkr.ecr.{region}.amazonaws.com/adp-gateway@{gateway.get('image_digest')}",
        "Gateway receipt or deployed image differs from the protected target",
    )
    gateway_source = gateway.get("source_revision")
    require(
        isinstance(gateway_source, str) and re.fullmatch(SHA, gateway_source),
        "Gateway release source is invalid",
    )
    if {"gateway", "cli"} & set(selected):
        require(
            gateway_source == source,
            "Selected Gateway and CLI must finish at this source",
        )
    else:
        compatible(gateway_source, source, GATEWAY_INPUTS, git)
    manifest = git(
        "git", "show", f"{gateway_source}:modules/gateway/cli/command-manifest.json"
    )
    require(
        gateway.get("cli_manifest_sha256")
        == hashlib.sha256(manifest.encode()).hexdigest(),
        "Gateway CLI manifest differs from its source",
    )
    worker_source = worker.get("revision")
    require(
        isinstance(worker_source, str) and re.fullmatch(SHA, worker_source),
        "Worker deployment source is invalid",
    )
    expected_image = f"{account}.dkr.ecr.{region}.amazonaws.com/adp-agent-runtime@"
    worker_image = worker.get("image")
    require(
        isinstance(worker_image, str)
        and worker_image.startswith(expected_image)
        and re.fullmatch(DIGEST, worker_image[len(expected_image) :])
        and worker_image == observed.get("worker_image")
        and worker_image[len(expected_image) :]
        == observed.get("worker_registry_digest")
        and worker_image[len(expected_image) :]
        in observed.get("gateway_worker_trust", []),
        "Worker receipt, registry, deployed image and Gateway trust differ",
    )
    if "worker" in selected:
        require(worker_source == source, "Selected worker must finish at this source")
    else:
        compatible(worker_source, source, WORKER_INPUTS, git)
    package = expected_package(
        lambda path: git("git", "show", f"{worker_source}:{path}").encode()
    )
    require(
        observed.get("worker_package")
        == {"image": worker_image, **package, "helper_verified": True},
        "Worker is missing the source-matched installed Superplane package",
    )
    return {
        "source_revision": source,
        "gateway_source_revision": gateway_source,
        "gateway_digest": gateway["image_digest"],
        "cli_manifest_sha256": gateway["cli_manifest_sha256"],
        "worker_source_revision": worker_source,
        "worker_image": worker_image,
        "worker_package": observed["worker_package"],
    }


def github_runs(repository, token):
    require(
        re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository),
        "Repository is invalid",
    )
    for page in range(1, 4):
        request = Request(
            f"https://api.github.com/repos/{repository}/actions/workflows/gateway-deploy.yml/runs?branch=main&per_page=100&page={page}",
            headers={
                "Authorization": "Bearer " + token,
                "Accept": "application/vnd.github+json",
            },
        )
        with urlopen(request, timeout=20) as response:
            runs = json.load(response)["workflow_runs"]
        yield from (
            run
            for run in runs
            if run.get("event") == "push"
            and run.get("head_branch") == "main"
            and run.get("conclusion") == "success"
        )
        if len(runs) < 100:
            break


def receipt_from_gateway(
    store, runs, *, account, region, repository, repository_id, source, selected
):
    for run in runs:
        revision = run.get("head_sha")
        if not isinstance(revision, str) or not re.fullmatch(SHA, revision):
            continue
        if {"gateway", "cli"} & set(selected) and revision != source:
            continue
        if subprocess.run(
            ["git", "merge-base", "--is-ancestor", revision, source],
            check=False,
            capture_output=True,
            timeout=30,
        ).returncode:
            continue
        if not {"gateway", "cli"} & set(selected) and command(
            "git", "diff", "--name-only", revision, source, "--", *GATEWAY_INPUTS
        ):
            continue
        result = store.read(
            account=account,
            environment="dev",
            region=region,
            repository=repository,
            repository_id=repository_id,
            run_id=run["id"],
            attempt=run["run_attempt"],
            kind="release",
            name="gateway-backend",
            workflow_path=".github/workflows/gateway-deploy.yml",
            workflow_revision=revision,
        )
        if result is not None:
            payload = json.loads(result[0])
            require(
                payload.get("source_revision") == revision,
                "Signed Gateway delivery belongs to a different source",
            )
            return payload, result[2]
    raise Refusal(
        "No compatible signed Gateway release evidence from a successful main push"
    )


def observe_package(account, region, revision, image):
    registry = f"{account}.dkr.ecr.{region}.amazonaws.com"
    subprocess.run(
        ["docker", "login", "--username", "AWS", "--password-stdin", registry],
        input=command("aws", "ecr", "get-login-password", "--region", region),
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    subprocess.run(
        ["docker", "pull", image], check=True, capture_output=True, timeout=600
    )
    package = expected_package(
        lambda path: command("git", "show", f"{revision}:{path}").encode()
    )
    return verify_image(image, package)


def observe(account, region, *, source=None, selected=()):
    worker = json_command(
        "aws",
        "ssm",
        "get-parameter",
        "--name",
        "/adp/dev/webhook-ingress/deployed-worker-image",
        "--region",
        region,
        "--output",
        "json",
    )["Parameter"]["Value"]
    worker = json.loads(worker)
    gateway = json_command(
        "kubectl",
        "get",
        "deployment",
        "bedrockgateway",
        "-n",
        "adp-gateway",
        "-o",
        "json",
    )
    workers = json_command(
        "kubectl",
        "get",
        "scaledjob",
        "agent-scaledjob",
        "-n",
        "adp-agents",
        "-o",
        "json",
    )
    trust = json_command(
        "aws",
        "ssm",
        "get-parameter",
        "--name",
        "/adp/dev/gateway/agent-authority-worker-images",
        "--with-decryption",
        "--region",
        region,
        "--output",
        "json",
    )["Parameter"]["Value"].split(",")
    revision = worker.get("revision", "")
    require(re.fullmatch(SHA, str(revision)), "Worker pin has no source revision")
    require(
        "worker" not in selected or revision == source,
        "Selected worker must finish at this source",
    )
    details = json_command(
        "aws",
        "ecr",
        "describe-images",
        "--repository-name",
        "adp-agent-runtime",
        "--image-ids",
        "imageTag=" + revision,
        "--region",
        region,
        "--output",
        "json",
    )["imageDetails"]
    require(
        len(details) == 1
        and details[0].get("registryId") == account
        and details[0].get("repositoryName") == "adp-agent-runtime"
        and revision in details[0].get("imageTags", []),
        "Worker registry provenance is missing",
    )
    image = f"{account}.dkr.ecr.{region}.amazonaws.com/adp-agent-runtime@{details[0]['imageDigest']}"
    installed = observe_package(account, region, revision, image)
    return worker, {
        "gateway_image": next(
            item["image"]
            for item in gateway["spec"]["template"]["spec"]["containers"]
            if item["name"] == "bedrockgateway"
        ),
        "worker_image": workers["spec"]["jobTargetRef"]["template"]["spec"][
            "containers"
        ][0]["image"],
        "worker_registry_digest": details[0]["imageDigest"],
        "gateway_worker_trust": trust,
        "worker_package": installed,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--selected", required=True)
    parser.add_argument("--account", required=True)
    parser.add_argument("--region", required=True)
    args = parser.parse_args()
    require(os.getenv("GH_TOKEN"), "Trusted GitHub run lookup requires a token")
    require(re.fullmatch(r"[0-9]{12}", args.account), "Protected account is invalid")
    require(
        re.fullmatch(r"[a-z]{2}(-[a-z]+)+-[0-9]+", args.region),
        "Protected region is invalid",
    )
    require(
        args.source_sha == os.environ.get("GITHUB_SHA"),
        "Release source is not this trusted run",
    )
    lock = verify_files(args.directory, args.source_sha, args.expected_sha256)
    selected = json.loads(args.selected)
    repository = os.environ["GITHUB_REPOSITORY"]
    deadline = time.monotonic() + 1800
    while True:
        try:
            evidence, reference = receipt_from_gateway(
                EvidenceStore(),
                github_runs(repository, os.environ["GH_TOKEN"]),
                account=args.account,
                region=args.region,
                repository=repository,
                repository_id=int(os.environ["GITHUB_REPOSITORY_ID"]),
                source=args.source_sha,
                selected=selected,
            )
            worker, observed = observe(
                args.account, args.region, source=args.source_sha, selected=selected
            )
            result = validate(
                lock,
                selected,
                evidence,
                worker,
                observed,
                account=args.account,
                region=args.region,
            )
            break
        except Refusal as exc:
            if (
                str(exc)
                not in {
                    "No compatible signed Gateway release evidence from a successful main push",
                    "Selected worker must finish at this source",
                }
                or time.monotonic() >= deadline
            ):
                raise
            time.sleep(30)
    result["gateway_evidence"] = reference
    target = args.directory / "delivery-receipt.json"
    target.write_text(json.dumps(result, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
