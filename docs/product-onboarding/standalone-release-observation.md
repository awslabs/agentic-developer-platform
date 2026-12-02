# Refresh the standalone Product regression release

After normal Gateway/frontend deployments change the serving components, an old
Product release manifest no longer proves the current runtime. Run **Observe
Standalone Product Release** (`product-profile-release-standalone.yml`) from
reviewed `main`. Its event fixes the source and workflow commit; the preflight
checks both before target credentials.

The workflow shares the `gateway-release-dev` lock with deployments and
regression. It authenticates the existing deployment receipts, checks the
serving backend, engine tick and schema, verifies served frontend assets and
installs the served CLI. Every component must match the selected source's inputs.
Missing or incompatible components stop publication; use their normal deployment
workflows to resolve that mismatch.

On success, the run publishes a signed, versioned manifest and observations to
the existing deployment evidence store. Use the reported `product-RUN-ATTEMPT`
release ID and manifest SHA256 as inputs to **Standalone Product Profile
Regression**. That workflow still requires scoped browser authorization and
executes the complete acceptance inventory twice, with owned cleanup.

This release is explicitly marked `origin: standalone`. It contains no engine
correlation or accepted delivery-contract claim and cannot substitute for an
engine flow's release predecessor. Existing engine manifests keep their signed
context requirements. All earlier releases, attempts and acceptance results stay
available; publishing a new manifest alone does not establish feature acceptance.
