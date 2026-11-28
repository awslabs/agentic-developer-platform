/**
 * Knowledge-assets service layer.
 *
 * Issue #1794 (Story E of E10 #1736): Asset CRUD + repo picker calls.
 * Backend: /api/agent-context/assets (PR #1891), /api/agent-context/github (PR #1907).
 */

import { apiClient, buildQueryString } from './api';
import { getAccessToken } from './auth';
import type {
  KnowledgeAsset,
  AssetListResponse,
  AssetCreateRequest,
  AssetStatusResponse,
  AssetIndexStage,
  AccessibleRepo,
  AccessibleReposResponse,
  BulkPreviewResponse,
  BulkCommitRequest,
  BulkCommitResponse,
} from '@/types';

export interface ProductMap {
  schema_version: number;
  product_id: string;
  directory?: string;
  inventory?: Array<{ path: string; name: string; type: 'directory' | 'file'; file_count: number;
    source_id: string; component_id: string; support: boolean }>;
  groups: Array<{ id: string; source_id: string; name: string; source_url?: string; analyzed_revision: string; publication_id: string; indexed_at?: string | null }>;
  components: Array<{ id: string; group_id: string; source_id: string; record_id: string; type: string;
    name: string; file: string; line?: number; responsibility: string; analyzed_revision: string;
    origin: string; coverage: Record<string, unknown>; evidence_refs: Array<{
      version_id: string; start: number; end: number; object_key: string }> }>;
  edges: Array<{ id: string; from_id: string; to_id: string; relation_type: string; source_id: string }>;
  coverage: { status: string; omissions: string[]; analyzed_revisions: string[]; source_count: number;
    max_nodes: number; truncated: boolean };
}

export async function getProductMap(productId: string, signal?: AbortSignal, options?: { overview: boolean; directory: string; source_id?: string }): Promise<ProductMap> {
  const query = options ? `?${new URLSearchParams({ overview: String(options.overview), directory: options.directory, ...(options.source_id ? { source_id: options.source_id } : {}) })}` : '';
  const result = await apiClient.get<ProductMap>(`/agent-context/products/${encodeURIComponent(productId)}/map${query}`, signal);
  if (result?.product_id !== productId || result.schema_version !== 1 || !Array.isArray(result.groups)
      || !Array.isArray(result.components) || !Array.isArray(result.edges) || !result.coverage) {
    throw new Error('Product map changed or is unavailable. Refresh to retry.');
  }
  return result;
}

export interface ProductTrace {
  target: string;
  status: 'ok' | 'partial' | 'not_found';
  paths: Array<{ entities: Array<{ record_id: string; source_revision: string;
    payload: { name?: string; file?: string; line?: number }; native_ref: { product_id: string } }> }>;
  gaps: Array<{ after_id: string; reason: string }>;
  truncated: boolean;
}

export async function getProductTrace(productId: string, target: string, sourceId: string): Promise<ProductTrace> {
  const result = await apiClient.post<ProductTrace>(`/agent-context/products/${encodeURIComponent(productId)}/trace`, {
    target, source_filters: [sourceId], max_depth: 3, max_nodes: 100,
  });
  if (result?.target !== target || !Array.isArray(result.paths) || !Array.isArray(result.gaps)
    || !['ok', 'partial', 'not_found'].includes(result.status)
    || result.paths.some(path => !Array.isArray(path.entities)
      || path.entities.some(entity => entity.native_ref?.product_id !== productId))) {
    throw new Error('The trace changed or is unavailable. Refresh the map and try again.');
  }
  return result;
}

export interface ProductGuideSection {
  guide_id: string;
  section_id: string;
  order: number;
  title: string;
  body: string;
  role: string;
  objective: string;
  source_revision: string;
  source_paths: string[];
  source_excerpts?: Array<{ path: string; text: string; first_line: number; last_line: number }>;
  citations: Array<{ bucket: string; object_key: string; version_id: string; sha256: string; start: number; end: number }>;
  coverage: { status: string; omitted_uncited_sections?: number; truncated?: boolean; unavailable_stages?: string[] };
}

export interface ProductGuide {
  guide_id: string;
  source_id: string;
  source_name?: string;
  asset_id?: string;
  source_url?: string;
  indexed_at?: string | null;
  analyzed_revision: string;
  producer_version: string;
  configuration_revision: number;
  coverage: ProductGuideSection['coverage'];
  sections: ProductGuideSection[];
}

const guidePath = (productId: string) => `/agent-context/products/${encodeURIComponent(productId)}/guides`;

export interface ProductAnswer {
  sections: Array<{ title: string; claims: Array<{ text: string; source_id: string; kind: string;
    analyzed_revision: string; citation_id: string; evidence: Array<Record<string, unknown>> }> }>;
  coverage: { status: string; missing_sources: string[] };
  retrieval?: { status: 'saved_evidence_only' | 'searched'; reason: string | null; message: string };
}

export async function askProductKnowledge(productId: string, question: string, signal?: AbortSignal, sourceFilters: string[] = []): Promise<ProductAnswer> {
  const result = await apiClient.post<ProductAnswer>(`/agent-context/products/${encodeURIComponent(productId)}/explain`, {
    question, max_items: 5, max_tokens: 8192, freshness_policy: 'current', source_filters: sourceFilters,
  }, signal);
  if (!Array.isArray(result?.sections) || !result.coverage || result.sections.some(section =>
    !Array.isArray(section.claims) || section.claims.some(claim => typeof claim.text !== 'string'
      || !claim.citation_id || !Array.isArray(claim.evidence) || !claim.evidence.length))) {
    throw new Error('Cited answer unavailable. Please try again.');
  }
  return result;
}

export async function listProductGuides(productId: string, filters: { source?: string; role?: string; objective?: string } = {}, signal?: AbortSignal) {
  const result = await apiClient.get<{ guides: ProductGuide[]; coverage?: ProductGuide['coverage'] }>(`${guidePath(productId)}${buildQueryString(filters)}`, signal);
  if (!Array.isArray(result?.guides)) throw new Error('Guide list is unavailable. Please retry.');
  return result;
}

export async function getProductGuide(productId: string, guideId: string, signal?: AbortSignal) {
  const guide = await apiClient.get<ProductGuide>(`${guidePath(productId)}/${encodeURIComponent(guideId)}`, signal);
  if (guide?.guide_id !== guideId || !Array.isArray(guide.sections)) {
    throw new Error('Guide detail changed or is unavailable. Refresh guides.');
  }
  return guide;
}

// ---------------------------------------------------------------------------
// Asset CRUD
// ---------------------------------------------------------------------------

/** List/filter knowledge assets for the current user's scope. */
export async function listAssets(params?: {
  scope?: string;
  productId?: string;
  search?: string;
  assetType?: string;
  status?: string;
  page?: number;
  pageSize?: number;
}): Promise<AssetListResponse> {
  const query = buildQueryString({
    scope: params?.scope,
    product_id: params?.productId,
    search: params?.search,
    asset_type: params?.assetType,
    status: params?.status,
    page: params?.page || 1,
    page_size: params?.pageSize || 20,
  });

  const response = await apiClient.get<{
    items: Array<RawAsset>;
    total: number;
    page: number;
    page_size: number;
    has_more: boolean;
    quota: {
      repos: { used: number; limit: number } | null;
      urls: { used: number; limit: number } | null;
      docs: { used: number; limit: number } | null;
    } | null;
  }>(`/api/agent-context/assets${query}`);

  const items = Array.isArray(response?.items) ? response.items : [];
  // An older Gateway ignores an unknown Product filter. Do not label its
  // personal/tenant results as information shared with the selected Product.
  if (params?.scope === 'product' && (!params.productId || items.some(
    (item) => item.product_id !== params.productId || item.owner_sub || item.project_id,
  ))) {
    throw new Error("Could not confirm this Product's context. Please refresh and try again.");
  }
  return {
    items: items.map(transformAsset),
    total: response?.total ?? 0,
    page: response?.page ?? 1,
    pageSize: response?.page_size ?? 20,
    hasMore: response?.has_more ?? false,
    quota: response?.quota
      ? {
          repos: response.quota.repos,
          urls: response.quota.urls,
          docs: response.quota.docs,
        }
      : null,
  };
}

export interface KnowledgeSearchMatch {
  asset: KnowledgeAsset;
  excerpt: string;
  heading: string;
}

/** Search inside the current personal or Product collection. */
export async function searchKnowledge(params: {
  scope: 'personal' | 'product';
  productId?: string;
  query: string;
}): Promise<{ items: KnowledgeSearchMatch[]; query: string }> {
  const response = await apiClient.post<{
    items: Array<{ asset: RawAsset; excerpt: string; heading: string }>;
    query: string;
  }>('/agent-context/assets/search', {
    scope: params.scope, product_id: params.productId, query: params.query, limit: 20,
  });
  if (!Array.isArray(response?.items) || response.query !== params.query || response.items.some(({ asset }) =>
    !asset || (params.scope === 'product'
      ? asset.product_id !== params.productId || asset.owner_sub || asset.project_id
      : asset.product_id || !asset.owner_sub),
  )) {
    throw new Error('Could not confirm search results for this collection. Please try again.');
  }
  return {
    items: response.items.map(({ asset, excerpt, heading }) => ({ asset: transformAsset(asset), excerpt, heading })),
    query: response.query,
  };
}

/** Get asset detail by ID. */
export async function getAssetDetail(assetId: string): Promise<KnowledgeAsset> {
  const response = await apiClient.get<RawAsset>(`/api/agent-context/assets/${assetId}`);
  return transformAsset(response);
}

/** Register a new asset. */
export async function createAsset(body: AssetCreateRequest): Promise<KnowledgeAsset> {
  const response = await apiClient.post<RawAsset>('/api/agent-context/assets', body);
  return transformAsset(response);
}

export interface ProductKnowledgeSource {
  provider?: string;
  kind?: string;
  profile_managed?: boolean;
  profile_policy?: 'off' | 'excluded' | 'enabled';
  last_attempt_at?: string | null;
  ingested_revision?: string | null;
  binding_id: string;
  name?: string;
  source_ref?: string;
  connection_name?: string;
  connection_id?: string;
  project_id?: string;
  project_name?: string;
  included: boolean;
  eligible: boolean;
  needs_reconnect?: boolean;
  can_manage: boolean;
  asset_id?: string;
  status?: string;
  keep_updated?: boolean;
  revision?: number;
  last_refreshed_at?: string | null;
  error?: string | null;
}

export interface ProductDiffImpact {
  source_binding_id: string;
  base_revision: string;
  head_revision: string;
  changes: Array<{ old_path: string; new_path: string; status: string; reason: string }>;
  omissions: Array<{ status: string; reason: string; old_path?: string; new_path?: string }>;
  affected: Array<{ record_id: string; file: string; source_revision: string; evidence_refs: Array<{ start: number; end: number }>; reason?: string }>;
  components: Array<{ file: string; source_id: string }>;
  candidate_tests: Array<{ file: string; reason: string; source_revision: string; evidence_refs: Array<{ start: number; end: number }>; advisory: true }>;
  coverage: { test_coverage: string; unresolved_changes: number; dynamic_calls: string };
  truncated: boolean;
}

export async function getProductDiffImpact(productId: string, request: {
  source_binding_id: string; base_revision: string; head_revision: string; diff: string;
}): Promise<ProductDiffImpact> {
  const result = await apiClient.post<ProductDiffImpact>(
    `/agent-context/products/${encodeURIComponent(productId)}/impact`, request,
  );
  if (result?.source_binding_id !== request.source_binding_id || result.base_revision !== request.base_revision
      || result.head_revision !== request.head_revision || !Array.isArray(result.candidate_tests)
      || !Array.isArray(result.affected) || !Array.isArray(result.omissions) || !result.coverage) {
    throw new Error('Could not confirm the pinned impact result. Please retry.');
  }
  return result;
}

export async function listProductKnowledgeSources(productId: string, after?: string) {
  const result = await apiClient.get<{ product_id: string; items: ProductKnowledgeSource[]; after: string | null }>(
    `/agent-context/products/${encodeURIComponent(productId)}/sources${buildQueryString({ after })}`,
  );
  if (result.product_id !== productId || !Array.isArray(result.items)) throw new Error('Could not confirm Product sources.');
  return result;
}

export async function updateKnowledgeRefresh(assetId: string, enabled: boolean, revision: number) {
  return apiClient.patch<{ enabled: boolean; revision: number }>(
    `/agent-context/assets/${encodeURIComponent(assetId)}/refresh`, { enabled, revision },
  );
}

export async function includeProductKnowledgeSource(productId: string, bindingId: string, sourceRef: string, keepUpdated: boolean) {
  const result = await apiClient.post<RawAsset>(
    `/agent-context/products/${encodeURIComponent(productId)}/sources/${encodeURIComponent(bindingId)}`,
    { source_ref: sourceRef, keep_updated: keepUpdated },
  );
  if (result.product_id !== productId || result.owner_sub || result.project_id) throw new Error('Could not confirm Product source registration.');
  return transformAsset(result);
}

export interface ProductContextConfiguration {
  schema_version: 1;
  profile_sources?: { enabled: boolean; excluded_binding_ids: string[] };
  sources: Array<{ kind: 'binding' | 'asset'; id: string }>;
  capabilities: { search: boolean; structure: boolean; documentation: boolean; impact: boolean };
  engines: { search: 'search-v1'; structure: 'scip-v1'; documentation: 'markdown-v1' };
  refresh: { enabled: boolean; interval_minutes: number };
  limits: { compute_seconds: number; model_tokens: number; concurrency: number };
}

export interface ProductContextConfigurationView {
  product_id: string;
  revision: number;
  requested: ProductContextConfiguration;
  effective: ProductContextConfiguration;
  availability: Record<keyof ProductContextConfiguration['capabilities'], boolean>;
  reasons: Partial<Record<keyof ProductContextConfiguration['capabilities'], string>>;
  source_availability: Array<{ kind: 'binding' | 'asset'; id: string; state: 'available' | 'connection_unavailable' | 'read_invalidated' }>;
  coverage: 'complete' | 'partial';
  can_configure: boolean;
}

function confirmProductConfiguration(value: ProductContextConfigurationView, productId: string) {
  if (value?.product_id !== productId || !Number.isInteger(value.revision) || !value.requested || !value.effective) {
    throw new Error('Could not confirm Product Context configuration. Please refresh and try again.');
  }
  return value;
}

export async function getProductContextConfiguration(productId: string, signal?: AbortSignal) {
  const result = await apiClient.get<ProductContextConfigurationView>(
    `/agent-context/products/${encodeURIComponent(productId)}/configuration`, signal,
  );
  return confirmProductConfiguration(result, productId);
}

export async function setProductContextConfiguration(
  productId: string, expectedRevision: number, requested: ProductContextConfiguration, signal?: AbortSignal,
) {
  const result = await apiClient.put<ProductContextConfigurationView>(
    `/agent-context/products/${encodeURIComponent(productId)}/configuration`, { ...requested, expected_revision: expectedRevision }, signal,
  );
  return confirmProductConfiguration(result, productId);
}

/** Soft-delete an asset. */
export async function deleteAsset(assetId: string): Promise<void> {
  await apiClient.delete(`/api/agent-context/assets/${assetId}`);
}

/** Re-queue an asset for indexing. */
export async function reindexAsset(assetId: string): Promise<KnowledgeAsset> {
  const response = await apiClient.post<RawAsset>(`/api/agent-context/assets/${assetId}/reindex`);
  return transformAsset(response);
}

/** Get per-tool indexing status for an asset (joins index_run_stages). */
export async function getAssetStatus(assetId: string): Promise<AssetStatusResponse> {
  const response = await apiClient.get<{
    asset_id: string;
    source_ref: string;
    repo_found: boolean;
    run_id: string | null;
    run_status: string | null;
    run_started_at: string | null;
    stages: Array<{
      stage: string;
      status: string;
      artifact_ref: string | null;
      error: string | null;
      started_at: string | null;
      completed_at: string | null;
      metrics: Record<string, any> | null;
      worker_pod: string | null;
    }>;
  }>(`/api/agent-context/assets/${assetId}/status`);

  return {
    assetId: response.asset_id,
    sourceRef: response.source_ref,
    repoFound: response.repo_found,
    runId: response.run_id ?? null,
    runStatus: response.run_status ?? null,
    runStartedAt: response.run_started_at ?? null,
    stages: (response.stages ?? []).map(transformStage),
  };
}

// ---------------------------------------------------------------------------
// Repo picker
// ---------------------------------------------------------------------------

/** List repos accessible to the caller's tenant GitHub App. */
export async function getAccessibleRepos(params?: {
  search?: string;
  page?: number;
  pageSize?: number;
}): Promise<AccessibleReposResponse> {
  const query = buildQueryString({
    search: params?.search,
    page: params?.page || 1,
    page_size: params?.pageSize || 50,
  });

  const response = await apiClient.get<{
    repos: Array<{ full_name: string; private: boolean; url: string }>;
    total: number;
    page: number;
    has_more: boolean;
  }>(`/api/agent-context/github/accessible-repos${query}`);

  const repos = Array.isArray(response?.repos) ? response.repos : [];
  return {
    repos: repos.map(transformRepo),
    total: response?.total ?? 0,
    page: response?.page ?? 1,
    hasMore: response?.has_more ?? false,
  };
}

// ---------------------------------------------------------------------------
// Bulk upload (Issue #1795 — Story F)
// ---------------------------------------------------------------------------

/**
 * Upload a file for bulk preview (no DB writes).
 * Uses multipart/form-data — bypasses apiClient's JSON serialization.
 */
export async function bulkPreview(
  file: File,
  scope: 'personal' | 'tenant' | 'product' = 'personal',
  productId?: string,
): Promise<BulkPreviewResponse> {
  const formData = new FormData();
  formData.append('file', file);
  formData.append('scope', scope);
  if (productId) formData.append('product_id', productId);

  const token = getAccessToken();
  const headers: Record<string, string> = {};
  if (token) {
    headers['Authorization'] = `Bearer ${token}`;
  }

  const response = await fetch('/api/agent-context/assets/bulk', {
    method: 'POST',
    headers,
    body: formData,
  });

  if (!response.ok) {
    const errorData = await response.json().catch(() => ({ detail: response.statusText }));
    throw errorData;
  }

  return response.json();
}

/** Commit the validated items from a bulk preview. */
export async function bulkCommit(body: BulkCommitRequest): Promise<BulkCommitResponse> {
  const raw = await apiClient.post<{
    created: number;
    skipped_duplicates: number;
    assets: Array<RawAsset>;
  }>('/api/agent-context/assets/bulk/commit', body);

  return {
    created: raw.created,
    skipped_duplicates: raw.skipped_duplicates,
    assets: (raw.assets || []).map(transformAsset),
  };
}

// ---------------------------------------------------------------------------
// Transform helpers (snake_case API → camelCase frontend)
// ---------------------------------------------------------------------------

interface RawAsset {
  last_indexed_at?: string | null;
  id: string;
  asset_type: string;
  source_ref: string;
  display_name: string | null;
  tags: Record<string, unknown>;
  metadata: Record<string, unknown>;
  tenant_id: string | null;
  owner_sub: string | null;
  project_id: string | null;
  product_id?: string | null;
  can_manage?: boolean;
  can_download?: boolean;
  status: string;
  last_error: string | null;
  retry_count: number;
  registered_by: string | null;
  created_at: string;
  updated_at: string | null;
}

function transformAsset(raw: RawAsset): KnowledgeAsset {
  return {
    lastIndexedAt: raw.last_indexed_at ?? null,
    id: raw.id,
    assetType: raw.asset_type,
    sourceRef: raw.source_ref,
    displayName: raw.display_name,
    tags: raw.tags ?? {},
    metadata: raw.metadata ?? {},
    tenantId: raw.tenant_id,
    ownerSub: raw.owner_sub,
    projectId: raw.project_id,
    productId: raw.product_id ?? null,
    canManage: raw.can_manage === true,
    canDownload: raw.can_download === true,
    status: raw.status as KnowledgeAsset['status'],
    lastError: raw.last_error,
    retryCount: raw.retry_count ?? 0,
    registeredBy: raw.registered_by,
    createdAt: raw.created_at,
    updatedAt: raw.updated_at,
  };
}

function transformRepo(raw: {
  full_name: string;
  private: boolean;
  url: string;
}): AccessibleRepo {
  return {
    fullName: raw.full_name,
    private: raw.private,
    url: raw.url,
  };
}

function transformStage(raw: {
  stage: string;
  status: string;
  artifact_ref: string | null;
  error: string | null;
  started_at: string | null;
  completed_at: string | null;
  metrics: Record<string, any> | null;
  worker_pod: string | null;
}): AssetIndexStage {
  return {
    stage: raw.stage,
    status: raw.status,
    artifactRef: raw.artifact_ref,
    error: raw.error,
    startedAt: raw.started_at,
    completedAt: raw.completed_at,
    metrics: raw.metrics,
    workerPod: raw.worker_pod,
  };
}

export interface ProductIndexReceipt {
  operation_id: string; configuration_revision: number; state: string;
  source_states?: Record<string, string>;
}
export async function indexProductSource(productId: string, assetId: string, revision: number, key: string): Promise<ProductIndexReceipt> {
  return apiClient.post(`/agent-context/products/${encodeURIComponent(productId)}/index-requests/from-source`, {
    asset_id: assetId, expected_configuration_revision: revision, idempotency_key: key,
  });
}
export async function getProductIndexRequest(productId: string, operationId: string): Promise<ProductIndexReceipt> {
  const result = await apiClient.get<ProductIndexReceipt>(`/agent-context/products/${encodeURIComponent(productId)}/index-requests/${encodeURIComponent(operationId)}`);
  if (result.operation_id !== operationId) throw new Error('Could not confirm indexing progress.');
  return result;
}

export interface ArchitectureView {
  id: string;
  product_id: string;
  name: string;
  source_ids: string[];
  created_at: string;
}

export async function listArchitectureViews(productId: string, signal?: AbortSignal): Promise<ArchitectureView[]> {
  const result = await apiClient.get<{ product_id: string; items: ArchitectureView[] }>(
    `/agent-context/products/${encodeURIComponent(productId)}/architecture-views`, signal);
  if (result.product_id !== productId || !Array.isArray(result.items) || result.items.some(view => view.product_id !== productId)) {
    throw new Error('Saved views are unavailable');
  }
  return result.items;
}

export async function saveArchitectureView(productId: string, viewId: string, name: string, sourceIds: string[]): Promise<ArchitectureView> {
  return apiClient.put<ArchitectureView>(`/agent-context/products/${encodeURIComponent(productId)}/architecture-views/${encodeURIComponent(viewId)}`, {
    name, source_ids: sourceIds,
  });
}

export async function deleteArchitectureView(productId: string, viewId: string): Promise<void> {
  await apiClient.delete(`/agent-context/products/${encodeURIComponent(productId)}/architecture-views/${encodeURIComponent(viewId)}`);
}
