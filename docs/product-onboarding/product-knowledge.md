# Product Knowledge

Product workspaces have one Knowledge tab with a searchable list and **Add information**. The standalone Knowledge page contains the current user's personal information. Both use the existing registry, import dialog, bulk link-list import, indexing status, and ingestion workers.

## Ownership and access

- Product imports have `product_id` and `tenant_id`, with no `owner_sub` or legacy Knowledge `project_id`. The scope persists across delivery Projects.
- The Product row, workspace and Knowledge are visible only to current members of the assigned ADP team or current platform administrators. Product ownership alone does not grant visibility. Contributors and Product owners can reindex or remove information when they have access. Archived Products remain readable but are read-only.
- Personal imports retain the canonical user's ownership, including public repositories and repositories reached through an organization connection. Source permission does not silently promote an import to shared or tenant ownership.
- Existing records keep their ownership. Previously promoted shared/tenant registrations are not silently migrated into personal or Product ownership. An owner can explicitly import a source into the desired scope; duplicate detection distinguishes personal, each Product, and legacy tenant/shared registrations.
- Product membership authorizes access to imported information. Repository and S3 source authorization still apply to the person importing it and do not grant members provider action privileges.
- Organization administrator status alone does not grant Product access. Platform administrator authority is verified from current server state, and all Product queries retain the selected tenant boundary. Personal Knowledge remains private to its owner. Existing explicit tenant imports keep their existing authorization policy.

New Products use the creator's current primary team, or their sole team if there is no primary. If team selection is ambiguous or the creator has no team, creation returns an actionable error. Existing Products without an assigned team are visible only to platform administrators until assigned; existing ownership is not silently converted into team membership. Removing actual team membership revokes access even if a cached primary-team field still names the old team.

The API accepts `scope=product&product_id=<id>` and `search=<text>` for list requests. Create and bulk requests use the same scope and Product ID. Responses include `product_id` and server-computed `can_manage`. Detail, status, delete, and reindex routes recheck current ownership. Removed information is not readable by direct ID.

## Storage and retrieval

Migration `015_product_knowledge` adds nullable Product ownership to the agent-context registry and extends its active-source unique index. Products live in the Gateway database, so current membership is checked there rather than by a cross-database foreign key. A constraint rejects contradictory Product/personal/legacy-project ownership.

New registered Product and personal imports use isolated semantic indexing. Repositories, crawled URL text, and converted authorized S3 documents reuse existing embedding and storage facilities. Structural graph, exact code search, dependency/SBOM, and global repository catalog writes are intentionally excluded for these imports because those stores identify repositories by source name alone. Legacy catalog ingestion remains available through its existing paths.

Vector keys and metadata include the registry asset and ingestion attempt. Door checks the active registry row, current ownership and attempt before releasing results. A removed, failed, queued, or superseded attempt is not readable. A stale worker cannot overwrite or delete the current attempt's keys. Superseded generations can remain physically stored. Searches first filter by current active attempts so obsolete chunks cannot consume the result limit; final registry checks still reject revocations or reindexes that race with a query. Active attempts are bounded at 1,024 per queried ownership scope and sent in batches of at most 100; exceeding the bound refuses the query with an explicit error. Retention cleanup is separate from read authorization.

Product vectors use the existing tenant index with required Product metadata filters. Personal vectors use the existing personal index. All updated readers reject Product vectors from ordinary tenant/shared/personal searches. S3 paths likewise include Product and asset/attempt provenance. S3 source admission accepts the authorized ownership subtree or an explicitly allowed external prefix; a same-tenant Product ID does not permit another Product's stored documents.

## Ordered rollout using existing workflows

Frontend, Gateway, and agent-context deploy independently. Keep `SCOPED_KNOWLEDGE_IMPORTS_ENABLED=false` until all prerequisites below are running. Gateway uses additive `to_jsonb` field reads so personal/legacy registry APIs still work before the new column exists. Product import attempts explain unavailable storage instead of failing with a missing-column SQL error. The frontend rejects responses from older Gateways that do not return the requested ownership scope.

1. Apply agent-context migration `015_product_knowledge` through the existing agent-context deployment path. The migration does not change any existing ownership.
2. Deploy updated Door/vector readers and all ingestion workers and refresh producers. Verify old replicas have drained. New readers must be active before any Product vectors enter tenant indexes; new personal registrations also require the isolated registry ingestion path.
3. Deploy the updated Gateway and frontend using their existing workflows. Their order relative to the migration is tolerant, but personal and Product imports remain disabled until the workers/readers and refresh producers are updated.
4. Set SSM parameter `/adp/<environment>/gateway/scoped-knowledge-imports-enabled` to `true` and rerun the existing Gateway deployment workflow. It renders `SCOPED_KNOWLEDGE_IMPORTS_ENABLED` into the existing ConfigMap. The canonical agent deployment script also accepts the explicit `SCOPED_KNOWLEDGE_IMPORTS_ENABLED=true` environment setting after the same prerequisites; the default is `false`.
5. Verify one personal import and one Product import using an owner and another current member. Check indexing completes, search retrieves the current generation, personal and other-Product results are absent, a nonmember is refused, and removing membership/content blocks subsequent access. Check reindex changes the generation and old hits are refused.

The single flag gates personal and Product registration, bulk imports and reindex. Disabling it stops new owned imports; reads and removal remain available. It is not sufficient to make old unscoped Door binaries safe: never restore such readers while Product vectors remain in tenant indexes. The migration refuses downgrade while any Product records remain, including removed records, because dropping ownership would turn them into tenant records.

No new workflow, storage bucket, per-Product vector index, or manual review step is required. Deployment still follows the canonical platform deployment guide.

## Validation

The registry tests in `modules/gateway/tests/knowledge/test_product_postgres.py` run actual migrations and route SQL on isolated PostgreSQL 16. They cover old-schema compatibility, NULL uniqueness, the same source in personal and two Products, active membership/revocation, cross-tenant and personal privacy, current Product owner/contributor management, removed IDs, rollout gates, generation dispatch, search and bulk imports. They use the repository's PostgreSQL fixture; `BG_TEST_POSTGRES_URI` can point it to an isolated test server.

Door tests exercise current registration and attempt filtering against PostgreSQL. Ingestion tests check Product/personal provenance, same-source key isolation, source boundaries, semantic-only repository ingestion and URL/document embedding. Frontend unit and browser tests check the Product tab, Project switching, personal separation, imports, management controls and existing card styling.
