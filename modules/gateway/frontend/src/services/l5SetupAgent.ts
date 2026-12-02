import { apiClient } from './api';
import { getAccessToken } from './auth';
import { deploymentSetting } from '@/config/runtime';

export type ReleaseCapability = 'release_readiness' | 'release_verification';
export type SecuritySetupCapability = 'threat_model' | 'code_review' | 'vulnerability_remediation';
export type SetupCapability = ReleaseCapability | 'investigation' | SecuritySetupCapability;
export const isSecuritySetup = (capability: SetupCapability) => ['threat_model', 'code_review', 'vulnerability_remediation'].includes(capability);
export type SetupValues = Record<string, string | string[]>;
export interface SetupSelection { repository_binding_id?: string | null; repository_branch?: string | null; environment_binding_id: string }
export interface SetupOption {
  binding_id: string; kind: string; provider: string; label: string; native_id: string; namespace: string;
  revision: number; status: string; connection_id?: string; account_id?: string; region?: string;
}
export interface SetupEvidence { id: string; kind?: string; value?: Record<string, unknown> }
export interface SetupExecution { phase: string; error?: { code?: string }; run_id?: string; result_id?: string; finding_count?: number; message?: string }
export interface SetupTask {
  execution?: SetupExecution;
  discovery_reads?: { kind: string; target_id?: string | null; path?: string }[];
  discovery_evidence?: SetupEvidence[];
  idempotency_key: string; request: { inputs: { l5_setup: {
    service_id?: string; continuation?: { contract: string }; context_id: string; capability: SetupCapability; selection: SetupSelection; current_values?: SetupValues; discovery?: { version: number }; execution?: { mode: string; expires_at: string }; evidence: SetupEvidence[];
  } }; [key: string]: unknown }; status: string; task_id: string | null;
}
export interface SetupDraft {
  schema_version: 'l5.setup-autofill.v1'; capability: SetupCapability; revision: number; values: SetupValues;
  selection: SetupSelection | null; options: SetupOption[]; profile_revision: number; task: SetupTask | null;
  fields: string[]; runtime_ready: boolean; runtime_gaps: string[];
}
export interface SetupDocument {
  schema_version: 'l5.setup-autofill.v1'; context_id: string; capability: SetupCapability;
  values: SetupValues; sources: Record<string, string>; notes: string[];
}
export interface SetupTaskSnapshot {
  task_id: string; status: string; input_request: { input_request_id: string; prompt: string } | null;
  result: { artifact_ids: string[] } | null; error: { message?: string; code?: string } | null;
}
const prefix = (p: string, j: string, c: SetupCapability) =>
  `/v1/products/${encodeURIComponent(p)}/projects/${encodeURIComponent(j)}/services/${isSecuritySetup(c) ? 'security' : 'devops'}/setup-drafts/${c}`;
export const readSetupDraft = (p: string, j: string, c: SetupCapability, signal?: AbortSignal) =>
  apiClient.get<SetupDraft>(prefix(p, j, c), signal);
export const saveSetupDraft = (p: string, j: string, c: SetupCapability, body: unknown) =>
  apiClient.put<SetupDraft>(prefix(p, j, c), body);
export const prepareSetupTask = (p: string, j: string, c: SetupCapability, body: unknown, key: string) =>
  apiClient.request<SetupDraft>(prefix(p, j, c) + '/prepare', { method: 'POST', body, headers: { 'Idempotency-Key': key } });
export const readSetupContinuation = (p: string, j: string) =>
  apiClient.get<{ prior_task_id: string; snapshot: string; expected_revision: number }>(prefix(p, j, 'investigation') + '/continuation');
export const continueSetupTask = (p: string, j: string, body: unknown, key: string) =>
  apiClient.request<SetupDraft>(prefix(p, j, 'investigation') + '/continue', { method: 'POST', body, headers: { 'Idempotency-Key': key } });
export const submitSetupTask = (task: SetupTask) => apiClient.request<{ task_id: string; status: string }>('/v1/tasks', {
  method: 'POST', body: task.request, headers: { 'Idempotency-Key': task.idempotency_key },
});
export const readSetupTask = (id: string, signal?: AbortSignal) => apiClient.get<SetupTaskSnapshot>(`/v1/tasks/${encodeURIComponent(id)}`, signal);
export const sendSetupInstruction = (id: string, text: string, commandId: string, replyTo?: string) =>
  apiClient.post(`/v1/tasks/${encodeURIComponent(id)}/messages`, { schema_version: '1.0', command_id: commandId, text,
    ...(replyTo ? { reply_to: replyTo } : {}) });
export const cancelSetupTask = (id: string, commandId: string) => apiClient.post(`/v1/tasks/${encodeURIComponent(id)}/cancel`, {
  schema_version: '1.0', command_id: commandId, reason: 'Cancelled from the service setup card.',
});
export const terminalSetupTask = (status: string) => ['completed', 'failed', 'cancelled'].includes(status);

const setupValueLimits: Record<string, number> = { connection_id: 255, region: 32, source_id: 128, integration_id: 32, integration_created_at: 128, source_bucket: 63, binding_id: 36, workload_kind: 6, resource_arn: 2048, telemetry_arn: 2048, reader_mode: 8, access_profile: 11, role_arn: 2048, investigation_guidance: 2000, branch: 255, base_revision: 40, head_revision: 40, pipeline: 512,
  deployment_target: 1024, target_url: 2048, test_profile_id: 512, test_profile_version: 128, credential_reference: 512 };

function canonicalEvidence(value: unknown): string {
  if (Array.isArray(value)) return '[' + value.map(canonicalEvidence).join(',') + ']';
  if (value && typeof value === 'object') return '{' + Object.entries(value).sort(([a], [b]) => a.localeCompare(b))
    .map(([key, entry]) => JSON.stringify(key) + ':' + canonicalEvidence(entry)).join(',') + '}';
  return JSON.stringify(value);
}

export function parseSetupDocument(value: unknown, task: SetupTask, allowedFields: string[]): SetupDocument {
  const fail = () => { throw new Error('The Task output does not match this setup form.'); };
  if (!value || typeof value !== 'object' || Array.isArray(value)) return fail();
  const doc = value as SetupDocument, context = task.request.inputs.l5_setup;
  // The submitted request stays immutable; the host retains observations made
  // during that Task separately and returns them with its refreshed status.
  const discoveries = [1, 2, 3].includes(context.discovery?.version ?? 0) ? task.discovery_evidence || [] : [];
  if ([context.evidence, discoveries].some(items => new Set(items.map(e => e.id)).size !== items.length)) return fail();
  const byId = new Map(context.evidence.map(e => [e.id, e]));
  for (const entry of discoveries) {
    const prior = byId.get(entry.id);
    // A continuation pins cited observations in its request and also retains
    // the original discovery history. Only identical copies may overlap.
    if (prior && (context.continuation?.contract !== 'l5.setup-continuation.v1'
      || canonicalEvidence(prior) !== canonicalEvidence(entry))) return fail();
    byId.set(entry.id, entry);
  }
  const evidence = [...byId.values()];
  if (Object.keys(doc).sort().join() !== ['schema_version', 'context_id', 'capability', 'values', 'sources', 'notes'].sort().join()
    || doc.schema_version !== 'l5.setup-autofill.v1' || doc.context_id !== context.context_id || doc.capability !== context.capability
    || !doc.values || typeof doc.values !== 'object' || Array.isArray(doc.values)
    || !doc.sources || typeof doc.sources !== 'object' || Array.isArray(doc.sources)
    || !Array.isArray(doc.notes) || doc.notes.length > 20 || doc.notes.some(n => typeof n !== 'string' || n.length > 1000)
    || Object.keys(doc.values).sort().join() !== Object.keys(doc.sources).sort().join()) return fail();
  for (const [field, v] of Object.entries(doc.values)) {
    if (!allowedFields.includes(field) || !evidence.some(e => e.id === doc.sources[field])) return fail();
    if (field === 'alarm_arns') {
      if (!Array.isArray(v) || v.length > 10 || new Set(v).size !== v.length || v.some(a => typeof a !== 'string' || !a || a.length > 2048)) return fail();
    } else if (field === 'scenario_paths') {
      if (!Array.isArray(v) || v.length > 20 || v.some(p => typeof p !== 'string' || !p || p.length > 512 || p.startsWith('/') || p.split('/').includes('..'))) return fail();
    } else if (typeof v !== 'string' || !v || v.length > (setupValueLimits[field] || 0)) return fail();
    if (field === 'target_url') {
      try { const url = new URL(String(v)); if (url.protocol !== 'https:' || url.username || url.password || url.hash) return fail(); } catch { return fail(); }
    }
    if (field.endsWith('_revision') && (typeof v !== 'string' || !/^[a-f0-9]{40}$/.test(v))) return fail();
  }
  if (isSecuritySetup(context.capability)) {
    if (context.service_id !== 'security') return fail();
    if (evidence.some(e => e.kind === 'security_source'
      && e.value?.repository_binding_id === context.selection?.repository_binding_id && e.value?.branch_selection_supported === false)
      && ['branch', 'head_revision'].some(key => key in doc.values)) return fail();
    const integration = ['integration_id', 'integration_created_at', 'source_bucket'];
    for (const key of ['connection_id', 'region', 'source_id', ...integration]) {
      if (!(key in doc.values)) continue;
      const entry = evidence.find(e => e.id === doc.sources[key]);
      const kind = key === 'source_id' ? 'security_source' : integration.includes(key) ? 'continuum_integration' : 'security_target';
      if (entry?.kind !== kind || (entry.value as Record<string, unknown>)?.[key] !== doc.values[key]) return fail();
    }
    if (doc.values.source_id) {
      const value = evidence.find(e => e.id === doc.sources.source_id)?.value as { reference?: { record_type?: string }; repository_binding_id?: string };
      const expected = context.capability === 'threat_model' ? 'document' : 'repository_commit';
      if (value?.reference?.record_type !== expected || expected === 'repository_commit' && value.repository_binding_id !== context.selection?.repository_binding_id) return fail();
    }
    if (integration.some(k => k in doc.values) && (!integration.every(k => k in doc.values) || new Set(integration.map(k => doc.sources[k])).size !== 1)) return fail();
    if (doc.values.integration_id && !/^[a-f0-9]{32}$/.test(String(doc.values.integration_id))) return fail();
    if (doc.values.source_bucket && !/^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$/.test(String(doc.values.source_bucket))) return fail();
  }
  if (context.capability === 'investigation' && Object.keys(doc.values).length) {
    const required = ['binding_id', 'workload_kind', 'resource_arn', 'telemetry_arn', 'reader_mode',
      ...(doc.values.reader_mode === 'existing' ? ['role_arn'] : [])];
    if (required.some(key => !doc.values[key])) return fail();
  }
  if (context.capability === 'investigation' && Object.keys(doc.values).length && !evidence.some(e =>
    e.kind === 'investigation_target' && Object.entries(doc.values).filter(([key]) => !['alarm_arns', 'investigation_guidance'].includes(key)).every(([key, v]) => e.value?.[key] === v && doc.sources[key] === e.id))) return fail();
  if (doc.values.alarm_arns !== undefined && !evidence.some(e => {
    const value = e.value as { resource_arn?: string; complete?: boolean; alarms?: { alarm_arn: string }[] };
    return e.kind === 'workload_alarms' && e.id === doc.sources.alarm_arns
      && value.resource_arn === doc.values.resource_arn && value.complete === true
      && (doc.values.alarm_arns as string[]).every(a => value.alarms?.some(row => row.alarm_arn === a));
  })) return fail();
  if ([1, 2, 3].includes(context.discovery?.version ?? 0)) {
    const reads = task.discovery_reads || [];
    if (context.evidence.some(e => e.kind === 'repository') && !reads.some(r => r.kind === 'repository_file')) return fail();
    if (isSecuritySetup(context.capability) && !reads.some(r => r.kind === 'security_configuration')) return fail();
    if (!isSecuritySetup(context.capability) && Object.keys(doc.values).length && !['deployment', 'alarms', ...(context.discovery?.version === 2 ? ['reader'] : [])].every(kind => reads.some(r => r.kind === kind && r.target_id === doc.sources.resource_arn))) return fail();
  }
  const repository = evidence.find(e => e.id === 'repository' && e.kind === 'repository')?.value;
  if (isSecuritySetup(context.capability) && ['branch', 'head_revision'].some(field => doc.values[field] !== undefined && doc.values[field] !== repository?.[field])) return fail();
  if (doc.values.base_revision && doc.values.base_revision === doc.values.head_revision) return fail();
  return doc;
}

export function mergeSetupAutofill(values: SetupValues, edited: ReadonlySet<string>, document: SetupDocument): SetupValues {
  return { ...values, ...Object.fromEntries(Object.entries(document.values).filter(([key]) => !edited.has(key) && !values[key]?.length)) };
}

export async function downloadSetupDocument(task: SetupTask, snapshot: SetupTaskSnapshot, fields: string[], signal: AbortSignal): Promise<SetupDocument> {
  if (snapshot.status !== 'completed' || snapshot.task_id !== task.task_id || !snapshot.result
    || !Array.isArray(snapshot.result.artifact_ids) || snapshot.result.artifact_ids.length > 8) throw new Error('Setup Task has no completed result.');
  for (const artifact of snapshot.result.artifact_ids) {
    if (!/^art_[0-9a-f-]{36}$/.test(artifact)) throw new Error('Invalid Task artifact reference.');
    const token = getAccessToken();
    if (!token) throw new Error('Sign in to read the setup result.');
    // Authenticated browser request to this deployment's Task artifact API.
    // nosemgrep: tmp.gitlab.nodejs_scan.javascript-ssrf-rule-node_ssrf
    const response = await fetch(`${deploymentSetting('VITE_API_URL') || '/api'}/v1/tasks/${encodeURIComponent(task.task_id!)}/artifacts/${encodeURIComponent(artifact)}`,
      { headers: { Authorization: `Bearer ${token}` }, signal, redirect: 'error', cache: 'no-store' });
    if (!response.ok) throw new Error(`Setup artifact read failed (${response.status}).`);
    if (response.headers.get('content-type')?.split(';')[0] !== 'application/json') { await response.body?.cancel(); continue; }
    if (!response.body) throw new Error('Setup output is unavailable.');
    const reader = response.body.getReader(), parts: Uint8Array[] = [];
    let length = 0;
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        length += value.byteLength;
        if (length > 1048576) throw new Error('Setup output exceeds the artifact limit.');
        parts.push(value);
      }
    } finally { await reader.cancel().catch(() => undefined); reader.releaseLock(); }
    const bytes = new Uint8Array(length);
    let offset = 0;
    for (const part of parts) { bytes.set(part, offset); offset += part.byteLength; }
    const actual = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)), x => x.toString(16).padStart(2, '0')).join('');
    if (actual !== response.headers.get('x-adp-content-sha256')) throw new Error('Setup artifact integrity check failed.');
    const report = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes));
    if (report?.schema_version === 'l5.setup-autofill.v1') return parseSetupDocument(report, task, fields);
    const documents = report && typeof report === 'object' ? report.documents : null;
    if (Array.isArray(documents)) {
      const selected = documents.filter(d => d?.name === 'setup-autofill.json' && d.media_type === 'application/json');
      if (selected.length === 1 && typeof selected[0].content === 'string') return parseSetupDocument(JSON.parse(selected[0].content), task, fields);
    }
  }
  throw new Error('The Task completed without typed setup values.');
}
