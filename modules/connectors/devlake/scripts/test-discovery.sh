#!/usr/bin/env bash
set -euo pipefail

root=$(cd "$(dirname "$0")/../../../.." && pwd)
temporary=$(mktemp -d)
source_dir="$temporary/source"
trap 'rm -rf "$temporary"' EXIT

"$root/modules/connectors/devlake/scripts/build.sh" \
  --customization "$(git -C "$root" rev-parse HEAD)" \
  --destination "$source_dir"
mkdir -p "$source_dir/backend/cmd/adp-connector-api"
cp "$root/modules/connectors/devlake/cmd/connector-api/main.go" \
  "$root/modules/connectors/devlake/cmd/connector-api/main_test.go" \
  "$source_dir/backend/cmd/adp-connector-api/"
(cd "$source_dir/backend" && go test ./cmd/adp-connector-api -run '^(TestInjected|TestBounded|TestProvider)' -count=1)
