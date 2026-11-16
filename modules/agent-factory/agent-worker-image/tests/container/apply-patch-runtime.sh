#!/bin/sh
# Run as the image's non-root worker, without network or model credentials.
set -eu
test "$(id -u)" = 1001
command -v apply_patch
fixture=$(mktemp -d)
trap 'rm -rf "$fixture"' EXIT
cd "$fixture"

# stdin must preserve shell metacharacters without evaluating them.
apply_patch <<'PATCH'
*** Begin Patch
*** Add File: sample.txt
+original $(touch unexpected) `touch unexpected`
*** End Patch
PATCH
test ! -e unexpected
test "$(cat sample.txt)" = 'original $(touch unexpected) `touch unexpected`'

# The argument form uses the same engine and supports a normal context edit.
apply_patch '*** Begin Patch
*** Update File: sample.txt
@@
-original $(touch unexpected) `touch unexpected`
+updated
*** End Patch'
test "$(cat sample.txt)" = updated

# A failed context match must report failure and preserve the existing file.
if apply_patch '*** Begin Patch
*** Update File: sample.txt
@@
-missing context
+invalid replacement
*** End Patch' > refusal.log 2>&1; then
  echo 'apply_patch accepted a mismatched context' >&2
  exit 1
fi
test "$(cat sample.txt)" = updated
apply_patch <<'PATCH'
*** Begin Patch
*** Delete File: sample.txt
*** End Patch
PATCH
test ! -e sample.txt
echo 'PASS: installed apply_patch edits safely with stdin and argument input'
