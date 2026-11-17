// Admin roles matching backend
export enum AdminRole {
  PLATFORM_ADMIN = 'platform_admin',
  ORG_ADMIN = 'org_admin',
  DEPT_ADMIN = 'dept_admin',
  // Issue #4019: the least-privilege role (backend AdminRole.MEMBER). Without it
  // a demotion was not representable in the type system at all — `UserRole.role`
  // and `UserRoleAssignRequest.role` are both typed `AdminRole`, so "remove this
  // user's admin role" could not be expressed even though it is the primary
  // security use case of role management.
  MEMBER = 'member',
}

// Permissions matching backend
export enum Permission {
  ORG_CREATE = 'org:create',
  ORG_READ = 'org:read',
  ORG_UPDATE = 'org:update',
  ORG_DELETE = 'org:delete',
  BUDGET_READ = 'budget:read',
  BUDGET_UPDATE = 'budget:update',
  RATELIMIT_READ = 'ratelimit:read',
  RATELIMIT_UPDATE = 'ratelimit:update',
  POOL_READ = 'pool:read',
  POOL_MANAGE = 'pool:manage',
  USAGE_READ = 'usage:read',
  ACTIVITY_READ_ALL = 'activity:read_all',
  LOGS_READ = 'logs:read',
  LOGS_EXPORT = 'logs:export',
  USER_READ = 'user:read',
  USER_MANAGE = 'user:manage',
  METRICS_READ = 'metrics:read',
  // Issue #3989: agent-registry writes. Present in the backend enum
  // (src/admin/config.py) since #3989 but never mirrored here — the drift
  // issue #4213 found and closed. A backend permission with no member here
  // cannot be referenced by any component, so the control it guards is
  // unreachable from the UI. A parity test now asserts the full enum matches.
  AGENT_REGISTER = 'agent:register',
  // Issue #4200: accepting or amending an orchestration plan. Also the authority
  // for approving/rejecting a gate and resuming a halted node (issue #4213) —
  // one permission over promotion state, deliberately not several.
  PLAN_APPROVE = 'plan:approve',
  // Issue #4528: registering a loop proposal as an inert draft. Strictly weaker
  // than PLAN_APPROVE — it authorises making a plan visible, never making one run.
  // Mirrored here only to satisfy full-enum parity with the backend; no UI control
  // references it, because drafts are registered by an authoring agent, not a
  // dashboard user.
  PLAN_DRAFT = 'plan:draft',
  TOOLS_MANAGE = 'tools:manage',
}

// Period types for budgets
export enum PeriodType {
  DAILY = 'daily',
  WEEKLY = 'weekly',
  MONTHLY = 'monthly',
}

// Entity types
export enum EntityType {
  ORGANIZATION = 'org',
  DEPARTMENT = 'department',
  TEAM = 'team',
  USER = 'user',
  SERVICE_ACCOUNT = 'service_account',
  /**
   * The cloud-agent ledger (Issue #4402) — spend from agent chains a person
   * triggered, as opposed to `USER`, which is traffic they originated themselves.
   *
   * A separate entity type because it is keyed differently: `USER` rows are keyed by
   * Cognito sub, `ROOT_USER` rows by canonical `users.id`. The two are therefore
   * separate ledger rows with separate caps, which is why they render as separate
   * budget lines and are never summed into one governed figure.
   */
  ROOT_USER = 'root_user',
}

// Enforcement modes
export enum EnforcementMode {
  SOFT = 'soft',
  HARD = 'hard',
}

// Pool account status
export enum PoolAccountStatus {
  HEALTHY = 'healthy',
  UNHEALTHY = 'unhealthy',
  UNKNOWN = 'unknown',
}

// User and authentication types
export interface User {
  id: string;
  email?: string;
  name?: string;
  // Undefined when the JWT carries no custom:role claim (e.g. a freshly
  // signed-up GitHub user who hasn't been approved + assigned yet). UI
  // should hide the role label in that case rather than default to a
  // misleading "org admin" badge.
  role?: AdminRole;
  orgId?: string;
  teamId?: string;
  deptId?: string;
  permissions: Permission[];
  createdAt: string;
  avatarUrl?: string;
  githubLogin?: string;
}

export interface AuthState {
  user: User | null;
  token: string | null;
  isAuthenticated: boolean;
  isLoading: boolean;
}

// Legacy auth types - kept for backwards compatibility during migration
// TODO: Remove after full migration to Cognito OAuth
export interface AuthExchangeRequest {
  aws_access_key_id: string;
  aws_secret_access_key: string;
  aws_session_token: string;
}

export interface AuthExchangeResponse {
  token: string;
  expires_at: string;
  user_id: string;
  org_id: string;
  team_id: string;
  department_id: string;
  account_type: 'human' | 'service';
}

export interface TokenContext {
  userId: string;
  orgId: string;
  teamId: string;
  departmentId: string;
  accountType: 'human' | 'service';
  isAdmin: boolean;
  expiresAt: string;
}

// Cognito OAuth 2.0 PKCE Types
export interface CognitoTokenResponse {
  access_token: string;
  id_token: string;
  refresh_token: string;
  expires_in: number;
  token_type: 'Bearer';
}

export interface PKCEChallenge {
  verifier: string;
  challenge: string;
}

export interface CognitoConfig {
  userPoolId: string;
  clientId: string;
  domain: string;
  region: string;
  redirectUri: string;
}

export interface CognitoIdTokenPayload {
  sub: string;
  email: string;
  email_verified: boolean;
  name?: string;
  picture?: string;
  'cognito:username': string;
  'cognito:groups'?: string[];
  'custom:org_id'?: string;
  'custom:department_id'?: string;
  'custom:team_id'?: string;
  'custom:role'?: string;
  identities?: string;
  iss: string;
  aud: string;
  exp: number;
  iat: number;
  auth_time: number;
  token_use: 'id';
}

export interface CognitoAccessTokenPayload {
  sub: string;
  'cognito:groups'?: string[];
  iss: string;
  client_id: string;
  origin_jti: string;
  event_id: string;
  token_use: 'access';
  scope: string;
  auth_time: number;
  exp: number;
  iat: number;
  jti: string;
  username: string;
}

// Organization types
export interface Organization {
  id: string;
  name: string;
  awsAccounts: string[];
  // Issue #4929: OPTIONAL because only the DEPRECATED `/admin/organizations` route carries
  // these two. The canonical `/api/admin/identity/organizations` response
  // (`src/admin/identity/schemas.py` `OrganizationResponse`) has never sent either, so an
  // org sourced from it genuinely does not have them — `undefined` here means "the route
  // this org came from does not carry this", NOT "the org has none configured". Consumers
  // must render that distinction rather than letting absence fall through as a blank value
  // (see `pages/OrgDashboard.tsx`); the same R1 rule #4841 applies to
  // `githubInstallationIds` below. Optionality is what makes the compiler enforce it.
  roleMappings?: Record<string, string>;
  settings: Record<string, unknown>;
  // Issue #2984: Member approval policy for auto-join toggle
  memberApprovalPolicy?: string;
  // Issue #4841: GitHub App installations attached to this org. Empty is a first-class,
  // fully-functional state ("platform-native", ruling R1) — NOT a missing value.
  githubInstallationIds?: string[];
  createdAt: string;
}

/**
 * Body for the CANONICAL org-create route — Issue #4841 (#4839 · T2a), ruling D4=A.
 *
 * The body of the DEPRECATED `POST /admin/organizations` (`OrganizationCreateRequest`)
 * was removed with that route's #4842 retirement (410). The difference was not cosmetic:
 * this route requires a caller-supplied `id` (`src/admin/identity/schemas.py`
 * `OrganizationCreateRequest.id`, required, 1–255 chars) and the deprecated one generated
 * a UUID.
 *
 * `plan`, `channels`, `aws_accounts` and `settings` all default server-side and are
 * omitted here on purpose: this panel creates organizations **GitHub-free** (the whole
 * point of T2a), so it has nothing to say about channels, and connection lifecycle is T3.
 */
export interface OrganizationCanonicalCreateRequest {
  /** Caller-supplied, immutable after create. See `utils/orgIdentifier.ts`. */
  id: string;
  name: string;
}

export interface OrganizationUpdateRequest {
  name?: string;
  aws_accounts?: string[];
  role_mappings?: Record<string, string>;
  settings?: Record<string, unknown>;
}

// Department types
export interface Department {
  id: string;
  orgId: string;
  name: string;
  description?: string;
  createdAt: string;
}

// Team types
export interface Team {
  id: string;
  departmentId: string;
  name: string;
  description?: string;
  createdAt: string;
}

// Team membership types — Issue #4840 (model + REST), consumed by #4847 (T2b).
//
// A person belongs to MANY teams, one of which is primary. Before this the frontend
// had no membership representation at all: team membership was implicit in
// `CognitoUser.teamId` — a single value, which cannot express the multi-team reality
// this type exists for. `users.team_id` remains a *cache* that follows the primary;
// the membership row is the truth, and the UI writes rows, never the pointer.
export interface TeamMembership {
  id: string;
  /** The canonical `users.id` — the column the server's membership routes key on. */
  userId: string;
  teamId: string;
  orgId: string;
  /** Role WITHIN the team (`member` / `lead`) — distinct from the admin role. */
  role: string;
  /**
   * At most one of a user's memberships per org is primary. The primary is what
   * projects into the `custom:team_id` claim, and therefore the team whose budget
   * and Bedrock routing rules the person follows.
   */
  isPrimary: boolean;
  /** Provenance: `admin` for console writes, or a directory-sync tag. */
  source: string;
  externalId: string | null;
  createdAt: string;
  updatedAt: string | null;
}

/** One desired membership in a replace-set write. */
export interface TeamMembershipInput {
  teamId: string;
  role?: string;
  isPrimary?: boolean;
}

// Pool types
export interface PoolAccount {
  id: string;
  accountId: string;
  roleArn: string;
  region: string;
  isHealthy: boolean;
  lastHealthCheck: string | null;
  createdAt: string;
}

export interface PoolStatus {
  totalAccounts: number;
  healthyAccounts: number;
  unhealthyAccounts: number;
  accounts: PoolAccount[];
}

export interface PoolAccountCreateRequest {
  account_id: string;
  role_arn: string;
  region?: string;
}

// Budget types
export interface Budget {
  id: string;
  entityType: EntityType;
  entityId: string;
  periodType: PeriodType;
  budgetAmountUsd: number;
  enforcementMode: EnforcementMode;
  orgId: string;
  updatedAt: string;
  /**
   * An advisory sentence about the budget that was just created — **never a reason it
   * was refused** (Issue #4669, surfaced by #4687).
   *
   * Populated only on create, and only for a cloud-agent (`root_user`) cap whose
   * person's agent spend currently accrues in some other workspace: such a cap
   * validates, displays, and will never see a dollar. The server returns it as a field
   * on the `201` rather than a `4xx` on purpose — which workspace a person's runs bill
   * to can change, and an admin may legitimately want the cap in place before it does.
   *
   * A surface rendering this MUST NOT treat it as a failure: the budget is already
   * committed, so undoing or re-submitting on it would report a successful create as an
   * error and drive the admin into a 409 for a row they were told did not exist.
   *
   * `undefined` on every other response, including updates.
   */
  advisory?: string | null;
}

export interface BudgetStatus {
  budgetAmountUsd: number;
  currentSpendUsd: number;
  remainingBudgetUsd: number;
  budgetUtilizationPercent: number;
  periodStart: string;
  periodEnd: string;
  periodType: PeriodType;
  enforcementMode: EnforcementMode;
  budgetExceeded: boolean;
  warnings: string[];
}

export interface BudgetUsage {
  id: string;
  entityType: EntityType;
  entityId: string;
  periodStart: string;
  periodType: PeriodType;
  totalCostUsd: number;
  totalTokens: number;
  requestCount: number;
  orgId: string;
}

export interface BudgetCreateRequest {
  entity_type: EntityType;
  entity_id: string;
  period_type: PeriodType;
  budget_amount_usd: number;
  enforcement_mode?: EnforcementMode;
}

export interface BudgetUpdateRequest {
  budget_amount_usd?: number;
  enforcement_mode?: EnforcementMode;
}

// Rate limit types
export interface RateLimitConfig {
  orgId: string;
  entityType: string;
  entityId: string;
  rpm: number | null;
  tpm: number | null;
  concurrentRequests: number | null;
  updatedAt: string;
}

export interface RateLimitUpdateRequest {
  rpm?: number | null;
  tpm?: number | null;
  concurrent_requests?: number | null;
}

// Log types
export interface LogEntry {
  id: string;
  timestamp: string;
  orgId: string;
  userId: string;
  method: string;
  path: string;
  statusCode: number;
  responseTimeMs: number;
  requestBodySize: number | null;
  responseBodySize: number | null;
}

export interface LogQueryRequest {
  start_time?: string;
  end_time?: string;
  org_id?: string;
  user_id?: string;
  status_code?: number;
  path_pattern?: string;
  min_response_time_ms?: number;
  page?: number;
  page_size?: number;
}

// Health check types
export interface HealthCheckComponent {
  name: string;
  status: string;
  latencyMs: number | null;
  error: string | null;
}

export interface HealthCheckResponse {
  status: string;
  timestamp: string;
  components: HealthCheckComponent[] | null;
}

// Dashboard types
export interface PlatformDashboard {
  totalOrganizations: number;
  totalRequests24h: number;
  totalTokens24h: number;
  totalCost24h: number;
  activeUsers24h: number;
  errorRate24h: number;
  poolStatus: PoolStatus;
  topOrganizations: Array<{
    id: string;
    name: string;
    requestCount: number;
    tokenCount: number;
    costUsd: number;
  }>;
}

export interface OrgDashboard {
  orgId: string;
  orgName: string;
  totalRequests24h: number;
  totalTokens24h: number;
  totalCost24h: number;
  activeUsers24h: number;
  errorRate24h: number;
  budgetStatus?: BudgetStatus;
  topDepartments: Array<{
    id: string;
    name: string;
    requestCount: number;
    tokenCount: number;
    costUsd: number;
  }>;
  topModels: Array<{
    name: string;
    requestCount: number;
    tokenCount: number;
    costUsd: number;
  }>;
}

// User role types
export interface UserRole {
  userId: string;
  role: AdminRole;
  orgId: string | null;
  deptId: string | null;
  permissions: Permission[];
  createdAt: string;
}

export interface UserRoleAssignRequest {
  user_id: string;
  role: AdminRole;
  org_id?: string | null;
  dept_id?: string | null;
}

// System metrics
export interface SystemMetrics {
  apiCallsPerMinute: number;
  averageLatencyMs: number;
  errorRate: number;
  activeConnections: number;
  cpuUtilization: number;
  memoryUtilization: number;
}

// Usage data for charts
export interface UsageDataPoint {
  timestamp: string;
  requestCount: number;
  tokenCount: number;
  costUsd: number;
  errorCount: number;
}

// =============================================================================
// Cognito Entity Types (Issue #226)
// =============================================================================

/**
 * User data from Cognito.
 *
 * Issue #226: Cognito as single source of truth for users.
 */
export interface CognitoUser {
  username: string;
  email: string | null;
  name: string | null;
  orgId: string | null;
  departmentId: string | null;
  teamId: string | null;
  role: string | null;
  status: string | null;
  enabled: boolean;
  createdAt: string | null;
  updatedAt: string | null;
}

/**
 * Team/group data from Cognito.
 *
 * Issue #226: Cognito groups represent teams.
 */
export interface CognitoTeam {
  groupName: string;
  description: string | null;
  createdAt: string | null;
  updatedAt: string | null;
}

/**
 * Department data derived from Cognito users.
 *
 * Issue #226: Departments are derived from custom:department_id attribute.
 */
export interface CognitoDepartment {
  departmentId: string;
}

// ---------------------------------------------------------------------------
// Issue #1424: Knowledge-layer indexing status types
// ---------------------------------------------------------------------------

/** A single stage row from index_run_stages. */
export interface IndexRunStage {
  id: string;
  runId: string;
  repo: string;
  stage: string;
  status: 'pending' | 'running' | 'succeeded' | 'failed' | 'verified' | 'skipped';
  artifactRef: string | null;
  verifiedAt: string | null;
  attempts: number;
  error: string | null;
  startedAt: string | null;
  completedAt: string | null;
}

/** Level 1 — one row per index run. */
export interface IndexRunSummary {
  id: string;
  repoId: string;
  startedAt: string;
  completedAt: string | null;
  durationMs: number | null;
  status: string;
  commitSha: string | null;
  error: string | null;
  totalRepos: number;
  reposVerified: number;
  reposFailed: number;
  reposPartial: number;
}

/** Top-level summary stats for StatCards. */
export interface IndexingSummaryStats {
  totalRepos: number;
  fullyVerifiedPct: number;
  failedStages: number;
  driftCount: number;
}

/** Paginated list of index runs (Level 1 response). */
export interface IndexRunListResponse {
  items: IndexRunSummary[];
  total: number;
  page: number;
  pageSize: number;
  hasMore: boolean;
  summary: IndexingSummaryStats | null;
}

/** Level 2 — per-repo, per-stage detail for a single run. */
export interface IndexRunDetailResponse {
  runId: string;
  startedAt: string;
  completedAt: string | null;
  status: string;
  commitSha: string | null;
  stages: IndexRunStage[];
}

// ---------------------------------------------------------------------------
// Issue #1794: Knowledge-assets management page types
// ---------------------------------------------------------------------------

/** Asset status values. */
export type AssetStatus = 'registered' | 'queued' | 'indexing' | 'indexed' | 'complete' | 'partial' | 'failed' | 'removed';

/** A single knowledge asset. */
export interface KnowledgeAsset {
  lastIndexedAt?: string | null;
  id: string;
  assetType: string;
  sourceRef: string;
  displayName: string | null;
  tags: Record<string, unknown>;
  metadata: Record<string, unknown>;
  tenantId: string | null;
  ownerSub: string | null;
  projectId: string | null;
  productId: string | null;
  canManage: boolean;
  canDownload?: boolean;
  status: AssetStatus;
  lastError: string | null;
  retryCount: number;
  registeredBy: string | null;
  createdAt: string;
  updatedAt: string | null;
}

/** Quota detail for a single asset type. */
export interface AssetQuotaDetail {
  used: number;
  limit: number;
}

/** Aggregated quota info. */
export interface AssetQuotaInfo {
  repos: AssetQuotaDetail | null;
  urls: AssetQuotaDetail | null;
  docs: AssetQuotaDetail | null;
}

/** Paginated asset list response. */
export interface AssetListResponse {
  items: KnowledgeAsset[];
  total: number;
  page: number;
  pageSize: number;
  hasMore: boolean;
  quota: AssetQuotaInfo | null;
}

/** Request body for creating an asset. */
export interface AssetCreateRequest {
  asset_type: string;
  source_ref: string;
  display_name?: string;
  tags?: Record<string, unknown>;
  metadata?: Record<string, unknown>;
  scope: 'personal' | 'tenant' | 'product';
  product_id?: string;
  source_binding_id?: string;
  keep_updated?: boolean;
}

/** A GitHub repo from the picker API. */
export interface AccessibleRepo {
  fullName: string;
  private: boolean;
  url: string;
}

/** Response from the repo picker API. */
export interface AccessibleReposResponse {
  repos: AccessibleRepo[];
  total: number;
  page: number;
  hasMore: boolean;
}

// ---------------------------------------------------------------------------
// Issue #1795: Bulk upload types
// ---------------------------------------------------------------------------

/** A valid item from bulk preview. */
export interface BulkPreviewValidItem {
  line: number;
  source_ref: string;
  asset_type: string;
  display_name: string | null;
  tags: Record<string, unknown>;
}

/** A rejected item from bulk preview. */
export interface BulkPreviewRejectedItem {
  line: number;
  source_ref: string;
  reason: string;
}

/** A duplicate item from bulk preview. */
export interface BulkPreviewDuplicateItem {
  line: number;
  source_ref: string;
  existing_id: string;
}

/** Response from POST /api/agent-context/assets/bulk (preview). */
export interface BulkPreviewResponse {
  total_lines: number;
  parsed: number;
  skipped_comments: number;
  valid: BulkPreviewValidItem[];
  rejected: BulkPreviewRejectedItem[];
  duplicates: BulkPreviewDuplicateItem[];
  quota_ok: boolean;
  quota_after: Record<string, { used: number; limit: number }>;
}

/** A single item in the bulk commit request. */
export interface BulkCommitItem {
  source_ref: string;
  asset_type: string;
  display_name?: string | null;
  tags?: Record<string, unknown>;
}

/** Request body for POST /api/agent-context/assets/bulk/commit. */
export interface BulkCommitRequest {
  items: BulkCommitItem[];
  scope: 'personal' | 'tenant' | 'product';
  product_id?: string;
}

/** Response from POST /api/agent-context/assets/bulk/commit. */
export interface BulkCommitResponse {
  created: number;
  skipped_duplicates: number;
  assets: KnowledgeAsset[];
}

// ---------------------------------------------------------------------------
// Issue #1796: Asset index-status types (Story G)
// ---------------------------------------------------------------------------

/** Per-stage indexing status for an asset. */
export interface AssetIndexStage {
  stage: string;
  status: string;
  artifactRef: string | null;
  error: string | null;
  startedAt: string | null;
  completedAt: string | null;
  metrics: Record<string, any> | null;
  workerPod: string | null;
}

/** Response from GET /api/agent-context/assets/{id}/status. */
export interface AssetStatusResponse {
  assetId: string;
  sourceRef: string;
  repoFound: boolean;
  runId: string | null;
  runStatus: string | null;
  runStartedAt: string | null;
  stages: AssetIndexStage[];
}
