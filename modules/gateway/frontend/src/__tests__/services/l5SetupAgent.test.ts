import { webcrypto } from 'node:crypto';
import { afterEach, expect, it, vi } from 'vitest';
import { downloadSetupDocument, parseSetupDocument, type SetupTask } from '@/services/l5SetupAgent';
vi.mock('@/services/auth', () => ({ getAccessToken: () => 'fixture-token' }));
vi.mock('@/config/runtime', () => ({ deploymentSetting: () => '/api' }));
afterEach(() => vi.unstubAllGlobals());

it('rejects moving-branch values for a source admitted only at its registered revision', () => {
  const evidence = [
    { id: 'source', kind: 'security_source', value: { source_id: 'source', repository_binding_id: 'repo', branch_selection_supported: false,
      reference: { record_type: 'repository_commit' } } },
    { id: 'repository', kind: 'repository', value: { branch: 'main', head_revision: 'a'.repeat(40) } },
  ];
  const selected: SetupTask = { task_id: 'tsk-test', idempotency_key: 'key', status: 'completed',
    request: { inputs: { l5_setup: { service_id: 'security', capability: 'code_review', context_id: 'security', evidence,
      selection: { repository_binding_id: 'repo', environment_binding_id: 'env' } } } } };
  const output = { schema_version: 'l5.setup-autofill.v1', capability: 'code_review', context_id: 'security',
    values: { source_id: 'source' }, sources: { source_id: 'source' }, notes: [] };
  expect(parseSetupDocument(output, selected, ['source_id', 'branch', 'head_revision'])).toEqual(output);
  for (const field of ['branch', 'head_revision'] as const) {
    expect(() => parseSetupDocument({ ...output, values: { ...output.values, [field]: evidence[1].value[field] },
      sources: { ...output.sources, [field]: 'repository' } }, selected, ['source_id', 'branch', 'head_revision'])).toThrow();
  }
});

it.each(['threat_model', 'code_review', 'vulnerability_remediation'] as const)('binds %s values to the selected target, repository and capability', capability => {
  const target = { connection_id: 'aws', region: 'us-east-1' };
  const values = { ...target, source_id: 'source' };
  const output = { schema_version: 'l5.setup-autofill.v1', context_id: 'security', capability, values,
    sources: { connection_id: 'target', region: 'target', source_id: 'source' }, notes: [] };
  const context = { context_id: 'security', service_id: 'security', capability, discovery: { version: 3 },
    selection: { repository_binding_id: 'repo', environment_binding_id: 'env' }, evidence: [
      { id: 'target', kind: 'security_target', value: target },
      { id: 'source', kind: 'security_source', value: { source_id: 'source', repository_binding_id: 'repo',
        reference: { record_type: capability === 'threat_model' ? 'document' : 'repository_commit' } } },
    ] };
  const selected: SetupTask = { task_id: 'tsk-test', idempotency_key: 'key', status: 'completed',
    request: { inputs: { l5_setup: context } }, discovery_reads: [{ kind: 'security_configuration' }] };
  const fields = Object.keys(values);
  expect(parseSetupDocument(output, selected, fields)).toEqual(output);
  expect(() => parseSetupDocument(output, { ...selected, discovery_reads: [] }, fields)).toThrow();
  expect(() => parseSetupDocument({ ...output, values: { ...values, connection_id: 'another' } }, selected, fields)).toThrow();
  expect(() => parseSetupDocument({ ...output, values: { ...values, source_bucket: 'invented' },
    sources: { ...output.sources, source_bucket: 'source' } }, selected, [...fields, 'source_bucket'])).toThrow();
  if (capability !== 'threat_model') expect(() => parseSetupDocument(output, { ...selected, request: { inputs: { l5_setup: {
    ...context, selection: { ...context.selection, repository_binding_id: 'another' },
  } } } }, fields)).toThrow();
});
const task: SetupTask = { task_id: 'tsk_10000000-0000-4000-8000-000000000000', status: 'completed', idempotency_key: 'key',
  request: { inputs: { l5_setup: { context_id: 'ctx', capability: 'release_readiness',
    selection: { repository_binding_id: 'repo', environment_binding_id: 'env' }, evidence: [{ id: 'repository' }] } } } };
const document = { schema_version: 'l5.setup-autofill.v1', context_id: 'ctx', capability: 'release_readiness',
  values: { branch: 'main' }, sources: { branch: 'repository' }, notes: [] };
const snapshot = { task_id: task.task_id!, status: 'completed', input_request: null, error: null,
  result: { artifact_ids: ['art_20000000-0000-4000-8000-000000000000'] } };
it.each([1, 2])('accepts version %s discoveries while rejecting invented or conflicting evidence', version => {
  const values = { binding_id: 'space', workload_kind: 'ecs', resource_arn: 'service-one', telemetry_arn: 'logs-one', reader_mode: 'managed' };
  const context = { ...task.request.inputs.l5_setup, capability: 'investigation' as const, discovery: { version }, evidence: [
    { id: 'repository', kind: 'repository' }, { id: 'selected', kind: 'investigation_target', value: values },
  ] };
  const selected: SetupTask = { ...task, request: { inputs: { l5_setup: context } },
    discovery_reads: [{ kind: 'repository_file' }, { kind: 'deployment', target_id: 'selected' }, { kind: 'alarms', target_id: 'selected' }, ...(version === 2 ? [{ kind: 'reader', target_id: 'selected' }] : [])],
    discovery_evidence: [
      { id: 'read:repo', kind: 'repository_file', value: { content: 'deployed service' } },
      { id: 'read:alarms', kind: 'workload_alarms', value: { resource_arn: 'service-one', complete: true, alarms: [{ alarm_arn: 'alarm-one' }] } },
    ],
  };
  const output = { ...document, capability: 'investigation', values: { ...values, investigation_guidance: 'Inspect the service logs.', alarm_arns: ['alarm-one'] },
    sources: { ...Object.fromEntries(Object.keys(values).map(k => [k, 'selected'])), investigation_guidance: 'read:repo', alarm_arns: 'read:alarms' } };
  const fields = Object.keys(output.values);
  expect(parseSetupDocument(output, selected, fields)).toEqual(output);
  expect(context.evidence.map(e => e.id)).toEqual(['repository', 'selected']);
  if (version === 2) expect(() => parseSetupDocument(output, { ...selected,
    discovery_reads: selected.discovery_reads!.filter(r => r.kind !== 'reader') }, fields)).toThrow();
  const retained = selected.discovery_evidence![1];
  const continued = { ...selected, request: { inputs: { l5_setup: { ...context,
    continuation: { contract: 'l5.setup-continuation.v1' }, evidence: [...context.evidence, retained] } } } };
  expect(parseSetupDocument(output, continued, fields)).toEqual(output);
  const reordered = { value: retained.value, kind: retained.kind, id: retained.id };
  expect(parseSetupDocument(output, { ...continued, discovery_evidence: [selected.discovery_evidence![0], reordered] }, fields)).toEqual(output);
  expect(() => parseSetupDocument(output, { ...continued, discovery_evidence: [selected.discovery_evidence![0],
    { ...retained, value: { ...retained.value, complete: false } }] }, fields)).toThrow();
  expect(() => parseSetupDocument(output, { ...continued, discovery_evidence: [...selected.discovery_evidence!, retained] }, fields)).toThrow();
  expect(() => parseSetupDocument(output, { ...selected, request: { inputs: { l5_setup: {
    ...context, evidence: [...context.evidence, retained] } } } }, fields)).toThrow();
  expect(() => parseSetupDocument(output, { ...selected, discovery_evidence: [] }, fields)).toThrow();
  expect(() => parseSetupDocument(output, { ...selected, discovery_evidence: [...selected.discovery_evidence!, { id: 'selected', kind: 'repository_file' }] }, fields)).toThrow();
  expect(() => parseSetupDocument({ ...output, values: { ...output.values, alarm_arns: ['foreign-alarm'] } }, selected, fields)).toThrow();
});
it('requires retained reads of the returned workload before accepting discovery output', () => {
  const values = { binding_id: 'space', workload_kind: 'ecs', resource_arn: 'service-one', telemetry_arn: 'logs-one', reader_mode: 'managed' };
  const context = { ...task.request.inputs.l5_setup, capability: 'investigation' as const, discovery: { version: 1 }, evidence: [
    { id: 'repository', kind: 'repository' }, { id: 'selected', kind: 'investigation_target', value: values },
  ] };
  const selected = { ...task, request: { inputs: { l5_setup: context } } };
  const output = { ...document, capability: 'investigation', values, sources: Object.fromEntries(Object.keys(values).map(k => [k, 'selected'])) };
  const parse = (discovery_reads: SetupTask['discovery_reads']) => parseSetupDocument(output, { ...selected, discovery_reads }, Object.keys(values));
  expect(() => parse(undefined)).toThrow();
  expect(() => parse([{ kind: 'repository_file' }, { kind: 'deployment', target_id: 'other' }, { kind: 'alarms', target_id: 'other' }])).toThrow();
  expect(parse([{ kind: 'repository_file' }, { kind: 'deployment', target_id: 'selected' }, { kind: 'alarms', target_id: 'selected' }])).toEqual(output);
});
it('reads the ordinary host report envelope through the authenticated artifact route and verifies bytes', async () => {
  vi.stubGlobal('crypto', webcrypto);
  const bytes = new TextEncoder().encode(JSON.stringify({ summary: 'Setup populated', documents: [
    { name: 'setup-autofill.json', media_type: 'application/json', content: JSON.stringify(document) },
  ] }));
  const digest = Buffer.from(await webcrypto.subtle.digest('SHA-256', bytes)).toString('hex');
  const fetcher = vi.fn().mockImplementation(async () => new Response(bytes, { headers: { 'Content-Type': 'application/json', 'X-Adp-Content-Sha256': digest } }));
  vi.stubGlobal('fetch', fetcher);
  expect(await downloadSetupDocument(task, snapshot, ['branch'], new AbortController().signal)).toEqual(document);
  expect(fetcher).toHaveBeenCalledWith(expect.stringContaining(`/v1/tasks/${task.task_id}/artifacts/`), expect.objectContaining({
    headers: { Authorization: 'Bearer fixture-token' }, redirect: 'error', cache: 'no-store',
  }));
  fetcher.mockImplementationOnce(async () => new Response(bytes, { headers: { 'Content-Type': 'application/json', 'X-Adp-Content-Sha256': '0'.repeat(64) } }));
  await expect(downloadSetupDocument(task, snapshot, ['branch'], new AbortController().signal)).rejects.toThrow('integrity check');
});
it('rejects oversized artifacts while streaming', async () => {
  vi.stubGlobal('crypto', webcrypto);
  vi.stubGlobal('fetch', async () => new Response(new Uint8Array(1048577), { headers: { 'Content-Type': 'application/json' } }));
  await expect(downloadSetupDocument(task, snapshot, ['branch'], new AbortController().signal)).rejects.toThrow('artifact limit');
});
