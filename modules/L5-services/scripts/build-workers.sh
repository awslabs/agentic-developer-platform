#!/usr/bin/env bash
set -euo pipefail

module_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
wheel="${1:?Usage: build-workers.sh WHEEL [OUTPUT_DIR_OR_ZIP]}"
output="${2:-$module_dir/dist}"
if [[ "$output" != *.zip ]]; then
    output="$output/l5-security-workers.zip"
fi
wheel="$(realpath "$wheel")"
test -f "$wheel.sha256"
(cd "$(dirname "$wheel")" && sha256sum --check "$(basename "$wheel").sha256")
mkdir -p "$(dirname "$output")"
output="$(realpath -m "$output")"
staging="$(mktemp -d)"
trap 'rm -rf "$staging"' EXIT
uv pip install --target "$staging/site" --python-version 3.12 --python-platform x86_64-manylinux_2_28 --only-binary :all: --require-hashes -r "$module_dir/requirements-security.lock"
uv pip install --target "$staging/site" --no-deps "$wheel"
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
(cd "$(dirname "$output")" && sha256sum "$(basename "$output")" > "$(basename "$output").sha256")
