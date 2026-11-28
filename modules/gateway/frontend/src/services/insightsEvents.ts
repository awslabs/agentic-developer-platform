import { apiClient, buildQueryString } from './api';
import type { StoryTrace } from './engineeringInsights';

export async function refreshInsightDataset(productId: string, projectId: string) {
  const result = await apiClient.post<{ product_id: string; project_id: string; state: 'current' | 'empty'; dataset_version: string | null; generation: number | null }>(
    `/engineering-insights/v2/projects/${encodeURIComponent(projectId)}/datasets/refresh${buildQueryString({ product_id: productId })}`, {});
  if (result.product_id !== productId || result.project_id !== projectId || !['current', 'empty'].includes(result.state) ||
    (result.state === 'current' && (!/^[0-9a-f]{64}$/.test(result.dataset_version ?? '') || !Number.isInteger(result.generation) || result.generation! < 1))) {
    throw new Error('Refreshed history does not match the selected project.');
  }
  return result;
}

export interface DeploymentObservation {
  id: string; status: string | null; observed_at?: string; event_time: string | null;
  received_at: string; record_id: string; record_revision: string; receipt_id: string;
  stage: 'admitted' | 'stored'; native_job_id?: string; native_status_id?: string; source_commit?: string;
}

export interface InsightEvent {
  id: string; tenant_id: string; product_id: string; project_id: string;
  source_connection_id: string; source_system: string; source_scope: string | null;
  event_type: string; event_time: string | null; received_at: string;
  title: string; status: string | null; record_id: string; record_revision: string;
  receipt_id: string; stage: 'admitted' | 'stored'; dependencies: string[];
  native_id?: string; native_number?: string; deployment_id?: string;
  source_commit?: string; environment?: string; url?: string;
  observed_at?: string; native_job_id?: string; native_status_id?: string;
  history_count?: number; history?: DeploymentObservation[];
  story_ref?: StoryTrace['subject_ref'];
}

export interface InsightEvents {
  schema_version: 'insights-events/1.0'; product_id: string; project_id: string;
  snapshot_id: string; generated_at: string; window: { start: string; end: string };
  total_items?: number; page_offset?: number; grouped_records?: number;
  items: InsightEvent[]; sources: string[]; event_types: string[]; next_cursor: string | null;
}

export interface InsightSourceStatus {
  feed: string; mode: string; binding_id: string | null; source_connection_id: string | null;
  connection_state: string; state: 'disabled' | 'enabled' | 'not_configured' | 'backfilling' | 'current' |
    'delayed' | 'publication_pending' | 'authorization_required' | 'unavailable' | 'unsupported';
  last_attempt_at: string | null; collected_at: string | null; collected_watermark: string | null;
  admitted_at: string | null; admitted_watermark: string | null;
  published_at: string | null; published_watermark: string | null; published_version: string | null;
  history_coverage: 'unknown' | 'partial' | 'complete'; next_retry_at: string | null;
  error: string | null; owner_action: string;
}

export interface InsightSourcesStatus {
  schema_version: 'insights-sources-status/1.0'; product_id: string; project_id: string;
  enabled: boolean; sources: InsightSourceStatus[];
}

export async function getInsightSourcesStatus(productId: string, projectId: string, signal?: AbortSignal): Promise<InsightSourcesStatus> {
  const result = await apiClient.get<InsightSourcesStatus>(`/engineering-insights/v2/projects/${encodeURIComponent(projectId)}/sources/status${buildQueryString({ product_id: productId })}`, signal);
  if (result?.schema_version !== 'insights-sources-status/1.0' || result.product_id !== productId || result.project_id !== projectId ||
    typeof result.enabled !== 'boolean' || !Array.isArray(result.sources) || result.sources.length > 20 ||
    !result.sources.every(row => typeof row.feed === 'string' && typeof row.mode === 'string' &&
      ['disabled', 'enabled', 'not_configured', 'backfilling', 'current', 'delayed', 'publication_pending', 'authorization_required', 'unavailable', 'unsupported'].includes(row.state) &&
      ['unknown', 'partial', 'complete'].includes(row.history_coverage) && typeof row.owner_action === 'string' &&
      ['last_attempt_at', 'collected_at', 'collected_watermark', 'admitted_at', 'admitted_watermark', 'published_at', 'published_watermark', 'published_version', 'next_retry_at', 'error', 'binding_id', 'source_connection_id'].every(key =>
        row[key as keyof InsightSourceStatus] === null || typeof row[key as keyof InsightSourceStatus] === 'string'))) {
    throw new Error('Source status does not match the selected Product and project.');
  }
  return result;
}

export async function getInsightEvents(productId: string, projectId: string, start: string, end: string,
  source?: string, eventType?: string, cursor?: string, signal?: AbortSignal): Promise<InsightEvents> {
  const result = await apiClient.get<InsightEvents>(`/engineering-insights/v2/projects/${encodeURIComponent(projectId)}/events${buildQueryString({ product_id: productId, start, end, source, event_type: eventType, limit: 50, cursor })}`, signal);
  if (result?.schema_version !== 'insights-events/1.0' || result.product_id !== productId || result.project_id !== projectId ||
    result.window?.start !== start || result.window?.end !== end || typeof result.snapshot_id !== 'string' || typeof result.generated_at !== 'string' ||
    ['total_items', 'page_offset', 'grouped_records'].some(key => { const value = result[key as keyof InsightEvents]; return value !== undefined && (!Number.isSafeInteger(value) || Number(value) < 0); }) ||
    !Array.isArray(result.items) || result.items.length > 50 || !Array.isArray(result.sources) || !result.sources.every(value => typeof value === 'string') ||
    !Array.isArray(result.event_types) || !result.event_types.every(value => typeof value === 'string') ||
    !result.items.every(row => row.product_id === productId && row.project_id === projectId &&
      ['id', 'tenant_id', 'source_connection_id', 'source_system', 'event_type', 'received_at', 'title', 'record_id', 'record_revision', 'receipt_id'].every(key => typeof row[key as keyof InsightEvent] === 'string') &&
      (row.event_time === null || typeof row.event_time === 'string') && (row.status === null || typeof row.status === 'string') &&
      (row.source_scope === null || typeof row.source_scope === 'string') && ['admitted', 'stored'].includes(row.stage) &&
      ['native_id', 'native_number', 'deployment_id', 'source_commit', 'environment', 'url'].every(key => row[key as keyof InsightEvent] === undefined || typeof row[key as keyof InsightEvent] === 'string') &&
      (row.history === undefined && row.history_count === undefined || row.event_type === 'deployment_attempt' &&
        Number.isSafeInteger(row.history_count) && row.history_count! > 0 && Array.isArray(row.history) &&
        row.history.length === Math.min(row.history_count!, 100) && row.history.every(item => item &&
          ['id', 'received_at', 'record_id', 'record_revision', 'receipt_id'].every(key => typeof item[key as keyof DeploymentObservation] === 'string') &&
          (item.status === null || typeof item.status === 'string') && (item.event_time === null || typeof item.event_time === 'string') &&
          ['admitted', 'stored'].includes(item.stage) &&
          ['observed_at', 'native_job_id', 'native_status_id', 'source_commit'].every(key => item[key as keyof DeploymentObservation] === undefined || typeof item[key as keyof DeploymentObservation] === 'string'))) &&
      (row.story_ref === undefined || row.event_type === 'story_issue' &&
        row.story_ref.source_connection_id === row.source_connection_id &&
        row.story_ref.source_system === row.source_system && ['github', 'gitlab'].includes(row.story_ref.source_system) &&
        row.story_ref.source_scope === row.source_scope && /^[1-9][0-9]*$/.test(row.story_ref.source_scope) &&
        /^[1-9][0-9]*$/.test(row.story_ref.native_number)) &&
      result.sources.includes(row.source_connection_id) && result.event_types.includes(row.event_type) &&
      Array.isArray(row.dependencies) && row.dependencies.every(value => typeof value === 'string')) ||
    !(result.next_cursor === null || typeof result.next_cursor === 'string')) throw new Error('Events do not match the selected Product and project.');
  return result;
}
