/** Shared typed setup contract; no model transport or execution authority. */
import { InvalidAgentOutputError } from "./report.js";

export const securityFields: Record<string, readonly string[]> = {
  threat_model: ['connection_id', 'region', 'source_id'],
  code_review: ['connection_id', 'region', 'source_id', 'branch', 'head_revision'],
  vulnerability_remediation: ['connection_id', 'region', 'source_id', 'branch', 'head_revision', 'integration_id', 'integration_created_at', 'source_bucket'],
};
export const fields: Record<string, readonly string[]> = {
  ...securityFields,
  investigation: ['binding_id', 'workload_kind', 'resource_arn', 'telemetry_arn', 'reader_mode', 'role_arn', 'access_profile', 'alarm_arns', 'investigation_guidance'],
  release_readiness: ['branch', 'base_revision', 'head_revision', 'pipeline', 'deployment_target'],
  release_verification: ['branch', 'head_revision', 'deployment_target', 'target_url', 'test_profile_id',
    'test_profile_version', 'credential_reference', 'scenario_paths'],
};
const valueLimits: Record<string, number> = { connection_id: 255, region: 32, source_id: 128, integration_id: 32, integration_created_at: 128, source_bucket: 63, binding_id: 36, workload_kind: 6, resource_arn: 2048, telemetry_arn: 2048, reader_mode: 8, access_profile: 11, role_arn: 2048, investigation_guidance: 2000, branch: 255, base_revision: 40, head_revision: 40, pipeline: 512,
  deployment_target: 1024, target_url: 2048, test_profile_id: 512, test_profile_version: 128, credential_reference: 512 };
export interface Evidence { id: string; kind: string; value: unknown }
export interface Context { service_id?: string; selection?: { repository_binding_id?: string | null }; schema_version: string; context_id: string; capability: string; evidence: Evidence[]; current_values: Record<string, unknown>; discovery?: { version: number; max_reads?: number }; execution?: { mode: string; expires_at: string } }
export interface Document { schema_version: string; context_id: string; capability: string; values: Record<string, unknown>; sources: Record<string, string>; notes: string[] }

/** Confirmed argument rejections never count as discovery in either host. */
export function inspectionWasRejected(evidence: readonly Evidence[]): boolean {
  if (!evidence.some(item => item?.kind === 'setup_inspection_validation')) return false;
  const item = evidence[0];
  const value = item?.value as Record<string, unknown> | undefined;
  if (evidence.length !== 1 || item?.id !== 'setup_inspection_validation' || value?.valid !== false
    || value?.reads_performed !== false || value?.changes_made !== false) throw new InvalidAgentOutputError('Invalid inspection correction receipt');
  return true;
}

export function validateSetupDocument(raw: unknown, context: Context): Document {
  const fail = () => { throw new InvalidAgentOutputError('Setup output must contain typed, evidence-backed values for the selected capability'); };
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return fail();
  const d = raw as Document;
  if (Object.keys(d).sort().join() !== ['schema_version', 'context_id', 'capability', 'values', 'sources', 'notes'].sort().join()
    || d.schema_version !== 'l5.setup-autofill.v1' || d.context_id !== context.context_id || d.capability !== context.capability
    || !d.values || typeof d.values !== 'object' || Array.isArray(d.values)
    || !d.sources || typeof d.sources !== 'object' || Array.isArray(d.sources)
    || !Array.isArray(d.notes) || d.notes.length > 20 || d.notes.some(n => typeof n !== 'string' || n.length > 1000)
    || Object.keys(d.values).sort().join() !== Object.keys(d.sources).sort().join()) return fail();
  for (const [key, value] of Object.entries(d.values)) {
    if (!fields[context.capability]?.includes(key) || !context.evidence.some(e => e.id === d.sources[key])) return fail();
    if (key === 'alarm_arns') {
      if (!Array.isArray(value) || value.length > 10 || new Set(value).size !== value.length || value.some(a => typeof a !== 'string' || !a || a.length > 2048)) return fail();
    } else if (key === 'scenario_paths') {
      if (!Array.isArray(value) || value.length > 20 || value.some(v => typeof v !== 'string' || !v || v.length > 512 || v.startsWith('/') || v.split('/').includes('..'))) return fail();
    } else if (typeof value !== 'string' || !value || value.length > (valueLimits[key] || 0)) return fail();
    if (key.endsWith('_revision') && (typeof value !== 'string' || !/^[a-f0-9]{40}$/.test(value))) return fail();
    if (key === 'target_url') {
      try { const url = new URL(String(value)); if (url.protocol !== 'https:' || url.username || url.password || url.hash) return fail(); }
      catch { return fail(); }
    }
  }
  if (securityFields[context.capability]) {
    if (context.service_id !== 'security') return fail();
    if (context.evidence.some(e => e.kind === 'security_source'
      && (e.value as Record<string, unknown>)?.repository_binding_id === context.selection?.repository_binding_id
      && (e.value as Record<string, unknown>)?.branch_selection_supported === false)
      && ['branch', 'head_revision'].some(key => key in d.values)) return fail();
    const integration = ['integration_id', 'integration_created_at', 'source_bucket'];
    for (const key of ['connection_id', 'region', 'source_id', ...integration]) {
      if (!(key in d.values)) continue;
      const entry = context.evidence.find(e => e.id === d.sources[key]);
      const kind = key === 'source_id' ? 'security_source' : integration.includes(key) ? 'continuum_integration' : 'security_target';
      if (entry?.kind !== kind || (entry.value as Record<string, unknown>)?.[key] !== d.values[key]) return fail();
    }
    if (d.values.source_id) {
      const value = context.evidence.find(e => e.id === d.sources.source_id)?.value as { reference?: { record_type?: string }; repository_binding_id?: string };
      const expected = context.capability === 'threat_model' ? 'document' : 'repository_commit';
      if (value?.reference?.record_type !== expected || expected === 'repository_commit' && value.repository_binding_id !== context.selection?.repository_binding_id) return fail();
    }
    if (integration.some(k => k in d.values) && (!integration.every(k => k in d.values) || new Set(integration.map(k => d.sources[k])).size !== 1)) return fail();
    if (d.values.integration_id && !/^[a-f0-9]{32}$/.test(String(d.values.integration_id))) return fail();
    if (d.values.source_bucket && !/^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$/.test(String(d.values.source_bucket))) return fail();
  }
  if (context.capability === 'investigation' && Object.keys(d.values).length) {
    const required = ['binding_id', 'workload_kind', 'resource_arn', 'telemetry_arn', 'reader_mode',
      ...(d.values.reader_mode === 'existing' ? ['role_arn'] : [])];
    if (required.some(key => !d.values[key])) return fail();
  }
  if (context.capability === 'investigation' && Object.keys(d.values).length && !context.evidence.some(e =>
    e.kind === 'investigation_target' && Object.entries(d.values).filter(([key]) => !['alarm_arns', 'investigation_guidance'].includes(key)).every(([key, value]) =>
      (e.value as Record<string, unknown>)?.[key] === value && d.sources[key] === e.id))) return fail();
  if (d.values.alarm_arns !== undefined && !context.evidence.some(e => {
    const value = e.value as { resource_arn?: string; complete?: boolean; alarms?: { alarm_arn: string }[] };
    return e.kind === 'workload_alarms' && e.id === d.sources.alarm_arns
      && value.resource_arn === d.values.resource_arn && value.complete === true
      && (d.values.alarm_arns as string[]).every(a => value.alarms?.some(row => row.alarm_arn === a));
  })) return fail();
  const repository = context.evidence.find(e => e.id === 'repository' && e.kind === 'repository')?.value as Record<string, unknown> | undefined;
  for (const field of ['branch', 'head_revision']) {
    if (d.values[field] !== undefined && d.values[field] !== repository?.[field]) return fail();
  }
  // A saved inventory pin is not evidence of a deployed comparison base.
  if (d.values.base_revision !== undefined && d.values.base_revision !== context.current_values.base_revision
    && !context.evidence.some(e => e.kind === 'deployment' && (e.value as Record<string, unknown>)?.base_revision === d.values.base_revision)) return fail();
  if (d.values.base_revision && d.values.base_revision === d.values.head_revision) return fail();
  return d;
}
