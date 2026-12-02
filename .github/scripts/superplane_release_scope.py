"""Select release inputs from the complete trusted main-push diff."""

import json
import os
import re
import subprocess
from pathlib import Path

import yaml

MODULE = "modules/domain-apps/superplane/"
DOMAIN_DIRS = (
    "agent/",
    "auth/",
    "contracts/",
    "executor/",
    "images/",
    "infra/scripts/",
    "infra/account-factory/",
    "infra/account-provisioning/",
    "infra/workspaces/",
    "installation/",
    "integrations/",
    "k8s/",
    "migrations/",
    "releases/",
    "src/",
    "workspace_bootstrap/",
    "workspace_provisioning/",
)
SHARED_DIRS = (
    "libs/python/adp-common/",
    "libs/python/adp-provider-metadata/",
    "modules/harness/jobs/",
)
API_STAGED_DIRS = (
    "auth/",
    "contracts/",
    "executor/",
    "infra/account-factory/",
    "infra/account-provisioning/",
    "infra/workspaces/",
    "workspace_bootstrap/",
    "workspace_provisioning/",
    "src/superplane-controller/deploy/",
)
BUILD_COMPONENTS = ("api", "controller", "monitor", "executor", "paid-worker")
WORKFLOWS = {
    ".github/workflows/superplane-k8s-deploy.yml": None,
    ".github/workflows/superplane-migrate.yml": None,
    ".github/workflows/superplane-api-build.yml": "api",
    ".github/workflows/superplane-controller-build.yml": "controller",
    ".github/workflows/superplane-monitor-build.yml": "monitor",
    ".github/workflows/superplane-executor-build.yml": "executor",
    ".github/workflows/superplane-paid-worker-build.yml": "paid-worker",
}


def select(paths: list[str]) -> list[str]:
    components = set()
    for path in paths:
        if "/tests/" in path or path.endswith("/README.md"):
            continue
        if path.endswith((".md", ".rst")) and not path.startswith(
            (MODULE + "agent/skills/", MODULE + "agent/personas/")
        ):
            continue
        if path in WORKFLOWS or path == ".github/scripts/superplane_release_scope.py":
            components.add("domain")
            if path == ".github/scripts/superplane_release_scope.py":
                components.update(BUILD_COMPONENTS)
            elif WORKFLOWS.get(path):
                components.add(WORKFLOWS[path])
        elif path.startswith(MODULE):
            relative = path[len(MODULE) :]
            if relative.startswith(DOMAIN_DIRS) or relative in {
                "deploy.sh",
                "pyproject.toml",
            }:
                components.add("domain")
                if relative.startswith("src/superplane-api/"):
                    components.add("api")
                elif relative.startswith("src/superplane-controller/"):
                    components.add("controller")
                elif relative.startswith("src/superplane-platform-monitor/"):
                    components.add("monitor")
                elif relative.startswith(("auth/", "contracts/", "releases/")):
                    components.update(BUILD_COMPONENTS)
                elif relative.startswith("executor/"):
                    components.update({"executor", "paid-worker"})
                if relative.startswith(API_STAGED_DIRS) or relative == "pyproject.toml":
                    components.add("api")
                if (
                    relative.startswith(("agent/skills/", "agent/personas/"))
                    or relative == "agent/package-manifest.json"
                ):
                    components.add("worker")
                if relative == "releases/worker_package.py":
                    components.add("worker")
                if relative.startswith("migrations/"):
                    components.update({"migrations", "api", "skypilot"})
                if (
                    relative.startswith("images/skypilot/")
                    or relative == "infra/scripts/skypilot_release.py"
                ):
                    components.add("skypilot")
        elif path.startswith(SHARED_DIRS):
            components.add("domain")
            components.add("api")
            if path.startswith("modules/harness/jobs/"):
                components.update({"executor", "paid-worker"})
        elif path.startswith("modules/agent-factory/agent-worker-image/") or path in {
            "modules/agent-factory/gateway/scripts/stage-security-bundles.sh",
            "platform/scripts/publish-shared-image.sh",
            "codebuild/bs-agent-runtime.yml",
            ".github/workflows/agent-worker-image.yml",
        }:
            components.add("worker")
        elif path.startswith(
            ("modules/gateway/src/domain_proxy/", "modules/gateway/src/auth/")
        ):
            components.add("gateway")
        elif re.fullmatch(r"modules/gateway/cli/adp-superplane[^/]*\.py", path):
            components.add("cli")
    return sorted(components)


def changed_paths(before: str, source_sha: str) -> list[str]:
    if not re.fullmatch(r"[0-9a-f]{40}", before) or before == "0" * 40:
        raise ValueError("A nonzero main predecessor commit is required")
    if not re.fullmatch(r"[0-9a-f]{40}", source_sha):
        raise ValueError("A full source commit SHA is required")
    diff = subprocess.check_output(
        ["git", "diff", "--name-only", "--no-renames", "-z", before, source_sha, "--"]
    )
    return [path for path in diff.decode().split("\0") if path]


def incompatible_images(source_sha):
    root = Path.cwd()
    module = root / MODULE
    lock_path = module / "releases/superplane.lock.yaml"
    if not lock_path.is_file():
        return set()
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / MODULE))
    from installation.config import Refusal
    from installation.image_provenance import reused_image_sources

    lock = yaml.safe_load(lock_path.read_text())
    lock["source_revision"] = source_sha

    class GitCommands:
        def call(self, args):
            return subprocess.run(args, check=True, capture_output=True, text=True)

    missing = set()
    for short, name in (
        ("api", "superplane-api"),
        ("controller", "superplane-controller"),
        ("monitor", "superplane-platform-monitor"),
        ("executor", "superplane-executor"),
        ("paid-worker", "superplane-paid-worker"),
        ("skypilot", "skypilot-api"),
    ):
        if name not in lock["images"]:
            missing.add(short)
            continue
        if name == "superplane-paid-worker":
            if lock["image_sources"].get(name, {}).get("source_revision") != source_sha:
                missing.add(short)
            continue
        try:
            reused_image_sources(lock, (name,), GitCommands(), module)
        except (Refusal, subprocess.CalledProcessError):
            missing.add(short)
    return missing


def main() -> None:
    if (
        os.environ["RELEASE_EVENT"] != "push"
        or os.environ["RELEASE_REF"] != "refs/heads/main"
    ):
        raise ValueError("Automatic selection requires a main push")
    source_sha = os.environ["RELEASE_SHA"]
    components = select(changed_paths(os.environ["RELEASE_BEFORE"], source_sha))
    if components:
        components = sorted(set(components) | incompatible_images(source_sha))
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        output.write(f"selected={str(bool(components)).lower()}\n")
        output.write(f"components={json.dumps(components)}\n")
        output.write(f"source_sha={source_sha}\n")
        output.write("environment=dev\n")
    print("Selected dev release components: " + ", ".join(components or ["none"]))


if __name__ == "__main__":
    main()
