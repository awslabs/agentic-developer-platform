import { apiClient, buildQueryString } from './api';

export const doraNames = {
  deployment_frequency: 'Deployment frequency',
  lead_time_for_changes: 'Lead time for changes',
  change_failure_rate: 'Change failure rate',
  failed_deployment_recovery_time: 'Failed deployment recovery time',
} as const;

export type DoraSubject = { source_connection_id: string; source_system: 'github' | 'gitlab'; source_scope: string };
export type DoraMetric = { value: number | null; unit: 'seconds' | 'ratio' | 'deployments/day'; sample_size: number;
  status: 'available' | 'unavailable'; reasons: string[] };
export type DoraReport = { schema_version: 'dora-report/1.0'; product_id: string; project_id: string;
  subject_ref: DoraSubject; environment: string; window: { start: string; end: string }; dataset_version: string;
  as_of: string; published_at: string | null; coverage: 'complete' | 'partial'; production_qualified: boolean;
  observed_deployments: number; successful_deployments: number; mature_deployments: number;
  metrics: Record<keyof typeof doraNames, DoraMetric>;
  evidence: Array<{ record_id: string; record_revision: string }> };

export async function getDoraReport(productId: string, projectId: string, subject: DoraSubject,
  environment: string, start: string, end: string, signal?: AbortSignal) {
  const value = await apiClient.get<DoraReport>(`/engineering-insights/v2/projects/${encodeURIComponent(projectId)}/dora${buildQueryString({
    product_id: productId, ...subject, environment, start, end,
  })}`, signal);
  if (value?.schema_version !== 'dora-report/1.0' || value.product_id !== productId || value.project_id !== projectId
    || value.environment !== environment || value.window?.start !== start || value.window?.end !== end
    || !Object.entries(subject).every(([key, field]) => value.subject_ref?.[key as keyof DoraSubject] === field)
    || typeof value.dataset_version !== 'string' || typeof value.production_qualified !== 'boolean'
    || !['complete', 'partial'].includes(value.coverage) || !Array.isArray(value.evidence)
    || !Object.keys(doraNames).every(key => {
      const metric = value.metrics?.[key as keyof typeof doraNames];
      return metric && ['seconds', 'ratio', 'deployments/day'].includes(metric.unit)
        && Number.isInteger(metric.sample_size) && metric.sample_size >= 0 && Array.isArray(metric.reasons)
        && metric.reasons.every(reason => typeof reason === 'string')
        && (metric.status === 'unavailable' && metric.value === null
          || metric.status === 'available' && typeof metric.value === 'number' && Number.isFinite(metric.value) && metric.value >= 0);
    })) throw new Error('DORA response does not match the selected source and reporting window.');
  return value;
}

export function formatDora(metric: DoraMetric): string {
  if (metric.value === null) return 'Unavailable';
  if (metric.unit === 'ratio') return `${(metric.value * 100).toFixed(1)}%`;
  if (metric.unit === 'deployments/day') return `${metric.value.toFixed(2)} / day`;
  if (metric.value >= 86400) return `${(metric.value / 86400).toFixed(1)} days`;
  if (metric.value >= 3600) return `${(metric.value / 3600).toFixed(1)} hours`;
  if (metric.value >= 60) return `${(metric.value / 60).toFixed(1)} minutes`;
  return `${metric.value.toFixed(0)} seconds`;
}
