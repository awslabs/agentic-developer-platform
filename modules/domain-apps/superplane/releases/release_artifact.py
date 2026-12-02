"""Assemble and consume a same-run, registry-confirmed installation release."""

import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import httpx
import yaml

MODULE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE))

from installation.config import Refusal, require  # noqa: E402
from installation.image_provenance import (  # noqa: E402
    ImageProvenance,
    SKYPILOT_BUILD_CONTRACT,
    reused_image_sources,
)
from installation.runner import Commands  # noqa: E402

COMPONENTS = {
    "api": "superplane-api",
    "controller": "superplane-controller",
    "monitor": "superplane-platform-monitor",
    "executor": "superplane-executor",
    "paid-worker": "superplane-paid-worker",
    "skypilot": "skypilot-api",
}


class Registry:
    def __init__(self, account, region):
        self.account, self.region = account, region

    def aws(self, *args):
        result = subprocess.run(
            ["aws", "--region", self.region, *args, "--output", "json"],
            capture_output=True,
            text=True,
            check=False,
        )
        require(result.returncode == 0, "Registry verification failed")
        try:
            return json.loads(result.stdout)
        except ValueError:
            raise Refusal("Registry returned invalid JSON") from None

    def verify(self, name, source, expected_digest=None):
        repository = source["repository"]
        provenance = (
            None
            if name == "skypilot-api"
            and source.get("build_contract") != SKYPILOT_BUILD_CONTRACT
            else ImageProvenance.from_source(name, source)
        )
        image_id = (
            "imageDigest=" + expected_digest
            if expected_digest
            else "imageTag=" + provenance.registry_tags[0]
        )
        details = self.aws(
            "ecr",
            "describe-images",
            "--repository-name",
            repository,
            "--image-ids",
            image_id,
        ).get("imageDetails", [])
        require(
            len(details) == 1
            and details[0].get("registryId") == self.account
            and details[0].get("repositoryName") == repository
            and re.fullmatch(r"sha256:[0-9a-f]{64}", str(details[0].get("imageDigest")))
            and details[0]["imageDigest"] != "sha256:" + "0" * 64
            and (
                expected_digest is None or details[0]["imageDigest"] == expected_digest
            ),
            "Registry image identity differs: " + name,
        )
        if provenance:
            provenance.verify_tags(details[0].get("imageTags", []))
        image_digest = details[0]["imageDigest"]
        manifests = self.aws(
            "ecr",
            "batch-get-image",
            "--repository-name",
            repository,
            "--image-ids",
            "imageDigest=" + image_digest,
        )
        require(
            not manifests.get("failures") and len(manifests.get("images", [])) == 1,
            "Registry image manifest unavailable: " + name,
        )
        raw = manifests["images"][0]["imageManifest"]
        require(
            "sha256:" + hashlib.sha256(raw.encode()).hexdigest() == image_digest,
            "Registry manifest digest differs: " + name,
        )
        try:
            config_digest = json.loads(raw)["config"]["digest"]
            require(
                re.fullmatch(r"sha256:[0-9a-f]{64}", config_digest),
                "Invalid image config digest",
            )
            download = self.aws(
                "ecr",
                "get-download-url-for-layer",
                "--repository-name",
                repository,
                "--layer-digest",
                config_digest,
            )
            response = httpx.get(
                download["downloadUrl"], timeout=30, follow_redirects=False
            )
            require(
                response.status_code == 200
                and "sha256:" + hashlib.sha256(response.content).hexdigest()
                == config_digest,
                "Registry image config digest differs: " + name,
            )
            config = response.json()
        except (KeyError, ValueError, httpx.HTTPError):
            raise Refusal("Registry image config unavailable: " + name) from None
        require(
            config.get("architecture") == "amd64" and config.get("os") == "linux",
            "Registry image platform differs: " + name,
        )
        if provenance:
            provenance.verify_labels(config.get("config", {}).get("Labels", {}))
        return image_digest


def assemble(
    base, sha, selected, outcomes, account, region, registry, commands, module
):
    require(re.fullmatch(r"[a-f0-9]{40}", sha), "Release needs an exact source SHA")
    require(re.fullmatch(r"[0-9]{12}", account), "Release needs a protected account")
    require(
        re.fullmatch(r"[a-z]{2}(-[a-z]+)+-[0-9]+", region),
        "Release needs a protected region",
    )
    require(
        isinstance(selected, list)
        and all(isinstance(value, str) for value in selected)
        and len(selected) == len(set(selected))
        and set(selected)
        <= set(COMPONENTS)
        | {"domain", "migrations", "worker", "gateway", "cli", "skypilot"},
        "Invalid release selection",
    )
    require(
        isinstance(outcomes, dict) and set(outcomes) == set(COMPONENTS),
        "Missing build outcomes",
    )
    for short in COMPONENTS:
        require(
            outcomes[short] == ("success" if short in selected else "skipped"),
            "Build result differs from release selection: " + short,
        )
    lock = copy.deepcopy(base)
    lock["source_revision"] = sha
    selected_images = {COMPONENTS[short] for short in selected if short in COMPONENTS}
    require(
        not set(lock.get("pending_images", {})) & set(lock.get("images", {})),
        "Release cannot contain both pending and resolved images",
    )
    for short, name in COMPONENTS.items():
        if short not in selected:
            continue
        source = lock.get("image_sources", {}).get(name)
        if source is None:
            source = lock["pending_images"].pop(name)
            lock.setdefault("image_sources", {})[name] = source
        require(
            source.get("ecr_repository")
            == ("adp-superplane-skypilot" if short == "skypilot" else "adp-" + name),
            "Build source repository differs: " + name,
        )
        source.update(
            registry=f"{account}.dkr.ecr.{region}.amazonaws.com",
            repository="adp-superplane-skypilot"
            if short == "skypilot"
            else "adp-" + name,
            source_revision=sha,
            tag=sha,
            resolved_by="Exact same-run ECR manifest and OCI config readback",
        )
        source.pop("publication_receipt", None)
        source.pop("selected_because", None)
        source.pop("blocked_by", None)
        source.pop("python_image", None)
        if short == "skypilot":
            source["build_contract"] = SKYPILOT_BUILD_CONTRACT
            source["source_path"] = "images/skypilot"
    retained = [
        name
        for name in base.get("images", {})
        if (
            name != "skypilot-api"
            or base["image_sources"][name].get("build_contract")
            == SKYPILOT_BUILD_CONTRACT
        )
        and name not in selected_images
    ]
    reuse = reused_image_sources(lock, retained, commands, module)
    require(
        set(lock["images"]) <= set(lock["image_sources"]) | selected_images,
        "Release image has no provenance source",
    )
    for name, source in lock["image_sources"].items():
        if name not in lock["images"] and name not in selected_images:
            continue
        require(
            source.get("registry") == f"{account}.dkr.ecr.{region}.amazonaws.com",
            "Release registry differs: " + name,
        )
        if name != "skypilot-api":
            require(
                source.get("repository") == "adp-" + name,
                "Release registry differs: " + name,
            )
        lock["images"][name] = registry.verify(
            name,
            source,
            None if name in selected_images else lock["images"][name],
        )
    receipt = {
        "version": 1,
        "environment": "dev",
        "source_revision": sha,
        "images": lock["images"],
        "reused_image_sources": reuse,
    }
    return lock, receipt


def verify_files(directory, sha, expected_sha256=None):
    lock_path, receipt_path = (
        directory / "release.lock.yaml",
        directory / "receipt.json",
    )
    raw = lock_path.read_bytes()
    lock = yaml.safe_load(raw)
    receipt = json.loads(receipt_path.read_text())
    require(
        receipt.get("version") == 1
        and receipt.get("environment") == "dev"
        and receipt.get("source_revision") == sha
        and receipt.get("lock_sha256") == hashlib.sha256(raw).hexdigest()
        and (expected_sha256 is None or receipt["lock_sha256"] == expected_sha256)
        and lock.get("source_revision") == sha
        and lock.get("images") == receipt.get("images"),
        "Release artifact differs from this run and its lock receipt",
    )
    return lock


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("assemble", "verify"))
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--selected")
    parser.add_argument("--outcomes")
    parser.add_argument("--account")
    parser.add_argument("--region")
    parser.add_argument("--expected-sha256")
    args = parser.parse_args()
    require(
        os.environ.get("GITHUB_EVENT_NAME") == "push"
        and os.environ.get("GITHUB_REF") == "refs/heads/main",
        "Release artifacts require the trusted main push",
    )
    require(
        subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        == args.source_sha,
        "Checkout does not match release source",
    )
    if args.mode == "verify":
        require(
            isinstance(args.expected_sha256, str)
            and re.fullmatch(r"[0-9a-f]{64}", args.expected_sha256),
            "Release consumer needs the producer lock digest",
        )
        verify_files(args.directory, args.source_sha, args.expected_sha256)
        return
    require(
        args.selected is not None
        and args.outcomes is not None
        and args.account
        and args.region,
        "Release assembly needs protected inputs",
    )
    registry = Registry(args.account, args.region)
    require(
        registry.aws("sts", "get-caller-identity").get("Account") == args.account,
        "Build account differs from protected configuration",
    )
    base = yaml.safe_load((MODULE / "releases/superplane.lock.yaml").read_text())
    lock, receipt = assemble(
        base,
        args.source_sha,
        json.loads(args.selected),
        json.loads(args.outcomes),
        args.account,
        args.region,
        registry,
        Commands(),
        MODULE,
    )
    args.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_path = args.directory / "release.lock.yaml"
    lock_path.write_text(yaml.safe_dump(lock, sort_keys=False))
    receipt["lock_sha256"] = hashlib.sha256(lock_path.read_bytes()).hexdigest()
    (args.directory / "receipt.json").write_text(
        json.dumps(receipt, sort_keys=True) + "\n"
    )
    verify_files(args.directory, args.source_sha)


if __name__ == "__main__":
    try:
        main()
    except (Refusal, OSError, subprocess.CalledProcessError) as error:
        print(f"Release artifact refused: {error}", file=sys.stderr)
        raise SystemExit(1) from None
