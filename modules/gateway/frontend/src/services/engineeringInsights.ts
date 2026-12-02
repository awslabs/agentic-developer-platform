import { apiClient, buildQueryString } from './api';
import { productPath, productReceipt } from './products';

export interface StoryTrace {
  schema_version: 'story-trace/1.0'; dataset_version: string; product_id: string; project_id: string;
  subject_ref: { source_connection_id: string; source_system: 'github' | 'gitlab'; source_scope: string; native_number: string };
  dependencies: string[];
  nodes: Array<{ tenant_id: string; project_id: string; source_connection_id: string; record_type: string;
    record_id: string; record_revision: string; event_time: string; historical_membership?: string;
    title?: string; native_id?: string; native_number?: string; source_system?: string; merged_at?: string | null;
    state?: string; reviewed_sha?: string; merge_sha?: string; head_sha?: string; gaps?: string[];
    url?: string; environment?: string | null; source_commit?: string | null; observation_basis?: string;
    payload?: { title?: string; persona?: string; pr_number?: number; provider?: string; state?: string; status?: string; actor_role?: string; decision_kind?: string; reason?: string; head_sha?: string; attempt?: number; terminal_receipt?: { outcome?: string }; action_kind?: string; detail?: { deployment_receipt?: { operation_key?: string } } };
    attempt?: number; outcome?: string; report?: { artifact_id: string; version_id: string; sha256: string }; evidence_token?: string;
    coverage?: { covered: number; total: number } | null; deployment_id?: string; receipt_sha256?: string }>;
  edges: Array<{ from: Pick<StoryTrace['nodes'][number], 'tenant_id' | 'project_id' | 'source_connection_id' | 'record_type' | 'record_id' | 'record_revision'>;
    to: Pick<StoryTrace['nodes'][number], 'tenant_id' | 'project_id' | 'source_connection_id' | 'record_type' | 'record_id' | 'record_revision'>; kind: string }>;
  freshness: { published_at: string | null; source_observed_at: string | null; aggregated_at?: string | null };
  gaps: string[]; accounting_by_currency_and_basis: Record<string, Record<string, { known_subtotal: string; complete: boolean }>>; next_cursor: string | null;
}

export async function getStoryEvidence(productId: string, projectId: string, source: StoryTrace['subject_ref'],
  start: string, end: string, cursor: string | undefined, node: StoryTrace['nodes'][number]): Promise<Blob> {
  if (!node.report || !node.evidence_token || !/^[A-Za-z0-9_-]{1,4096}$/.test(node.evidence_token))
    throw new Error('No admitted report is available for this story page.');
  const token = btoa(JSON.stringify(source)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  return apiClient.requestVerifiedBlob(`/engineering-insights/v2/projects/${encodeURIComponent(projectId)}/stories/${token}` +
    `/evidence/${encodeURIComponent(node.evidence_token)}${buildQueryString({ product_id: productId, start, end, limit: 100, cursor })}`,
  node.report.sha256);
}

export async function getStoryTrace(productId: string, projectId: string, source: StoryTrace['subject_ref'], start: string, end: string, cursor?: string, signal?: AbortSignal): Promise<StoryTrace> {
  if (!['github', 'gitlab'].includes(source.source_system) || !/^[1-9][0-9]*$/.test(source.source_scope) ||
    !/^[1-9][0-9]*$/.test(source.native_number) || !source.source_connection_id) throw new Error('Select a qualified story source.');
  const token = btoa(JSON.stringify(source)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  const value = await apiClient.get<StoryTrace>(`/engineering-insights/v2/projects/${encodeURIComponent(projectId)}/stories/${token}/trace${buildQueryString({ product_id: productId, start, end, limit: 100, cursor })}`, signal);
  if (value?.schema_version !== 'story-trace/1.0' || value.product_id !== productId || value.project_id !== projectId ||
    !(['source_connection_id', 'source_system', 'source_scope', 'native_number'] as const).every(key => value.subject_ref?.[key] === source[key]) || typeof value.dataset_version !== 'string' ||
    !Array.isArray(value.dependencies) || !value.dependencies.includes(source.source_connection_id) ||
    !Array.isArray(value.nodes) || value.nodes.length > 100 || value.nodes.some(node =>
      node.project_id !== projectId || !value.dependencies.includes(node.source_connection_id) ||
      typeof node.record_id !== 'string' || typeof node.event_time !== 'string') ||
    !Array.isArray(value.edges) || !Array.isArray(value.gaps) ||
    !(value.next_cursor === null || typeof value.next_cursor === 'string'))
    throw new Error('Story trace does not match the selected Product and story.');
  return value;
}

export interface BusinessContextEvidence {
  schema_version: 'results/1.0'; view: 'business_context'; product_id: string; project_id: string;
  as_of: string; dataset_version: string; mapping_versions: string[]; coverage: 'complete';
  work_count: number; cost_by_currency: Record<string, string>;
  contexts: Array<{ subject_ref: { record_id: string; record_type: string; record_revision: string } }>;
  next_cursor: string | null;
}

export async function getBusinessContextEvidence(productId: string, projectId: string, asOf: string, cursor?: string, signal?: AbortSignal) {
  const value = await apiClient.get<BusinessContextEvidence>(`/engineering-insights/v1/projects/${encodeURIComponent(projectId)}/results${buildQueryString({ view: 'business_context', product_id: productId, as_of: asOf, limit: 25, cursor })}`, signal);
  if (value.schema_version !== 'results/1.0' || value.view !== 'business_context' || value.product_id !== productId || value.project_id !== projectId || value.as_of !== asOf || value.coverage !== 'complete' ||
    !Number.isInteger(value.work_count) || value.work_count < 0 || typeof value.dataset_version !== 'string' || !Array.isArray(value.mapping_versions) || !value.mapping_versions.every(item => typeof item === 'string') ||
    !Array.isArray(value.contexts) || !value.contexts.every(item => item?.subject_ref && ['record_id', 'record_type', 'record_revision'].every(key => typeof item.subject_ref[key as keyof typeof item.subject_ref] === 'string')) ||
    !value.cost_by_currency || typeof value.cost_by_currency !== 'object' || Array.isArray(value.cost_by_currency) || !Object.values(value.cost_by_currency).every(amount => typeof amount === 'string' && /^-?\d+(\.\d+)?$/.test(amount)) ||
    !(value.next_cursor === null || typeof value.next_cursor === 'string')) throw new Error('Evidence does not match the requested product, project or reporting snapshot.');
  return value;
}

export interface PipelineSourceReceipt {
  content_digest: string;
  batch_id: string | null;
}

export interface PipelineCoverageSource {
  provider: 'gitlab' | 'jenkins' | 'github';
  connection_id: string;
  scope: string;
  binding_id: string;
  binding_generation: number | null;
  binding_revision: number | null;
  input_receipts: PipelineSourceReceipt[];
}

export interface PipelineRow {
  provider: 'gitlab' | 'jenkins' | 'github';
  source_name: string | null;
  native_id: string;
  url: string | null;
  started_at: string | null;
  finished_at: string | null;
  duration_seconds: number | null;
  status: string | null;
  result: string | null;
  original_status: string | null;
  original_result: string | null;
  source_ref: {
    tenant_id: string; project_id: string; source_connection_id: string;
    record_type: 'cicd_pipelines'; record_id: string; record_revision: string;
    run_id?: string; run_attempt?: number;
  };
}

export interface PipelineHistory {
  schema_version: 'pipeline-history/1.0';
  product_id: string;
  project_id: string;
  dataset_version: string;
  as_of: string;
  window: { start: string; end: string };
  coverage: {
    status: 'complete' | 'stale' | 'incomplete';
    reasons: string[];
    sources: PipelineCoverageSource[];
    refresh: { state: 'pending' | 'failed' | 'published'; content_digest: string | null; reason: string | null } | null;
  };
  items: PipelineRow[];
  next_cursor: string | null;
}

export async function getPipelineHistory(productId: string, projectId: string, start: string, end: string, cursor?: string, signal?: AbortSignal, bindingIds?: string[]): Promise<PipelineHistory> {
  if (bindingIds && (!bindingIds.length || bindingIds.length > 20 || bindingIds.some(id => !id) || new Set(bindingIds).size !== bindingIds.length))
    throw new Error('Select between one and twenty distinct pipeline sources.');
  const params = new URLSearchParams(buildQueryString({ product_id: productId, start, end, limit: 25, cursor }));
  bindingIds?.forEach(id => params.append('binding_id', id));
  const value = await apiClient.get<PipelineHistory>(`/engineering-insights/v1/projects/${encodeURIComponent(projectId)}/pipelines?${params}`, signal);
  if (value?.schema_version !== 'pipeline-history/1.0' || value.product_id !== productId || value.project_id !== projectId ||
    value.window?.start !== start || value.window?.end !== end || typeof value.dataset_version !== 'string' || typeof value.as_of !== 'string' ||
    !['complete', 'stale', 'incomplete'].includes(value.coverage?.status) || !Array.isArray(value.coverage?.reasons) ||
    !value.coverage.reasons.every(reason => typeof reason === 'string') || !Array.isArray(value.coverage.sources) ||
    (bindingIds && (value.coverage.sources.length !== bindingIds.length ||
      value.coverage.sources.some(source => !bindingIds.includes(source.binding_id)) ||
      new Set(value.coverage.sources.map(source => source.binding_id)).size !== bindingIds.length)) ||
    !value.coverage.sources.every(source => ['gitlab', 'jenkins', 'github'].includes(source?.provider) &&
      ['connection_id', 'scope', 'binding_id'].every(field => typeof source[field as keyof PipelineCoverageSource] === 'string') &&
      ((source.binding_generation === null && source.binding_revision === null && source.input_receipts?.length === 0) ||
        (typeof source.binding_generation === 'number' && Number.isInteger(source.binding_generation) && source.binding_generation > 0 &&
          typeof source.binding_revision === 'number' && Number.isInteger(source.binding_revision) && source.binding_revision > 0)) &&
      Array.isArray(source.input_receipts) && source.input_receipts.every(receipt => typeof receipt?.content_digest === 'string' && (receipt.batch_id === null || typeof receipt.batch_id === 'string'))) ||
    !(value.coverage.refresh === null || (['pending', 'failed', 'published'].includes(value.coverage.refresh?.state) &&
      (value.coverage.refresh.content_digest === null || typeof value.coverage.refresh.content_digest === 'string') &&
      (value.coverage.refresh.reason === null || typeof value.coverage.refresh.reason === 'string'))) ||
    !Array.isArray(value.items) || value.items.length > 100 || !value.items.every(row =>
      ['gitlab', 'jenkins', 'github'].includes(row?.provider) && typeof row.native_id === 'string' &&
      ['source_name', 'url', 'started_at', 'finished_at', 'status', 'result', 'original_status', 'original_result'].every(field =>
        row[field as keyof PipelineRow] === null || typeof row[field as keyof PipelineRow] === 'string') &&
      (row.duration_seconds === null || (typeof row.duration_seconds === 'number' && Number.isFinite(row.duration_seconds) && row.duration_seconds >= 0)) &&
      row.source_ref?.project_id === projectId && row.source_ref.record_type === 'cicd_pipelines' && row.source_ref.record_id === row.native_id &&
      typeof row.source_ref.tenant_id === 'string' && typeof row.source_ref.source_connection_id === 'string' && typeof row.source_ref.record_revision === 'string' &&
      (row.provider !== 'github' || (typeof row.source_ref.run_id === 'string' && /^[1-9][0-9]*$/.test(row.source_ref.run_id) &&
        Number.isInteger(row.source_ref.run_attempt) && row.source_ref.run_attempt! >= 1 && row.source_ref.run_attempt! <= 5 &&
        row.native_id.endsWith(`:${row.source_ref.run_id}:${row.source_ref.run_attempt}`)))) ||
    !(value.next_cursor === null || typeof value.next_cursor === 'string')) throw new Error('Pipeline history does not match the requested product, project or reporting window.');
  return value;
}

export interface PipelinePreparation {
  schema_version: 'pipeline-preparation-v1';
  product_id: string; project_id: string;
  profile_revision: number; generated_at: string;
  cell: { id: string; consumer: string } | null;
  sources: Array<{
    provider: 'gitlab' | 'jenkins' | 'github'; label: string; binding_id: string;
    binding_generation: number; binding_revision: number; status: 'healthy' | 'stale';
    consent: { state: 'usable' | 'absent' | 'expired' | 'revoked' | 'stale'; grant_id: string | null; expires_at: string | null };
  }>;
  refresh: { state: 'blocked' | 'consent_required' | 'ready'; reason: string | null };
}

export async function preparePipelineSources(productId: string, projectId: string, bindingIds: string[], signal?: AbortSignal): Promise<PipelinePreparation> {
  if (!bindingIds.length || bindingIds.length > 20 || bindingIds.some(id => !id) || new Set(bindingIds).size !== bindingIds.length)
    throw new Error('Select between one and twenty distinct pipeline sources.');
  const params = new URLSearchParams({ product_id: productId });
  bindingIds.forEach(id => params.append('binding_id', id));
  const value = await apiClient.get<PipelinePreparation>(`/engineering-insights/v1/projects/${encodeURIComponent(projectId)}/pipeline-sources?${params}`, signal);
  if (value?.schema_version !== 'pipeline-preparation-v1' || value.product_id !== productId || value.project_id !== projectId ||
    !Number.isSafeInteger(value.profile_revision) || value.profile_revision < 1 || typeof value.generated_at !== 'string' ||
    !(value.cell === null || (typeof value.cell?.id === 'string' && typeof value.cell.consumer === 'string')) ||
    !Array.isArray(value.sources) || value.sources.length !== bindingIds.length ||
    value.sources.some(source => !bindingIds.includes(source?.binding_id) || !['gitlab', 'jenkins', 'github'].includes(source.provider)) ||
    new Set(value.sources.map(source => source.binding_id)).size !== bindingIds.length ||
    !value.sources.every(source => typeof source.label === 'string' && ['healthy', 'stale'].includes(source.status) &&
      Number.isInteger(source.binding_generation) && source.binding_generation > 0 && Number.isInteger(source.binding_revision) && source.binding_revision > 0 &&
      ['usable', 'absent', 'expired', 'revoked', 'stale'].includes(source.consent?.state) &&
      (source.consent.state === 'usable' ? typeof source.consent.grant_id === 'string' && typeof source.consent.expires_at === 'string' : source.consent.grant_id === null && source.consent.expires_at === null)) ||
    !['blocked', 'consent_required', 'ready'].includes(value.refresh?.state) || !(value.refresh.reason === null || typeof value.refresh.reason === 'string'))
    throw new Error('Pipeline preparation does not match the selected sources and current scope.');
  return value;
}

export interface PipelineGrantRequest {
  body: { binding_id: string; binding_generation: number; binding_revision: number; cell_id: string; consumer: string; purpose: 'collection' };
  profileRevision: number;
  key: string;
}

export function pipelineGrantRequest(preparation: PipelinePreparation, source: PipelinePreparation['sources'][number]): PipelineGrantRequest {
  if (!preparation.cell || preparation.refresh.state !== 'consent_required' || !['absent', 'expired'].includes(source.consent.state))
    throw new Error('This source is not eligible for collection consent.');
  return { body: { binding_id: source.binding_id, binding_generation: source.binding_generation, binding_revision: source.binding_revision,
    cell_id: preparation.cell.id, consumer: preparation.cell.consumer, purpose: 'collection' }, profileRevision: preparation.profile_revision, key: productReceipt() };
}

export function createPipelineGrant(productId: string, projectId: string, request: PipelineGrantRequest, signal?: AbortSignal) {
  return apiClient.request<{ id: string; expires_at: string }>(`/v1${productPath(productId, projectId)}/collection-grants`, {
    method: 'POST', headers: { 'Idempotency-Key': request.key, 'If-Profile-Revision': String(request.profileRevision) }, body: request.body, signal,
  });
}

export interface PipelineJobRequest {
  body: { grant_ids: string[]; cutoff: string; page_size: 100; page_limit: 5 };
  profileRevision: number;
  key: string;
}

export function pipelineJobRequest(preparation: PipelinePreparation, cutoff: string): PipelineJobRequest {
  const grants = preparation.sources.map(source => source.consent.grant_id);
  if (preparation.refresh.state !== 'ready' || !preparation.cell || !grants.length || grants.length > 20 ||
    new Set(grants).size !== grants.length || preparation.sources.some(source => source.consent.state !== 'usable' || !source.consent.grant_id))
    throw new Error('Collection requires current consent for every selected source.');
  return { body: { grant_ids: grants as string[], cutoff, page_size: 100, page_limit: 5 },
    profileRevision: preparation.profile_revision, key: productReceipt() };
}

export function createPipelineJob(productId: string, projectId: string, request: PipelineJobRequest, signal?: AbortSignal) {
  return apiClient.request<{ job_id: string; tenant_id: string; state: string }>(`/v1${productPath(productId, projectId)}/collection-jobs`, {
    method: 'POST', headers: { 'Idempotency-Key': request.key, 'If-Profile-Revision': String(request.profileRevision) }, body: request.body, signal,
  });
}

export interface PipelineJob {
  job_id: string; tenant_id: string; product_id: string; project_id: string; cell_id: string;
  created_at: string; state: string; receipt: { content_digest: string; batch_id?: string | null } | null;
  completed_at?: string;
  selected_sources?: Array<{ tool: 'gitlab' | 'jenkins' | 'github'; connection_id: string; scope: string; binding_id: string; generation: number; revision: number }>;
}

export async function getPipelineJob(productId: string, projectId: string, jobId: string, signal?: AbortSignal): Promise<PipelineJob> {
  const value = await apiClient.get<PipelineJob>(`/v1${productPath(productId, projectId)}/collection-jobs/${encodeURIComponent(jobId)}`, signal);
  if (!value || value.job_id !== jobId || value.product_id !== productId || value.project_id !== projectId ||
    typeof value.tenant_id !== 'string' || typeof value.cell_id !== 'string' || typeof value.created_at !== 'string' || typeof value.state !== 'string')
    throw new Error('Collection job does not match the current scope.');
  return value;
}

export function isPipelinePublished(history: PipelineHistory, job: PipelineJob): boolean {
  if (job.state !== 'succeeded' || !job.receipt?.content_digest || history.coverage.status !== 'complete' ||
    !job.selected_sources?.length || job.selected_sources.length > 20 || history.coverage.sources.length !== job.selected_sources.length ||
    new Set(job.selected_sources.map(source => source.binding_id)).size !== job.selected_sources.length ||
    new Set(history.coverage.sources.map(source => source.binding_id)).size !== history.coverage.sources.length) return false;
  return job.selected_sources.every(source => history.coverage.sources.some(published =>
    published.provider === source.tool && published.connection_id === source.connection_id && published.scope === source.scope &&
    published.binding_id === source.binding_id && published.binding_generation === source.generation && published.binding_revision === source.revision &&
    published.input_receipts.some(receipt => receipt.content_digest === job.receipt!.content_digest)));
}
