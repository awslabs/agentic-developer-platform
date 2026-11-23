import { apiClient, buildQueryString } from './api';

export interface InsightEvent {
  id: string; tenant_id: string; product_id: string; project_id: string;
  source_connection_id: string; source_system: string; source_scope: string | null;
  event_type: string; event_time: string | null; received_at: string;
  title: string; status: string | null; record_id: string; record_revision: string;
  receipt_id: string; stage: 'admitted' | 'stored'; dependencies: string[];
}

export interface InsightEvents {
  schema_version: 'insights-events/1.0'; product_id: string; project_id: string;
  snapshot_id: string; generated_at: string; window: { start: string; end: string };
  items: InsightEvent[]; sources: string[]; event_types: string[]; next_cursor: string | null;
}

export async function getInsightEvents(productId: string, projectId: string, start: string, end: string,
  source?: string, eventType?: string, cursor?: string, signal?: AbortSignal): Promise<InsightEvents> {
  const result = await apiClient.get<InsightEvents>(`/engineering-insights/v2/projects/${encodeURIComponent(projectId)}/events${buildQueryString({ product_id: productId, start, end, source, event_type: eventType, limit: 50, cursor })}`, signal);
  if (result?.schema_version !== 'insights-events/1.0' || result.product_id !== productId || result.project_id !== projectId ||
    result.window?.start !== start || result.window?.end !== end || typeof result.snapshot_id !== 'string' || typeof result.generated_at !== 'string' ||
    !Array.isArray(result.items) || result.items.length > 50 || !Array.isArray(result.sources) || !result.sources.every(value => typeof value === 'string') ||
    !Array.isArray(result.event_types) || !result.event_types.every(value => typeof value === 'string') ||
    !result.items.every(row => row.product_id === productId && row.project_id === projectId &&
      ['id', 'tenant_id', 'source_connection_id', 'source_system', 'event_type', 'received_at', 'title', 'record_id', 'record_revision', 'receipt_id'].every(key => typeof row[key as keyof InsightEvent] === 'string') &&
      (row.event_time === null || typeof row.event_time === 'string') && (row.status === null || typeof row.status === 'string') &&
      (row.source_scope === null || typeof row.source_scope === 'string') && ['admitted', 'stored'].includes(row.stage) &&
      result.sources.includes(row.source_connection_id) && result.event_types.includes(row.event_type) &&
      Array.isArray(row.dependencies) && row.dependencies.every(value => typeof value === 'string')) ||
    !(result.next_cursor === null || typeof result.next_cursor === 'string')) throw new Error('Events do not match the selected Product and project.');
  return result;
}
