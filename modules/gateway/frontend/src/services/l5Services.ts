import { apiClient } from './api';
import { productReceipt, type RecordReference } from './products';

export interface SecurityOptions {
  connections: RecordReference[];
  sources: RecordReference[];
  regions: string[];
  capabilities: ('threat_model' | 'code_review')[];
  unavailable_reasons: string[];
}

export interface SecuritySettings {
  profile_ref: RecordReference;
  source_refs: RecordReference[];
  connection_ref?: RecordReference;
  region?: string;
  capabilities: ('threat_model' | 'code_review')[];
  enabled: boolean;
  visibility: 'only_me' | 'product_team';
  exclusions: string[];
  overrides: { field: string; reason: string; value: unknown }[];
  triggers: { trigger_id: string; kind: string; enabled: boolean; capability?: string; binding_id?: string; source_refs: RecordReference[]; debounce_seconds: number; schedule?: string }[];
  monitoring?: { poll_interval_seconds?: number; poll_grace_seconds?: number; stall_after_seconds?: number };
}

export interface SecurityScope { tenant_id: string; product_id: string; project_id: string; relationship_revision: string }

export const matchesSecurityScope = (scope: SecurityScope | undefined, expected: SecurityScope | undefined, productId: string, projectId: string) =>
  Boolean(scope && expected && scope.tenant_id === expected.tenant_id && scope.product_id === productId && scope.project_id === projectId
    && scope.relationship_revision === expected.relationship_revision);

export interface SecurityConfiguration {
  scope: SecurityScope;
  configuration_id: string;
  revision: number;
  state: 'draft' | 'needs_input' | 'ready' | 'disabled';
  settings: SecuritySettings;
  inherited_fields: string[];
  gaps: string[];
  handoff_state: string;
  hash: string;
}

export interface Versioned<T> { value: T; etag: string }

export const securityPath = (productId: string, projectId: string) =>
  `/v1/products/${encodeURIComponent(productId)}/projects/${encodeURIComponent(projectId)}/services/security`;

export const getSecurityOptions = (productId: string, projectId: string) =>
  apiClient.get<SecurityOptions>(`${securityPath(productId, projectId)}/configuration/options`);

export const getSecurityConfiguration = (productId: string, projectId: string) =>
  apiClient.requestWithEtag<SecurityConfiguration>(`${securityPath(productId, projectId)}/configuration`);

export const saveSecurityConfiguration = (
  productId: string, projectId: string, settings: Partial<Omit<SecuritySettings, 'profile_ref'>>,
  etag?: string, receipt = productReceipt(),
) => apiClient.requestWithEtag<SecurityConfiguration>(`${securityPath(productId, projectId)}/configuration`, {
  method: 'PUT',
  headers: { 'Idempotency-Key': receipt, ...(etag ? { 'If-Match': etag } : { 'If-None-Match': '*' }) },
  body: settings,
});

export interface SecurityBinding {
  scope: SecurityScope;
  binding_id: string;
  configuration_id: string;
  revision: number;
  generation: number;
  state: string;
  ownership: 'adp_created' | 'customer_linked';
  connection_ref: RecordReference;
  native_resource_ref?: RecordReference;
  gaps: string[];
  readiness: { capability: string; state: string; reason_codes: string[] }[];
}

export interface SecurityBindingOperation {
  operation_id: string;
  action: BindingAction;
  state: 'accepted' | 'running' | 'waiting' | 'succeeded' | 'blocked' | 'failed' | 'outcome_unknown';
  revision: number;
  gaps: string[];
  binding_id?: string;
}

export type BindingAction = 'create' | 'link' | 'check' | 'update' | 'suspend' | 'resume' | 'unlink' | 'cleanup';
export type BindingRequest = { action: BindingAction; configuration_revision: number; binding_id?: string; native_resource_ref?: RecordReference; owned_cleanup_confirmed?: true };

export const listSecurityBindings = (productId: string, projectId: string) =>
  apiClient.get<{ items: SecurityBinding[] }>(`${securityPath(productId, projectId)}/bindings`);

export const getSecurityBinding = (productId: string, projectId: string, bindingId: string) =>
  apiClient.requestWithEtag<SecurityBinding>(`${securityPath(productId, projectId)}/bindings/${encodeURIComponent(bindingId)}`);

export const startSecurityBindingOperation = (
  productId: string, projectId: string, request: BindingRequest, etag?: string, receipt = productReceipt(),
) => apiClient.requestWithEtag<SecurityBindingOperation>(`${securityPath(productId, projectId)}/binding-operations`, {
  method: 'POST', headers: { 'Idempotency-Key': receipt, ...(etag ? { 'If-Match': etag } : {}) }, body: request,
});

export const getSecurityBindingOperation = (productId: string, projectId: string, operationId: string) =>
  apiClient.get<SecurityBindingOperation>(`${securityPath(productId, projectId)}/binding-operations/${encodeURIComponent(operationId)}`);

export const reconcileSecurityBindingOperation = (
  productId: string, projectId: string, operationId: string, reason: string, receipt = productReceipt(),
) => apiClient.requestWithEtag<SecurityBindingOperation>(`${securityPath(productId, projectId)}/binding-operations/${encodeURIComponent(operationId)}/reconcile`, {
  method: 'POST', headers: { 'Idempotency-Key': receipt }, body: { reason },
});

export interface SecurityRunInput {
  configuration_revision: number;
  binding_id: string;
  capability: SecuritySettings['capabilities'][number];
  sources: RecordReference[];
  pr_base?: string;
  pr_head?: string;
}

export interface SecurityRunMonitoring {
  state: 'not_started' | 'current' | 'overdue' | 'degraded' | 'finished';
  progress_state: 'unknown' | 'observed' | 'suspected_stalled';
  poll_attempts: number;
  consecutive_poll_errors: number;
  last_poll_attempt_at?: string;
  last_successful_poll_at?: string;
  next_poll_at?: string;
  last_progress_at?: string;
  progress_baseline_at?: string;
  latest_observation?: {
    native_status?: string;
    outcome: string;
    progress_coverage: 'complete' | 'partial' | 'unavailable';
    phases?: { name: string; native_status?: string }[];
    tasks?: { running: number; completed: number; failed: number; stopped: number; unknown: number };
  };
}

export interface SecurityRun {
  scope: SecurityScope;
  run_id: string;
  revision: number;
  state: string;
  provider_state: string;
  deadline_at: string;
  input?: SecurityRunInput;
  monitoring?: SecurityRunMonitoring;
  admission?: { monitoring_policy: { poll_interval_seconds: number; poll_grace_seconds: number; stall_after_seconds?: number } };
  publication_id?: string;
}

export const listSecurityRuns = (productId: string, projectId: string, cursor?: string) =>
  apiClient.get<{ items: SecurityRun[]; next_cursor?: string }>(`${securityPath(productId, projectId)}/runs${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`);

export const getSecurityRun = (productId: string, projectId: string, runId: string) =>
  apiClient.requestWithEtag<SecurityRun>(`${securityPath(productId, projectId)}/runs/${encodeURIComponent(runId)}`);

export const submitSecurityRun = (
  productId: string, projectId: string, input: SecurityRunInput, receipt = productReceipt(),
) => apiClient.requestWithEtag<SecurityRun>(`${securityPath(productId, projectId)}/runs`, {
  method: 'POST', headers: { 'Idempotency-Key': receipt }, body: input,
});

export const mutateSecurityRun = (
  productId: string, projectId: string, runId: string, action: 'cancel' | 'reconcile' | 'retry', reason: string, receipt = productReceipt(),
) => apiClient.requestWithEtag<SecurityRun>(`${securityPath(productId, projectId)}/runs/${encodeURIComponent(runId)}/${action}`, {
  method: 'POST', headers: { 'Idempotency-Key': receipt }, body: { reason },
});

export interface SecurityResult {
  scope: SecurityScope;
  result_id: string;
  run_id: string;
  revision: number;
  observed_at: string;
  coverage: 'complete' | 'partial' | 'unknown';
  coverage_mode: string;
  finding_count?: number;
  provider_outcome?: 'completed' | 'failed' | 'outcome_unknown';
  native_job_ref: RecordReference;
  admission?: { adapter_revision: string; binding_generation: number; source_snapshots: { source_ref: RecordReference; snapshot_id: string }[] };
  publication_id?: string;
}

export interface SecurityFinding {
  finding_id: string;
  native_id: string;
  claim: string;
  kind: 'candidate_threat' | 'static_finding';
  provider_severity: string;
  validation: 'candidate' | 'supported' | 'contradicted' | 'unverified';
  source_refs: RecordReference[];
  evidence: { artifact_id: string; version: string }[];
  locations: string[];
  assumptions: string[];
  mitigations: string[];
}

export interface SecurityTriage {
  finding_id: string;
  revision: number;
  actor_id: string;
  observed_at: string;
  decision: SecurityTriageInput;
}
export interface SecurityTriageInput { decision: 'open' | 'accepted_risk' | 'false_positive' | 'resolved'; reason: string }
export interface SecurityComparison {
  comparability: 'comparable' | 'partial' | 'incomparable';
  reasons: string[];
  baseline_revision?: number;
  candidate_revision?: number;
  new_findings?: string[];
  unchanged_findings?: string[];
  resolved_findings?: string[];
}
export interface SecurityPublication {
  publication_id: string;
  result_id: string;
  state: 'pending' | 'publishing' | 'published' | 'retry_wait' | 'unavailable' | 'invalidated';
  receipt_id?: string;
  consumer_revision?: string;
  invalidation_watermark: number;
}

const resultPath = (productId: string, projectId: string, resultId: string) =>
  `${securityPath(productId, projectId)}/results/${encodeURIComponent(resultId)}`;

export const listSecurityResults = (productId: string, projectId: string, cursor?: string) =>
  apiClient.get<{ items: SecurityResult[]; next_cursor?: string }>(`${securityPath(productId, projectId)}/results${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`);
export const getSecurityResult = (productId: string, projectId: string, resultId: string) =>
  apiClient.get<SecurityResult>(resultPath(productId, projectId, resultId));
export const listSecurityFindings = (productId: string, projectId: string, resultId: string, cursor?: string) =>
  apiClient.get<{ items: SecurityFinding[]; next_cursor?: string }>(`${resultPath(productId, projectId, resultId)}/findings${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ''}`);
const triagePath = (productId: string, projectId: string, resultId: string, findingId: string) =>
  `${resultPath(productId, projectId, resultId)}/findings/${encodeURIComponent(findingId)}/triage`;
export const listSecurityTriage = (productId: string, projectId: string, resultId: string, findingId: string) =>
  apiClient.requestWithEtag<{ items: SecurityTriage[]; next_cursor?: string }>(triagePath(productId, projectId, resultId, findingId));
export const setSecurityTriage = (productId: string, projectId: string, resultId: string, findingId: string, input: SecurityTriageInput, etag: string, receipt = productReceipt()) =>
  apiClient.requestWithEtag<SecurityTriage>(triagePath(productId, projectId, resultId, findingId), {
    method: 'PUT', headers: { 'Idempotency-Key': receipt, 'If-Match': etag }, body: input,
  });
export const compareSecurityResults = (productId: string, projectId: string, baselineId: string, candidateId: string) =>
  apiClient.post<SecurityComparison>(`${securityPath(productId, projectId)}/comparisons`, { baseline_result_id: baselineId, candidate_result_id: candidateId });
export const getSecurityPublication = (productId: string, projectId: string, publicationId: string) =>
  apiClient.get<SecurityPublication>(`${securityPath(productId, projectId)}/publications/${encodeURIComponent(publicationId)}`);
export const retrySecurityPublication = (productId: string, projectId: string, publicationId: string, reason: string, receipt = productReceipt()) =>
  apiClient.request<SecurityPublication>(`${securityPath(productId, projectId)}/publications/${encodeURIComponent(publicationId)}/retry`, {
    method: 'POST', headers: { 'Idempotency-Key': receipt }, body: { reason },
  });
