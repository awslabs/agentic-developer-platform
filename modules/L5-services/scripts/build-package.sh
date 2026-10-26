#!/usr/bin/env bash
set -euo pipefail
export SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-315532800}"

module_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
repo_root="$(cd "$module_dir/../.." && pwd)"
output="${1:?usage: build-package.sh OUTPUT_DIRECTORY}"
mkdir -p "$output"
output="$(cd "$output" && pwd)"
staging="$(mktemp -d)"
trap 'rm -rf "$staging"' EXIT
cp "$module_dir/pyproject.toml" "$staging/"
cp -R "$module_dir/src" "$staging/"
mkdir -p "$staging/src/l5_services/contracts/v1"
cp "$repo_root/docs/l5-services/contracts/v1/"*.json "$staging/src/l5_services/contracts/v1/"
python3 -m pip wheel --no-deps --wheel-dir "$output" "$staging"
(cd "$output" && sha256sum adp_l5_services-*.whl > wheel.sha256)
