# Domain MRI demo checks on Node 24

This recipe prepares independent checks for the real `demos/domain-mri` package
at the source revision recorded in `source-contract.json`. Its existing two
`node:test` cases exercise domain validation, uncertain delivery and idempotent
retry, active-run exclusion, CSRF rejection, and report content hashes. Upstream
ADP HTTP responses are mocked by those original tests. Coverage is limited to
this demo; it establishes no native AWS result or whole-platform qualification.

The source package has no npm dependencies and currently requires Node `>=22`.
The proposed native definition is `AWS/nodejs-version-upgrade`, targeting Node 24.
Only `package.json`, `server.mjs` and the README may be changed by the admitted
transformation. The original tests, fixtures and public files stay read-only.
The runtime upgrade oracle must independently require `engines.node: >=24`,
unchanged other package fields, and unchanged dependency/lock selection.

`Dockerfile.check-base` copies Node 24.22.2 from its exact official linux/amd64
manifest into the existing Python/provider base. The provider continues using
its own Node 22 image. Both build and test startup check the selected Node
version and executable digest. The preload guard verifies the immutable test,
fixture and public-file hashes before running the original two tests.

`requirements.lock` and `wheelhouse-lock.json` pin the complete Python dependency
closure for the L5 check runner. This is separate from the dependency-free Node
demo. Prepare the wheels from their pinned public PyPI URLs, with SHA-256 checks:

```sh
python3 modules/L5-services/executor-image/transform/product-checks/domain-mri-node24/prepare.py \
  --directory "$PRIVATE_CHECK_BUILD"
docker build --network none --pull=false --platform linux/amd64 \
  --provenance=false --sbom=false --build-arg BASE_IMAGE="$PINNED_PROVIDER_BASE" \
  -f "$PRIVATE_CHECK_BUILD/Dockerfile.check-base" -t "$LOCAL_CHECK_BASE" "$PRIVATE_CHECK_BUILD"
```

Obtain the pinned base images before the offline build. `BASE_IMAGE` must be the
reviewed provider base digest; local preparation may use its verified local
image identity. The recipe sets numeric user `10000:10000` and disables package
index use, so the derived standard `Dockerfile.checks` installs the selected L5
wheel offline. The check policy runs only the original test file, emits Node TAP,
and requires two passing tests. Execute it with a read-only root filesystem,
denied network, dropped capabilities and a private writable `/work` tmpfs.

After deriving the standard check-runner image with this policy and the selected
L5 wheel, run the maintained offline verifier against the exact repository source:

```sh
python3 modules/L5-services/executor-image/transform/product-checks/domain-mri-node24/verify-offline.py \
  --image "$LOCAL_CHECK_IMAGE" --source "$PINNED_REPOSITORY_SOURCE" \
  --evidence-directory "$NEW_PRIVATE_CHECK_RECEIPTS"
```

It requires both original tests to pass for the pinned baseline and a locally
edited engine-only probe. Separate cases must reject changed test bytes, an
actual domain-validation regression, a mismatched test policy and unrelated
package dependencies. Each case runs the real check-runner entry point under
the stated Docker restrictions. Retained logs, payload hashes and the local
image ID document these observations; the engine-only probe is explicitly local.

The bundle, source/test and dependency hashes identify the reviewed inputs.
Local image IDs and local Docker test receipts are preparation evidence. Publish
and independently verify registry manifests through the normal release path
before configuring Product image pins. Live provider execution, before/after
checks, runtime-target verification and registered findings remain separate
acceptance requirements.
