# Jira context for ADP Products and Projects

Status: implementation proposal, 29 October 2026. This document does not report a deployed system connection or completed import. Source inspection used `ae9dab548fdf1fab354372fa3f59571e94c1644b` on `aws-e/adp/main`.

ADP should pull product and project context from selected Jira sources using an administrator-managed service account. An administrator connects Atlassian once; a Product maintainer selects the Jira projects, boards, or filters to include; ADP refreshes the selected context automatically. Agents retrieve relevant evidence through the existing knowledge and tool gateway interfaces.

## User experience

| Person or component | Action | Result |
|---|---|---|
| Atlassian administrator | Create a service account, grant access to the intended Jira data, and enable MCP API-token authentication. | An automation identity independent of an employee's account. It does not require Jira administrator privileges to read project data. |
| ADP administrator | Add a system connection inside the existing Atlassian connection experience, provide its credential securely, and choose the Products allowed to use it. | ADP verifies the account, selected site, available read tools, scopes, and expiry. AgentCore Identity holds the credential; the database stores references and observations. |
| Product maintainer | Open the Product's existing Sources page, select an ADP Project, then choose accessible Jira projects, boards, or filters. Review the destination audience and source selection once. | A saved, tenant-scoped mapping and initial import. Multiple Jira sources can contribute to a Product through its Projects. |
| ADP | Refresh linked sources in the background and show last successful refresh, partial coverage, and actionable connection errors. | Routine refreshes require no user login or per-run approval. |
| Product member or authorized agent | Ask about planned work, requirements, priorities, dependencies, or the current sprint. | Relevant evidence with Jira links, source update times, and collection time. A live Jira read can refresh time-sensitive details. |

Keep personal OAuth connections for work performed as a user. Label system and personal connections within the same Atlassian experience rather than adding another provider card. The default identity for a source is its saved connection; permission failures do not silently switch it to another identity.

## Context to pull

| Jira source | Context available to ADP | Mapping rule |
|---|---|---|
| Jira project | Name, description, components, versions/releases, and selected issue types | Store as source facts. A Jira project does not automatically become an ADP Product or Project. |
| Epics and issues | Description, acceptance criteria where available, priority, status, parent/child relationships, and issue links | Keep stable Jira IDs and source links. Discover issue types and custom-field IDs; do not assume a field named acceptance criteria exists. |
| Board | Board configuration, columns, status mappings, filter, and issue membership | Store board identity and filter alongside collected issues. A board can span several Jira projects. |
| Sprints and backlog | Sprint goal/state/dates, sprint membership, backlog ordering | Preserve Jira's semantics. A project search or `Sprint IS EMPTY` is not sufficient proof of the board's exact backlog. |
| Comments and related documentation | Selected discussion and document references, when separately authorized and useful | Preserve visibility restrictions. Following a link does not itself authorize importing the target or its attachments. |

Jira remains the source of the imported facts. ADP stores a searchable projection and source provenance. Inferred product goals or summaries are marked as derived and cite their evidence. Routine refresh does not overwrite a manually confirmed Product purpose, intended users, ownership, budget, or execution policy. A source update does not create or start a delivery flow.

## Existing code and the gaps

These are source findings, not live deployment claims.

| Existing area | What exists | Required extension |
|---|---|---|
| [Product and Project models](../../../modules/gateway/src/products/models.py) and [Project configuration](../../../modules/gateway/src/products/configuration.py) | Products, governed Projects, tracker/document references, source bindings, and provenance | Bind Jira resources to these records. Preserve the distinction between a Jira project and an ADP Project. |
| [Sources API](../../../modules/gateway/src/products/source_routes.py) and [discovery](../../../modules/gateway/src/product_onboarding/source_discovery.py) | Existing source selection and access checks. Connection discovery currently includes GitHub, GitLab, and AWS | Add discovered Atlassian system connections and Jira resources. The existence of a generic `tracker` kind does not establish working Jira discovery in this UI. |
| [Source enrichment](../../../modules/gateway/src/product_onboarding/enrichment.py) | Jira tracker observations can populate bounded tracker references; confirmed fields are protected | Add actual contextual records. A tracker name/reference is not issue-content ingestion. |
| [Atlassian adapter](../../../modules/tools/adapters/tool_adapters/atlassian.py) and [Identity access](../../../modules/tools/adapters/tool_adapters/identity_access.py) | Jira search/issue reads through user OAuth and AgentCore Identity | Add explicitly authorized service-account credentials, project/board/sprint reads, and schema discovery. Verify exact backlog support. |
| [Adapter contracts](../../../modules/tools/adp_tools/adapter_contracts.py) and [authority](../../../modules/gateway/src/internal/tool_adapter_authority.py) | Admissions identify a canonical user and the current connection | Add an explicit service-principal variant and scoped connection grant. Do not put a service ID into a human user field or reuse a human's consent as system authority. |
| [Product knowledge registration](../../../modules/gateway/src/knowledge/routes.py), [asset types](../../../modules/gateway/src/knowledge/type_registry.py), and [Product access](../../../modules/gateway/src/knowledge/product_access.py) | Product-scoped assets and access checks; repo, URL, and document ingestion | Publish normalized Jira documents through a controlled source importer, with stable identities, update/remove semantics, and source visibility. Do not scrape Jira HTML as a public URL. |
| [Agent knowledge bridge](../../../modules/gateway/src/agentauth/knowledge_service.py) and [Product authorization](../../../modules/gateway/src/agentauth/product_knowledge.py) | Human-authorized Product search; the bridge rejects service-root authority | Add service-authorized Product retrieval using a current, explicit Product grant. Importing with a service account alone does not solve autonomous retrieval. |
| [Source snapshots](../../../modules/gateway/src/products/source_capture.py) | Immutable capture currently supports GitHub repositories | If reused for Jira, implement and verify a Jira capture path. Do not claim that a tracker reference already has an immutable issue snapshot. |
| [Optional DevLake connector](../../../modules/connectors/devlake/cmd/connector-api/main.go) | Jira board discovery implementation and separate collection infrastructure | Coordinate source identities and provenance with this integration. Its presence is not proof of deployed readiness or of a Jira-to-knowledge projection. Do not introduce a second competing source catalogue. |

## Identity and access

There are two identities in each import: the ADP service principal authorized to run the job, and the Atlassian service account used for the provider call. AgentCore Identity controls access to the outbound credential; Atlassian grants the Jira permissions. An AgentCore workload identity by itself does not grant Jira access.

The core gateway resolves the saved connection, tenant, Product/Project binding, permitted resources, and operation from server-side state. The adapter retrieves the key through AgentCore's API-key credential provider and uses the documented service-account Bearer authentication against Atlassian MCP. Do not expose credentials in model context, CLI configuration, operation receipts, or logs. Terraform provisions workload access and provider infrastructure; credential material is supplied through secure runtime setup, not checked into configuration or Terraform state.

Extend the existing connection model with an explicit system owner and its lifecycle. `ProductSourceBinding` currently references either an installation or a user credential, and OAuth bindings are user-owned; schema changes must preserve these constraints for existing connections. The service account's lifecycle must not depend on the employee who registered it. Record that person as the administrator who configured it, not as the runtime principal.

Access to a system connection is distinct from access to the imported content. Source selection is an explicit publication decision for a Product audience. A broad service account must not cause restricted Jira issues or comments to become visible to every Product member. Publish only data whose approved audience includes the destination audience; otherwise preserve enforceable item visibility or leave that content out. A background service grant permits the import and separately permits Product retrieval; it does not grant personal memory access.

Changes to Product membership, source selection, service grants, or connection status must take effect in retrieval as well as future collection. Reuse current tenant and Product authorization. The legacy knowledge `project` filter is not the governed ADP Project authority and must not be used as a substitute.

## Collection and retrieval

1. **Discover and bind.** Use the verified system connection to discover site and Jira resource IDs. Save the chosen source under the governed ADP Project and current Product relationship. A board/filter selection can narrow an approved project scope; it cannot expand into unapproved projects when its JQL changes.
2. **Collect an initial snapshot.** The collection job calls the existing tool gateway/adapter path. Preserve pagination and report actual coverage. Capture normalized records with tenant, Product/Project, binding, site, entity type, native ID, Jira URL, provider update time, collection time, content hash, and visibility information.
3. **Publish context.** Publish structured source facts and searchable text through the existing Product knowledge pipeline. Use source identity and binding membership to update rather than duplicate records. Summaries identify the source revisions they describe. Keep Jira resource IDs outside free-form model-generated authority fields.
4. **Refresh automatically.** Start with scheduled incremental polling and a manual Refresh action. Persist progress only after successful publication; overlapping update windows and stable-ID deduplication handle concurrent Jira updates. Honor rate limits and `Retry-After`, resume after interruption, and periodically reconcile the full selected membership to detect removals and changed board filters. Choose cadence from measured data volume and provider limits; no fixed freshness promise is established here. Webhooks can be an optimization after their registration and lifecycle are verified.
5. **Retrieve on demand.** Agents search Product context through the existing gateway. Fetch only relevant records and use live Jira reads for current status when appropriate. Context carries citations, age, and coverage; a delivery run records the context revisions it used. The whole backlog is not injected into every prompt.
6. **Handle loss of access.** A transient outage leaves permitted last-known content clearly marked stale. Revocation, loss of source permission, or an unlinked binding blocks the affected content from normal retrieval and triggers removal/reconciliation. A partial page or failed search must not be interpreted as evidence that unseen issues were deleted. Retained historical evidence requires its own continuing access policy.

Use the existing separate adapter service for vendor protocol/authentication and the existing ingestion worker for normalization/indexing. The core gateway owns authorization and source configuration. Keep provider-specific behavior in these components and keep the delivery engine product-agnostic. Jira import must not require the optional Insights/DevLake deployment; if a qualified DevLake collector supplies the same authorized records, it can feed the same projection contract rather than duplicate collection.

## Delivery and verification

| Slice | Implementation | Exact verification |
|---|---|---|
| System connection | Admin setup, explicit service principal, AgentCore key reference, scoped grants, expiry/revocation | Adapter discovers the service account and site with the new credential; an unauthorized service or Product cannot use it; existing personal OAuth calls still work. Key rotation is tested before enabling unattended refresh. |
| Jira source selection | Project/board/filter discovery in existing Product Sources; stable mappings | Selected resource IDs are read back from Jira and saved under the intended ADP Project. Selecting or changing a filter cannot import an unapproved Jira project. |
| Initial import | Pagination, normalized records, structured facts, Product knowledge publication | Compare a real issue's ID, text, status, and source URL with the resulting ADP search citation. An identical retry leaves one current record. Unsupported fields and partial coverage are visible. |
| Refresh and lifecycle | Checkpointed updates, membership reconciliation, stale/revoked behavior | A controlled provider test changes an issue, moves it out of scope, revokes permission, returns a rate limit, and interrupts a page. Verify update/removal, no unauthorized stale reads, and correct resume without duplication. Use isolated live fixtures for provider change tests when fixture-write authority is available. |
| Autonomous consumption | Product-scoped service access through the knowledge bridge and normal CLI/tool gateway | A service-root run retrieves the imported issue without a human Jira login; wrong-Product and wrong-tenant runs cannot. A human Product member can see approved shared context; removal of membership denies an existing session. |
| Integrated deployment | Additive migrations, gateway/adapter/ingestion/UI changes through existing workflows | After deployment, use the installed CLI to discover the tools, run the import, and retrieve the cited Jira content. Separately record published/deployed revisions and real-provider results. Rollback disables the new connection/import path and leaves existing bindings intact. |

Development can use generated provider responses for missing boards, sprints, custom fields, pagination, permission changes, and refresh races. This avoids asking humans to prepare a large Jira dataset. Those tests do not count as live provider acceptance. An existing authorized issue is sufficient for the first real import/read check; controlled live update tests need a disposable issue and an explicit fixture writer, with automated cleanup. A read-only importer must not acquire write scope solely for tests.

Jira service-account creation and organization-level MCP enablement are administrator bootstrap actions. A service-account credential has not been supplied or verified for this proposal. API keys expire; AgentCore storage does not itself renew an Atlassian key. Verify supported creation/rotation automation before promising unattended renewal, and expose expiry and replacement through the same connection. Missing live prerequisites are reported as missing, never as a passing test.

## Provider evidence and open checks

- [Atlassian MCP service-account authentication](https://developer.atlassian.com/cloud/rovo-mcp/guides/configuring-authentication-via-api-token/) explicitly supports service-account API keys with Bearer authentication when enabled by the organization administrator. Some tool groups depend on authentication type and selectable scopes.
- [Atlassian service-account credentials](https://support.atlassian.com/user-management/docs/manage-api-tokens-for-service-accounts/) are scoped and have a lifetime of 1–365 days. Confirm actual permitted scopes and runtime tools for the created account.
- [Atlassian MCP tools](https://developer.atlassian.com/cloud/rovo-mcp/guides/supported-tools/) lists board configuration/issues and sprint operations. Their presence in documentation is not evidence that ADP exposes them today.
- [Jira board APIs](https://developer.atlassian.com/cloud/jira/software/rest/api-group-board/) document the enhanced exact-backlog endpoint, `GET /rest/software/1.0/board/{boardId}/backlog`. Verify whether the MCP board tool can provide the exact view. A REST fallback requires compatible credentials/scopes and remains behind the adapter; do not assume MCP scopes authorize the REST endpoint.
- [AgentCore GetResourceApiKey](https://docs.aws.amazon.com/bedrock-agentcore/latest/APIReference/API_GetResourceApiKey.html) retrieves a credential using a workload identity and credential-provider name. Qualify its IAM/resource restrictions for the selected deployment.
- [Atlassian service-account OAuth client credentials](https://support.atlassian.com/user-management/docs/create-oauth-2-0-credential-for-service-accounts/) supports API automation, but acceptance of those tokens by Rovo MCP has not been established here. The initial MCP design uses its explicitly documented API-key method.

No GitHub App creation/registration changes, Entra ID rollout, Jira write operations, or new delivery-engine rules are required for this context-import design.
