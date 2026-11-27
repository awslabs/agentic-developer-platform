"""Select provisioned Context images from every changed path in a push."""

import json
import os
import re
import subprocess
from pathlib import Path, PurePosixPath


IMAGES = {"ingestion", "codegraph-context", "litellm-proxy", "deepwiki", "context-mcp"}
ALL_IMAGE_INPUTS = {
    "codebuild/bs-agent-context-image.yml",
    ".github/workflows/agent-context-images-build.yml",
    "modules/agent-context/scripts/select-build-images.py",
}


def select_images(paths):
    images = set()
    for name in paths:
        path = PurePosixPath(name)
        if "docs" in path.parts or path.name.startswith(("README", "CHANGELOG", "CONTRIBUTING")) or path.suffix == ".rst":
            continue
        if name in ALL_IMAGE_INPUTS or name.startswith("modules/gateway/security/stdlib/"):
            images.update(IMAGES)
        parts = path.parts
        if len(parts) > 3 and parts[:3] == ("modules", "agent-context", "images") and parts[3] in IMAGES:
            images.add(parts[3])
        if name.startswith("modules/agent-context/images/shared/"):
            images.update({"ingestion", "codegraph-context"})
        if name.startswith("modules/agent-context/pipeline/"):
            images.add("ingestion")
        if name.startswith("modules/agent-context/alembic/"):
            images.update({"context-mcp", "ingestion"})
        if name.startswith(("modules/agent-context/door/", "libs/python/adp-common/")):
            images.add("context-mcp")
        if name.startswith("modules/agent-context/personal_context/"):
            images.update({"context-mcp", "ingestion"})
    return sorted(images)


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    if os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch":
        image = event.get("inputs", {}).get("image", "all")
        if image != "all" and image not in IMAGES:
            raise ValueError("Unknown image")
        images = sorted(IMAGES) if image == "all" else [image]
    else:
        before, after = event["before"], event["after"]
        if any(not re.fullmatch(r"[0-9a-f]{40}", sha) for sha in (before, after)):
            raise ValueError("Push must identify immutable source revisions")
        if after != os.environ["GITHUB_SHA"]:
            raise ValueError("Push source differs from workflow source")
        if before == "0" * 40:
            images = sorted(IMAGES)
        else:
            paths = subprocess.check_output(
                ["git", "diff", "--no-renames", "--name-only", "-z", before, after, "--"], text=True
            ).split("\0")
            images = select_images(paths)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        output.write("matrix=" + json.dumps({"image": images}, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    main()
