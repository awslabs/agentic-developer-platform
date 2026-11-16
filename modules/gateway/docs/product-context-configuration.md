# Product Context configuration

Product Knowledge Setup, `GET`/`PUT /agent-context/products/{product_id}/configuration`,
the JSON CLI and delegated configuration tools share the same resolver. Requested
choices are stored in revision history; effective capabilities also account for
dependencies and deployment availability. Selecting Impact includes Structure in
the effective configuration with `structure: required_by_impact` as its reason,
without changing the requested Structure checkbox. To disable both, turn off both
Impact and Structure. Disabling capabilities never deletes imported sources.

## Deployment engine declaration

The Gateway process reads `PRODUCT_CONTEXT_AVAILABLE_ENGINES`, a comma-separated
list of supported engine versions made available by the deployment. The supported
keys are `search-v1`, `scip-v1` and `markdown-v1`. Impact uses the Structure engine.
This is server-owned configuration, not a Product-editable setting or credential.
Declare only engines the deployment actually provides; listing a version does not
install an engine, start work or prove runtime health.

For example, a deployment providing only search and documentation declares:

```text
PRODUCT_CONTEXT_AVAILABLE_ENGINES=search-v1,markdown-v1
```

Missing, empty or unknown entries do not enable engines. In this example, requested
Structure and Impact remain saved, but their effective values are false. The
response reports `engine_unavailable` for Structure and `requires_structure` for
Impact. Source availability and indexing progress remain separate. Restoring an
engine changes availability on subsequent reads without creating a configuration
revision or altering saved selections.

S12 owns supplying this declaration to Gateway replicas alongside the compatible
Context rollout. Until it is supplied, all engines are reported unavailable;
configuration can still be read and saved. No live engine installation or
qualification is performed by the configuration API.

## Regression checks

With the Gateway's pinned test dependencies, Python 3.12 and embedded PostgreSQL 16
(`pgserver`), run from the repository root:

```bash
PYTHONPATH="$PWD/modules/gateway:$PWD/libs/python/adp-common/src" \
  python -m pytest modules/gateway/tests/knowledge/test_capability_configuration.py -q
```

The migration regression stamps the preceding revision in an owned empty database,
then runs the actual Context Alembic `upgrade head` and verifies its version row
and new table. It does not qualify the full historical migration chain. Endpoint
tests cover dependency resolution and deployment availability, including absent
declarations and restoration without mutation. S12 retains deployed qualification.
