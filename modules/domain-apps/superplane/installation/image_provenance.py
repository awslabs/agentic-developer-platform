"""Exact registry-tag and OCI identity for an optional reviewed API Python base."""

from dataclasses import dataclass
import re

from .config import require

SKYPILOT_BUILD_CONTRACT = "skypilot-0.14.3-retained-v1"
SKYPILOT_EXISTING_CONTRACT = "skypilot-0.12.3-nebius-existing-v1"


def reused_image_sources(lock, components, commands, module):
    evidence = {}
    for name in components:
        revision = lock["image_sources"][name].get("source_revision")
        require(
            isinstance(revision, str) and re.fullmatch(r"[a-f0-9]{40}", revision),
            "Image needs an exact built revision: " + name,
        )
        if revision == lock["source_revision"]:
            continue
        require(
            name != "superplane-executor",
            "Executor must be built from the exact release revision, including shared contracts",
        )
        root = "modules/domain-apps/superplane/"
        context = "images/skypilot" if name == "skypilot-api" else "src/" + name
        paths = [root + context, root + "releases/build-image.sh"]
        if name == "superplane-api":
            paths.extend(
                root + path
                for path in (
                    "pyproject.toml",
                    "auth",
                    "contracts",
                    "infra/account-factory",
                    "infra/account-provisioning",
                    "workspace_bootstrap",
                    "workspace_provisioning",
                    "infra/workspaces",
                    "executor",
                    "src/superplane-controller/deploy/crds.yaml",
                )
            )
            paths.extend(("modules/harness/jobs", "libs/python/adp-provider-metadata"))
        trees_by_path = {}
        for path in paths:
            trees = [
                commands.call(
                    ["git", "-C", str(module), "rev-parse", sha + ":" + path]
                ).stdout.strip()
                for sha in (revision, lock["source_revision"])
            ]
            require(
                len(trees[0]) == 40 and trees[0] == trees[1],
                "Image build input differs from installation source: "
                + name
                + ": "
                + path,
            )
            trees_by_path[path] = trees[0]
        evidence[name] = {
            "built_revision": revision,
            "build_context_tree": trees_by_path[root + context],
            "build_input_trees": trees_by_path,
        }
    return evidence


@dataclass(frozen=True)
class ImageProvenance:
    component: str
    source_revision: str
    python_image: str | None = None
    existing_base: str | None = None

    @classmethod
    def from_source(cls, component, source):
        revision = source.get("source_revision")
        require(
            isinstance(revision, str) and re.fullmatch(r"[a-f0-9]{40}", revision),
            "Image provenance needs an exact source revision: " + component,
        )
        base = source.get("python_image")
        if "python_image" in source:
            require(
                component == "superplane-api"
                and isinstance(base, str)
                and len(base) <= 2048
                and re.fullmatch(r"[a-zA-Z0-9./:_-]+@sha256:[a-f0-9]{64}", base)
                and not base.endswith("@sha256:" + "0" * 64),
                "Selected Python base must be an exact API image reference",
            )
        existing = source.get("existing_base")
        if (
            "existing_base" in source
            or source.get("build_contract") == SKYPILOT_EXISTING_CONTRACT
        ):
            require(
                component == "skypilot-api"
                and base is None
                and source.get("build_contract") == SKYPILOT_EXISTING_CONTRACT
                and isinstance(existing, str)
                and re.fullmatch(r"[a-zA-Z0-9./:_-]+@sha256:[a-f0-9]{64}", existing)
                and not existing.endswith("@sha256:" + "0" * 64),
                "Existing SkyPilot derivative needs its exact base and contract",
            )
        return cls(component, revision, base, existing)

    @property
    def registry_tags(self):
        if self.existing_base is not None:
            return (
                self.source_revision
                + "-existing-"
                + self.existing_base.rsplit(":", 1)[1],
            )
        if self.python_image is None:
            return (self.source_revision, self.source_revision[:12])
        return (self.source_revision + "-py-" + self.python_image.rsplit(":", 1)[1],)

    def verify_tags(self, tags):
        require(
            isinstance(tags, list) and any(tag in self.registry_tags for tag in tags),
            "Registry does not bind image to source and selected base: "
            + self.component,
        )

    def verify_labels(self, labels):
        require(
            isinstance(labels, dict)
            and labels.get("org.opencontainers.image.revision") == self.source_revision
            and (
                self.component != "skypilot-api"
                or labels.get("com.adp.superplane.skypilot-contract")
                == (
                    SKYPILOT_EXISTING_CONTRACT
                    if self.existing_base
                    else SKYPILOT_BUILD_CONTRACT
                )
                and labels.get("org.opencontainers.image.source")
                == "modules/domain-apps/superplane/images/skypilot"
            )
            and (
                self.existing_base is None
                or labels.get("org.opencontainers.image.base.name")
                == self.existing_base
            )
            and (
                self.python_image is None
                or labels.get("org.opencontainers.image.base.name") == self.python_image
            ),
            "Image OCI provenance does not match source and selected base: "
            + self.component,
        )
