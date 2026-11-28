import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { TaskControlAdapter, isControlCancellation } from './control.js';
import { loadFixture } from './fixtures.js';
import { type HostBridge, ModelRejectedError } from './investigator.js';
import { type StartFrame } from './protocol.js';
import { populateSetup, validateSetupDocument } from './setup.js';
const context = { schema_version: 'l5.setup-autofill.v1', context_id: 'context-one', capability: 'release_readiness',
  current_values: {}, evidence: [{ id: 'repository', kind: 'repository', value: { branch: 'main', head_revision: 'a'.repeat(40) } }] };
const document = { schema_version: context.schema_version, context_id: context.context_id, capability: context.capability,
  values: { branch: 'main', head_revision: 'a'.repeat(40) }, sources: { branch: 'repository', head_revision: 'repository' },
  notes: ['No deployment evidence or comparison base was supplied.'] };
function start(): StartFrame {
  return { ...loadFixture('valid', 'process-start-frame.json').body as unknown as StartFrame, inputs: { l5_setup: context } };
}
function host(): HostBridge {
  return { async progress() {}, async model() { return { status: 'confirmed', text: JSON.stringify(document) }; }, async askCaller() { return null; } };
}
test('JSON correction retains the original response and its opaque state', async () => {
  const bridge = host();
  const content = [{ type: 'thinking', thinking: '', signature: 'opaque-state' }, { type: 'text', text: 'incomplete JSON {' }];
  let calls = 0;
  bridge.model = async request => {
    calls++;
    if (calls === 1) return { status: 'confirmed', text: 'incomplete JSON {', content };
    assert.deepEqual(request.messages[1], { role: 'assistant', content });
    assert.ok(JSON.stringify(request.messages[2]).includes('valid JSON'));
    return { status: 'confirmed', text: JSON.stringify(document) };
  };
  const result = await populateSetup(start(), bridge, new TaskControlAdapter());
  assert.equal(calls, 2);
  assert.ok(!JSON.stringify(result.report).includes('opaque-state'));
});
test('incident agent chooses reads and uses their returned evidence in its next decision', async () => {
  const values = { binding_id: 'space', workload_kind: 'ecs', resource_arn: 'service-one', telemetry_arn: 'logs-one', reader_mode: 'managed' };
  const selected = { ...context, capability: 'investigation', discovery: { version: 1 }, evidence: [
    { id: 'repository', kind: 'repository', value: { head_revision: 'a'.repeat(40) } },
    { id: 'saved', kind: 'investigation_target', value: values },
  ] };
  const expected = { ...document, capability: 'investigation', values, sources: Object.fromEntries(Object.keys(values).map(k => [k, 'saved'])),
    notes: ['The deployed service has one running task. Its alarm lookup was denied; monitoring setup is still unverified.'] };
  const bridge = host(), queries: unknown[] = [], progress: string[] = [];
  let modelCalls = 0;
  bridge.progress = async message => { progress.push(message); };
  bridge.inspectSetup = async query => {
    queries.push(query);
    return { evidence: [{ id: `read:${queries.length}`, kind: query.kind === 'alarms' ? 'access_gap' : String(query.kind),
      value: query.kind === 'alarms' ? { provider_code: 'AccessDenied' } : { runningCount: 1 } }] };
  };
  bridge.model = async request => {
    modelCalls++;
    if (modelCalls === 1) return { status: 'confirmed', text: JSON.stringify({ inspect: [
      { kind: 'repository_file', path: 'infra/service.tf', offset: 0 }, { kind: 'deployment', target_id: 'saved' }, { kind: 'alarms', target_id: 'saved' },
    ] }) };
    assert.ok(JSON.stringify(request.messages).includes('AccessDenied'));
    assert.ok(JSON.stringify(request.messages).includes('runningCount'));
    return { status: 'confirmed', text: JSON.stringify(expected) };
  };
  const result = await populateSetup({ ...start(), tool_grants: ['l5_setup.inspect'], inputs: { l5_setup: selected } }, bridge, new TaskControlAdapter());
  assert.equal(queries.length, 3);
  assert.equal(result.turnsRequested, 2);
  assert.equal(selected.evidence.length, 2); // Original request remains immutable.
  assert.deepEqual(JSON.parse(result.report.documents![0]!.content), expected);
  assert.ok(progress.some(p => p.includes('infra/service.tf')));
  assert.ok(progress.some(p => p.includes('connected AWS account')));
});
test('discovery task cannot silently fall back to copying supplied fields without its tool', async () => {
  await assert.rejects(populateSetup({ ...start(), inputs: { l5_setup: { ...context, discovery: { version: 1 } } } }, host(), new TaskControlAdapter()), /inspection tool/);
});
test('inspection correction reaches the model but cannot count as a completed repository read', async () => {
  const values = { binding_id: 'space', workload_kind: 'ecs', resource_arn: 'service-one', telemetry_arn: 'logs-one', reader_mode: 'managed' };
  const selected = { ...context, capability: 'investigation', discovery: { version: 1 }, evidence: [
    ...context.evidence, { id: 'saved', kind: 'investigation_target', value: values },
  ] };
  const expected = { ...document, capability: 'investigation', values, sources: Object.fromEntries(Object.keys(values).map(key => [key, 'saved'])) };
  const bridge = host();
  let modelCalls = 0, reads = 0;
  bridge.inspectSetup = async query => {
    reads++;
    return query.path === '../secret' ? { evidence: [{ id: 'setup_inspection_validation', kind: 'setup_inspection_validation', value: {
      valid: false, reads_performed: false, changes_made: false,
    } }] } : { evidence: [{ id: `read:${reads}`, kind: String(query.kind), value: { content: 'deployment evidence' } }] };
  };
  bridge.model = async request => {
    modelCalls++;
    if (modelCalls === 1 || modelCalls === 3) {
      if (modelCalls === 3) assert.ok(JSON.stringify(request.messages).includes('setup_inspection_validation'));
      return { status: 'confirmed', text: JSON.stringify({ inspect: [
        ...(modelCalls === 1 ? [{ kind: 'deployment', target_id: 'saved' }, { kind: 'alarms', target_id: 'saved' }] : []),
        { kind: 'repository_file', path: modelCalls === 1 ? '../secret' : 'infra/main.tf' },
      ] }) };
    }
    // The first final proposal must be rejected: its attempted read was invalid.
    return { status: 'confirmed', text: JSON.stringify(expected) };
  };
  const result = await populateSetup({ ...start(), tool_grants: ['l5_setup.inspect'],
    limits: { ...start().limits!, max_turns: 6 }, inputs: { l5_setup: selected } }, bridge, new TaskControlAdapter());
  assert.equal(result.turnsRequested, 4);
  assert.equal(reads, 4);
  assert.deepEqual(JSON.parse(result.report.documents![0]!.content), expected);
});
test('setup emits progress and returns a normal report with typed values and missing evidence', async () => {
  const stages: string[] = [], bridge = host();
  bridge.progress = async (_, stage) => { stages.push(stage); };
  const result = await populateSetup(start(), bridge, new TaskControlAdapter());
  assert.equal(result.turnsRequested, 1);
  assert.deepEqual(stages, ['evidence_inventory', 'analysis', 'synthesis']);
  assert.deepEqual(JSON.parse(result.report.documents![0]!.content), document);
  assert.equal(result.report.documents![0]!.name, 'setup-autofill.json');
});
test('incident setup loads its AWS procedure and returns one evidenced workload without repository input', async () => {
  const values = { binding_id: 'space', workload_kind: 'ecs', resource_arn: 'service-one', telemetry_arn: 'logs-one', reader_mode: 'managed' };
  const selected = { ...context, capability: 'investigation', evidence: [{ id: 'saved_workload', kind: 'investigation_target', value: values }] };
  const expected = { ...document, capability: 'investigation', values, sources: Object.fromEntries(Object.keys(values).map(key => [key, 'saved_workload'])) };
  const bridge = host();
  bridge.model = async request => {
    assert.ok(request.system.includes('production-operations-autonomous-incident-response.html'));
    assert.ok(request.system.includes('Keep the existing Product’s agent space') || request.system.includes("Keep the existing Product's agent space"));
    assert.ok(!request.system.includes('# Release verification and migration'));
    return { status: 'confirmed', text: JSON.stringify(expected) };
  };
  const result = await populateSetup({ ...start(), inputs: { l5_setup: selected } }, bridge, new TaskControlAdapter());
  assert.deepEqual(JSON.parse(result.report.documents![0]!.content), expected);
  const other = { id: 'other', kind: 'investigation_target', value: { ...values, telemetry_arn: 'logs-two', resource_arn: 'service-two' } };
  assert.throws(() => validateSetupDocument({ ...expected, values: { ...values, telemetry_arn: 'logs-two' } }, { ...selected, evidence: [...selected.evidence, other] }));
  assert.throws(() => validateSetupDocument({ ...expected, values: { ...values, role_arn: 'invented-role' }, sources: { ...expected.sources, role_arn: 'saved_workload' } }, selected));
});
for (const [capability, guide, otherGuide] of [
  ['release_readiness', 'release-readiness.md', 'release-verification.md'],
  ['release_verification', 'release-verification.md', 'release-readiness.md'],
] as const) {
  test(`${capability} model receives the packaged AWS skill and only its capability procedure`, async () => {
    const selected = { ...context, capability };
    const expected = { ...document, capability };
    const bridge = host();
    let prompt = '';
    bridge.model = async request => {
      prompt = request.system;
      return { status: 'confirmed', text: JSON.stringify(expected) };
    };
    const result = await populateSetup({ ...start(), inputs: { l5_setup: selected } }, bridge, new TaskControlAdapter());
    // Compare the runtime-loaded package with canonical source, catching missing
    // or stale packaged references as well as cross-capability prompt routing.
    const canonical = (path: string) => readFileSync(new URL(`../skills/l5-service-devops-agent/${path}`, import.meta.url), 'utf8');
    assert.ok(prompt.includes(canonical('SKILL.md')));
    assert.ok(prompt.includes(canonical(`references/${guide}`)));
    assert.ok(!prompt.includes(canonical(`references/${otherGuide}`)));
    assert.deepEqual(JSON.parse(result.report.documents![0]!.content), expected);
    assert.equal(result.turnsRequested, 1);
  });
}
test('follow-up during synthesis is consumed by the same Task before completion', async () => {
  const control = new TaskControlAdapter(), bridge = host(), messages: unknown[][] = []; let sent = false;
  bridge.progress = async (_, stage) => {
    if (stage === 'synthesis' && !sent) { sent = true; control.admit({ kind: 'steering', text: 'Explain the missing base.', command_id: 'update' }); }
  };
  bridge.model = async request => { messages.push([...request.messages]); return { status: 'confirmed', text: JSON.stringify(document) }; };
  const result = await populateSetup(start(), bridge, control);
  assert.equal(result.turnsRequested, 2);
  assert.ok(JSON.stringify(messages[1]).includes('Explain the missing base.'));
  assert.deepEqual(control.consumedCommandIds(), ['update']);
});
test('cancellation during synthesis cannot publish successful values', async () => {
  const control = new TaskControlAdapter(), bridge = host();
  bridge.progress = async (_, stage) => { if (stage === 'synthesis') control.cancel(); };
  await assert.rejects(populateSetup(start(), bridge, control), isControlCancellation);
});
test('exhausted turns with pending input never return stale success', async () => {
  const control = new TaskControlAdapter(), bridge = host(); let i = 0;
  bridge.progress = async (_, stage) => { if (stage === 'synthesis') control.admit({ kind: 'steering', text: 'More context', command_id: `update-${i++}` }); };
  await assert.rejects(populateSetup(start(), bridge, control), /unfinished corrections or follow-up/);
});
test('failed correction does not fall back to a previously valid document', async () => {
  const control = new TaskControlAdapter(), bridge = host(); let i = 0;
  bridge.model = async () => {
    i++;
    if (i === 1) control.admit({ kind: 'steering', text: 'Change setup', command_id: 'update' });
    return { status: 'confirmed', text: i === 1 ? JSON.stringify(document) : '{}' };
  };
  await assert.rejects(populateSetup(start(), bridge, control), /typed, evidence-backed/);
});
test('wrong context, unexpected fields, invented sources and unsafe URLs are rejected', () => {
  for (const invalid of [
    { ...document, context_id: 'other' }, { ...document, capability: 'release_verification' },
    { ...document, values: { shell: 'deploy' }, sources: { shell: 'repository' } },
    { ...document, sources: { branch: 'invented', head_revision: 'repository' } },
    { ...document, values: { branch: 'x'.repeat(256) }, sources: { branch: 'repository' } },
    { ...document, ready: true },
    { ...document, values: { branch: 'unselected' }, sources: { branch: 'repository' } },
    { ...document, values: { head_revision: 'b'.repeat(40) }, sources: { head_revision: 'repository' } },
    { ...document, values: { base_revision: 'b'.repeat(40) }, sources: { base_revision: 'repository' } },
  ]) assert.throws(() => validateSetupDocument(invalid, context));
  const verification = { ...context, capability: 'release_verification' };
  for (const target_url of ['http://example.test', 'https://user:secret@example.test', 'https://example.test/#token'])
    assert.throws(() => validateSetupDocument({ ...document, capability: verification.capability, values: { target_url }, sources: { target_url: 'repository' } }, verification));
  assert.deepEqual(validateSetupDocument({ ...document, capability: verification.capability, values: {}, sources: {} }, verification).values, {});
});

test('version two discovery follows code past eight reads within the prepared limit', async () => {
  const values = { binding_id: 'space', workload_kind: 'lambda', resource_arn: 'function-one', telemetry_arn: 'logs-one', reader_mode: 'managed' };
  const selected = { ...context, capability: 'investigation', discovery: { version: 2, max_reads: 16 }, evidence: [
    { id: 'repository', kind: 'repository', value: { head_revision: 'a'.repeat(40) } },
    { id: 'saved', kind: 'investigation_target', value: values },
  ] };
  const output = { ...document, capability: 'investigation', values, sources: Object.fromEntries(Object.keys(values).map(k => [k, 'saved'])) };
  let calls = 0, reads = 0;
  const bridge = host();
  bridge.model = async () => {
    calls++;
    if (calls < 4) return { status: 'confirmed', text: JSON.stringify({ inspect: [0, 1, 2].map(i => ({ kind: 'repository_file', path: `infra/module-${calls}-${i}.tf` })), working_notes: 'Follow the deployment variables.' }) };
    if (calls === 4) return { status: 'confirmed', text: JSON.stringify({ inspect: ['deployment', 'alarms', 'reader'].map(kind => ({ kind, target_id: 'saved' })) }) };
    return { status: 'confirmed', text: JSON.stringify(output) };
  };
  bridge.inspectSetup = async query => ({ evidence: [{ id: `read:${++reads}`, kind: String(query.kind), value: { exists: true } }] });
  const result = await populateSetup({ ...start(), tool_grants: ['l5_setup.inspect'], inputs: { l5_setup: selected }, limits: { max_turns: 8 } }, bridge, new TaskControlAdapter());
  assert.equal(reads, 12);
  assert.equal(result.turnsRequested, 5);
});

for (const execute of [false, true]) test(`new incident setup advertises and follows its ${execute ? 'execution' : 'autofill'} contract`, async () => {
  const values = { binding_id: 'space', workload_kind: 'ecs', resource_arn: 'service-one', telemetry_arn: 'logs-one', reader_mode: 'managed' };
  const selected = { ...context, capability: 'investigation', discovery: { version: 2, max_reads: 16 }, evidence: [
    { id: 'repository', kind: 'repository', value: { head_revision: 'a'.repeat(40) } },
    { id: 'saved', kind: 'investigation_target', value: values },
  ], ...(execute ? { execution: { mode: 'configure_and_test', expires_at: new Date(Date.now() + 3600000).toISOString() } } : {}) };
  const output = { ...document, capability: 'investigation', values: { ...values, alarm_arns: ['alarm-one'] },
    sources: { ...Object.fromEntries(Object.keys(values).map(k => [k, 'saved'])), alarm_arns: 'observed-alarms' }, notes: [] };
  const bridge = host(), actions: unknown[] = [];
  let calls = 0, reads = 0;
  const procedure = readFileSync(new URL('../skills/l5-service-devops-agent/references/task-setup.md', import.meta.url), 'utf8');
  bridge.model = async request => {
    const advertised = JSON.parse(request.system.split('Verified host capabilities for this Task: ')[1]!.split('\n')[0]!);
    assert.ok(request.system.length <= 16000, `The packaged procedures (${request.system.length} characters) must fit the 16000-character model frame bound`);
    assert.deepEqual(advertised, {
      inspection: { tool: 'l5_setup.inspect', invocation: 'inspect_response' },
      execution: execute ? { tool: 'l5_setup.execute', mode: 'configure_and_test', invocation: 'host_after_validated_setup' } : null,
    });
    // A Markdown link is insufficient: the text-only model cannot open it.
    assert.equal(request.system.includes(procedure), execute);
    calls++;
    if (calls === 1) return { status: 'confirmed', text: JSON.stringify({ inspect: [
      { kind: 'repository_file', path: 'infra/service.tf' }, { kind: 'deployment', target_id: 'saved' }, { kind: 'alarms', target_id: 'saved' },
    ] }) };
    if (calls === 2) return { status: 'confirmed', text: JSON.stringify({ inspect: [{ kind: 'reader', target_id: 'saved' }] }) };
    assert.equal(calls, 3, 'The host executor must not need another model invocation');
    assert.equal(reads, 4);
    return { status: 'confirmed', text: JSON.stringify(output) };
  };
  bridge.inspectSetup = async query => {
    reads++;
    return { evidence: [{ id: query.kind === 'alarms' ? 'observed-alarms' : `read:${reads}`, kind: query.kind === 'alarms' ? 'workload_alarms' : String(query.kind),
      value: query.kind === 'alarms' ? { resource_arn: values.resource_arn, complete: true, alarms: [{ alarm_arn: 'alarm-one' }] } : { exists: true } }] };
  };
  bridge.executeSetup = async payload => {
    assert.ok(execute, 'Autofill must never invoke setup execution');
    actions.push(payload.action);
    if (payload.action === 'plan') assert.deepEqual(payload.document, output);
    return { evidence: [{ id: 'setup', kind: 'setup_execution', value: {
      phase: payload.action === 'status' ? 'discovering' : payload.action === 'plan' ? 'validating' : 'ready',
      ...(payload.action === 'advance' ? { run_id: 'accepted-run', finding_count: 0 } : {}),
    } }] };
  };
  // The handler and even an unused grant do not authorize execution without the
  // prepared mode. Conversely, admitted execution must be visible to the model.
  const result = await populateSetup({ ...start(), tool_grants: ['l5_setup.inspect', 'l5_setup.execute'], inputs: { l5_setup: selected } }, bridge, new TaskControlAdapter());
  assert.deepEqual(actions, execute ? ['status', 'plan', 'advance'] : []);
  assert.equal(result.turnsRequested, 3);
  assert.deepEqual(JSON.parse(result.report.documents![0]!.content), output);
  assert.equal(result.report.documents!.length, execute ? 2 : 1);
  if (execute) assert.equal(JSON.parse(result.report.documents![1]!.content).phase, 'ready');
});

for (const missing of ['grant', 'handler', 'mode']) test(`setup never advertises execution with an invalid ${missing}`, async () => {
  const bridge = host();
  bridge.model = async () => { throw new Error('No model request should be sent'); };
  if (missing !== 'handler') bridge.executeSetup = async () => { throw new Error('No execution should be attempted'); };
  await assert.rejects(populateSetup({ ...start(), tool_grants: missing === 'grant' ? [] : ['l5_setup.execute'], inputs: { l5_setup: {
    ...context, execution: { mode: missing === 'mode' ? 'unrecognized' : 'configure_and_test', expires_at: new Date(Date.now() + 3600000).toISOString() },
  } } }, bridge, new TaskControlAdapter()), /Setup execution was not admitted/);
});

test('provider refusal after discovery never hands off to the admitted executor', async () => {
  const bridge = host(), actions: unknown[] = [];
  let calls = 0, reads = 0;
  bridge.executeSetup = async payload => {
    actions.push(payload.action);
    return { evidence: [{ id: 'setup', kind: 'setup_execution', value: { phase: 'discovering' } }] };
  };
  bridge.inspectSetup = async () => ({ evidence: [{ id: `read:${++reads}`, kind: 'repository_tree', value: {} }] });
  bridge.model = async () => {
    calls++;
    if (calls <= 2) return { status: 'confirmed', text: JSON.stringify({ inspect: [0, 1, 2].map(i => ({ kind: 'repository_tree', path: '', offset: (calls - 1) * 3 + i })) }) };
    return { status: 'rejected', code: 'task_model_provider_refused', message: 'Provider refused the request' };
  };
  await assert.rejects(populateSetup({ ...start(), tool_grants: ['l5_setup.inspect', 'l5_setup.execute'], inputs: { l5_setup: {
    ...context, capability: 'investigation', discovery: { version: 2, max_reads: 32 },
    execution: { mode: 'configure_and_test', expires_at: new Date(Date.now() + 3600000).toISOString() },
  } } }, bridge, new TaskControlAdapter()), ModelRejectedError);
  assert.equal(calls, 3);
  assert.equal(reads, 6);
  assert.deepEqual(actions, ['status']);
});

test('a recovered setup resumes the saved stage without repeating discovery or model work', async () => {
  const bridge = host();
  bridge.model = async () => { throw new Error('Discovery must not restart'); };
  bridge.inspectSetup = async () => { throw new Error('Reads must not restart'); };
  const actions: unknown[] = [];
  bridge.executeSetup = async payload => {
    actions.push(payload.action);
    return { evidence: [{ id: 'setup', kind: 'setup_execution', value: payload.action === 'status'
      ? { phase: 'authorizing', plan: { document } }
      : { phase: 'ready', plan: { document }, run_id: 'accepted-run', finding_count: 0 } }] };
  };
  const result = await populateSetup({ ...start(), tool_grants: ['l5_setup.inspect', 'l5_setup.execute'], inputs: { l5_setup: {
    ...context, execution: { mode: 'configure_and_test', expires_at: new Date(Date.now() + 3600000).toISOString() },
    discovery: { version: 2, max_reads: 32 },
  } } }, bridge, new TaskControlAdapter());
  assert.deepEqual(actions, ['status', 'advance']);
  assert.equal(result.turnsRequested, 0);
  assert.equal(JSON.parse(result.report.documents![1]!.content).phase, 'ready');
});

test('recovery rechecks a saved error, while new instructions stop and settle the current plan', async () => {
  for (const update of [false, true]) {
    const bridge = host(), control = new TaskControlAdapter(), actions: unknown[] = [];
    bridge.model = async () => { throw new Error('Do not restart discovery'); };
    bridge.executeSetup = async payload => {
      actions.push(payload.action);
      const journal = payload.action === 'status' ? { phase: 'authorizing', plan: { document }, error: { code: 'temporary_prerequisite' } }
        : payload.action === 'stop' ? { phase: 'authorizing', stopped: true, error: { code: 'setup_instructions_changed_after_plan' } }
          : { phase: 'ready', run_id: 'run' };
      return { evidence: [{ id: 'setup', kind: 'setup_execution', value: journal }] };
    };
    if (update) control.admit({ kind: 'steering', text: 'Change the workload', command_id: 'update' });
    const result = await populateSetup({ ...start(), tool_grants: ['l5_setup.inspect', 'l5_setup.execute'], inputs: { l5_setup: {
      ...context, execution: { mode: 'configure_and_test', expires_at: new Date(Date.now() + 3600000).toISOString() }, discovery: { version: 2 },
    } } }, bridge, control);
    assert.deepEqual(actions, ['status', update ? 'stop' : 'advance']);
    assert.equal(result.turnsRequested, 0);
    assert.deepEqual(control.consumedCommandIds(), update ? ['update'] : []);
    assert.match(result.report.summary, update ? /needs attention/ : /ready/);
  }
});
