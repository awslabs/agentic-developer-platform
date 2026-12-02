import type { SecurityConfiguration, SecurityFinding, SecurityRemediationReceipt, SecurityResult, SecurityRun } from '@/services/l5Services';

export const scope = { tenant_id: 'tenant', product_id: 'product', project_id: 'project', relationship_revision: '1', owner_id: 'owner', visibility: 'only_me' as const };
export const source = { tenant_id: 'tenant', project_id: 'project', source_connection_id: 'repository', record_type: 'repository_commit', record_id: 'example/app', record_revision: 'a'.repeat(40) };
export const configuration = { scope, configuration_id: 'config', revision: 1, hash: 'config-one', state: 'ready', inherited_fields: [], gaps: [], handoff_state: 'linked', settings: {
  enabled: true, capabilities: ['vulnerability_remediation'], purpose: 'Review application code', source_refs: [source], exclusions: [], overrides: [], triggers: [], visibility: 'only_me',
  continuum_auto_rescan: false, continuum_delivery_mode: 'auto_merge',
} } as SecurityConfiguration;
export const run: SecurityRun = { scope, run_id: 'run-one', revision: 2, state: 'succeeded', provider_state: 'SUCCEEDED', deadline_at: '2026-11-19T15:00:00Z',
  input: { capability: 'vulnerability_remediation', binding_id: 'binding', configuration_revision: 1, sources: [source] },
  monitoring: { state: 'finished', progress_state: 'observed', poll_attempts: 2, consecutive_poll_errors: 0, last_successful_poll_at: '2026-11-19T12:00:00Z' } };
export const secondRun: SecurityRun = { ...run, run_id: 'run-two', revision: 1, state: 'running', provider_state: 'RUNNING', monitoring: { ...run.monitoring!, state: 'current' } };
export const result: SecurityResult = { scope, result_id: 'result-one', run_id: run.run_id, revision: 1, native_job_ref: source, observed_at: '2026-11-19T12:00:00Z',
  coverage: 'complete', coverage_mode: 'full_snapshot', provider_outcome: 'completed', finding_count: 3,
  continuum: { artifacts: ['first', 'second'].map(id => ({ artifactId: `patch-${id}`, artifactType: 'PATCH', issue_id: `issue-${id}`,
    body: { patch: { patch: 'Retained patch content', patchSha256: 'a'.repeat(64), delivery: { status: 'DELIVERED' } } } })) } } as SecurityResult;
export const findings: SecurityFinding[] = ['first', 'second', 'third'].map((id, index) => ({
  finding_id: `finding-${id}`, native_id: `aws-finding-${id}`, continuum: { issue_id: `issue-${id}` }, kind: 'static_finding',
  claim: ['Progress import accepts unexpected object keys', 'Imported preferences need validation', 'Review a dependency advisory'][index],
  provider_severity: index === 0 ? 'high' : 'medium', validation: 'supported', source_refs: [source], evidence: [],
  locations: [{ filePath: 'app/progress.js', lineStart: 42 + index }], assumptions: [], mitigations: ['Validate imported fields before applying them.'],
}));
export const taskId = 'tsk_11111111-1111-4111-8111-111111111111';
export function repair(state: 'running' | 'blocked' | 'merged' = 'blocked'): SecurityRemediationReceipt {
  const head = 'b'.repeat(40);
  return { state: state === 'running' ? 'task_pending' : 'pr_ready_unverified', fixed: false, auto_rescan: false, delivery_mode: 'auto_merge', task_id: taskId,
    idempotency_key: 'saved-repair', task_request: {}, patch_artifact_ids: ['patch-first', 'patch-second'], task_observation: { state: state === 'running' ? 'running' : 'completed' },
    ...(state === 'running' ? {} : { publication: { provider: 'gitlab', url: 'https://gitlab.example.test/group/app/-/merge_requests/6', number: 6, branch: 'repair', head_revision: head, validation_status: 'passed' },
      ci: { state: state === 'blocked' ? 'blocked' : 'passed', head_revision: head, reason_codes: state === 'blocked' ? ['required_check_failed'] : [] },
      merge: { state: state === 'blocked' ? 'blocked' : 'merged', head_revision: head, reason_codes: state === 'blocked' ? ['required_check_failed'] : [], ...(state === 'merged' ? { merge_commit: 'c'.repeat(40) } : {}) } }),
    continuation: { schema: 'continuum-continuation/v1', mode: 'server', operation_id: 'operation', state: state === 'running' ? 'running' : state === 'blocked' ? 'blocked' : 'complete',
      stage: state === 'running' ? 'waiting_task' : state === 'blocked' ? 'waiting_ci' : 'complete', reason_code: state === 'blocked' ? 'required_check_failed' : null,
      updated_at: '2026-11-19T12:30:00Z', expires_at: '2099-01-01T00:00:00Z', retry_at: null } };
}
export const context = { auto_rescan: false, delivery_mode: 'auto_merge' as const, auto_merge_allowed: true, repository_alias: 'app',
  repository: { provider: 'gitlab', repository_id: 'repo', repository: 'example/app' }, acceptance_criteria: ['Import validation passes'], patch_artifact_ids: ['patch-first', 'patch-second'], review_constraints: [], validation_checks: [] };
