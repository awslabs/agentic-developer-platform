# Product Context grouped deployment

The [Product Context architecture](architecture.md) uses the existing Context
deployment units. [S12](https://github.com/aws-e/adp/issues/9801) owns compatible
release selection, migration ordering, installed qualification and recovery.

## Preparation: keep builds running and group promotion

`modules/agent-context/deployment-policy.json` holds **automatic full Context
deployment** while the Product Context stories are integrated. The deployment
selector reads this file from the trusted workflow revision, including the first
merge that installs the hold. Later unrelated image builds retain the hold.
GitHub Actions reports the selection as a successful decision to skip deployment;
it does not fail story builds. Gateway/frontend pipelines continue independently.

The image-build selector considers the entire push, including earlier commits in
a multi-commit push. It rebuilds Door for `adp-common` changes, ingestion for
pipeline or migration changes, and both for personal-context changes. Migration
image publication alone does not apply a database migration.

Existing guarded ingestion-only and DeepWiki-only promotions remain available:
they require exact candidate digests and expected current images. During the hold,
full manual/engine deployment requires a reviewed immutable source revision.
Existing target authorization and protected deployment environments still apply.
Providing a source revision does not itself prove compatibility of every image.

The hold is repository configuration, not a new approval service or story file
allowlist. S12 releases it through a reviewed change to
`automatic_full_deployment: "enabled"` after the grouped release and its recovery
state are qualified. Do not use that switch to circumvent installed qualification.

## S12 final release and recovery obligations

Preparation of the hold does not close S12. Before its final rollout:

1. Record the exact source revision and immutable digest for every selected image,
   retained component and migration. Build any changed packaged dependency.
2. Verify compatible schema/readers/writers and apply required migrations before
   enabling writers. Existing newest-image fallbacks cannot serve as proof of a
   qualified grouped release.
3. Use the qualified S11 evaluator against the installed UI/Chat/CLI/MCP and worker
   paths, retaining genuine identity, revision, denial and cleanup evidence.
4. Rehearse destructive rollback/replay in isolated fixtures. Count all actual
   backend/worker activations, including live recovery, toward the maximum of two.
5. Preserve native source data and prior admitted evidence. Clean only owned
   evaluation fixtures under their established authorization; failed cleanup
   leaves acceptance incomplete.

No deployment, migration or AWS change is performed by these preparation tests.
Use the canonical [agent deployment guide](../adp-platform-deployment/deploy-with-agent.md)
for the applicable operational authorization and verification procedures.
