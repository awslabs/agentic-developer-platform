#!/usr/bin/env bash
set -euo pipefail

wheel="${1:?usage: build-workers.sh SHARED_WHEEL OUTPUT_ZIP}"
output="${2:?usage: build-workers.sh SHARED_WHEEL OUTPUT_ZIP}"
wheel="$(realpath "$wheel")"
test -f "$wheel"
mkdir -p "$(dirname "$output")"
output="$(realpath -m "$output")"
staging="$(mktemp -d)"
trap 'rm -rf "$staging"' EXIT
python3 -m pip install --target "$staging/site" "$wheel[devops-worker]"
WHEEL="$wheel" STAGING="$staging" OUTPUT="$output" python3 - <<'PY'
import hashlib
import json
import os
import zipfile
from pathlib import Path

wheel = Path(os.environ["WHEEL"])
staging = Path(os.environ["STAGING"])
output = Path(os.environ["OUTPUT"])
manifest = {"wheel_filename": wheel.name, "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()}
with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
    for path in sorted((staging / "site").rglob("*")):
        if path.is_file():
            archive.write(path, path.relative_to(staging / "site"))
    archive.writestr("release/wheel.json", json.dumps(manifest, sort_keys=True))
    archive.write(wheel, f"release/{wheel.name}")
PY
