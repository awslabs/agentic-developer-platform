#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
staging="$(mktemp -d)"
trap 'rm -rf "$staging"' EXIT
bash "$repo_root/modules/L5-services/scripts/build-package.sh" "$staging"
target="${1:-$repo_root/modules/gateway/l5-wheel}"
mkdir -p "$target"
rm -f "$target"/adp_l5_services-*.whl "$target/wheel.sha256"
cp "$staging"/adp_l5_services-*.whl "$staging/wheel.sha256" "$target/"
(cd "$target" && sha256sum -c wheel.sha256)
