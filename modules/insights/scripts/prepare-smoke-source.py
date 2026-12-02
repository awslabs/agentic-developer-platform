#!/usr/bin/env python3
"""Bundle tracked runtime contexts for the local, cloud-free PR builder."""

import importlib.util
from pathlib import Path
import subprocess
import sys
import zipfile


ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location(
    "publisher", ROOT / "modules/insights/scripts/publish-emitter-image.py"
)
publisher = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(publisher)


def prepare(output, root=ROOT):
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for service, paths in (
            ("emitter", publisher.EMITTER_CONTEXT_PATHS),
            ("worker", publisher.WORKER_CONTEXT_PATHS),
        ):
            context = subprocess.check_output(
                ["git", "archive", "--format=tar", "HEAD", "--", *paths], cwd=root
            )
            archive.writestr(f"insights-{service}-context.tar", context)
        for path in ("modules/insights/ci/smoke-images.sh",):
            archive.writestr(path, subprocess.check_output(["git", "show", f"HEAD:{path}"], cwd=root))


if __name__ == "__main__":
    prepare(sys.argv[1])
