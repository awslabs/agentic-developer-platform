import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import test from 'node:test';
import { HostBridge } from '../src/protocol.mjs';
import { runSupervisor, supervisorTools } from '../dist/supervisor-driver.mjs';

const node = randomUUID();
function start(grants = ['inspect', 'preview', 'recover', 'steer']) {
  return { task_id: 'tsk_' + randomUUID(), instructions: 'Inspect the blocked node and request permitted engine recovery.',
    inputs: { supervisor_check_id: randomUUID(), flow: { flow_id: randomUUID(), nodes: [{ node_id: node, state: 'failed', attempt: 1 }] } },
    tool_grants: grants.map(name => 'flow_supervisor.' + name), limits: { max_turns: 6, max_output_tokens_per_turn: 2000 } };
}

test('supervisor exposes only granted flow tools and a report tool', () => {
  const bridge = new HostBridge(start(['inspect']), () => {});
  assert.deepEqual(supervisorTools(bridge).map(tool => tool.name), ['inspect', 'submit_report']);
});

test('repeated and unknown recovery requests are never dispatched twice', async () => {
  const bridge = new HostBridge(start(), () => {});
  let calls = 0;
  bridge.tool = async () => { calls++; throw new Error('unknown outcome'); };
  const recover = supervisorTools(bridge).find(tool => tool.name === 'recover');
  const payload = { node_id: node, preview_id: randomUUID(), reason: 'Settled worker failure' };
  await assert.rejects(recover.execute(payload), /unknown/);
  await assert.rejects(recover.execute(payload), /unknown/);
  assert.equal(calls, 1);
  await assert.rejects(recover.execute({ ...payload, budget_override: 100 }), /unrecognized/i);
  assert.equal(calls, 1);
});

test('parallel SDK inspections are serialized through the single-operation host', async () => {
  const bridge = new HostBridge(start(), () => {});
  let active = 0;
  const observed = [];
  bridge.tool = async (_name, payload) => {
    active++;
    assert.equal(active, 1);
    await new Promise(resolve => setTimeout(resolve, 5));
    observed.push(payload.kind);
    active--;
    return { operation_status: 'confirmed', result: { status: 'observed' } };
  };
  const inspect = supervisorTools(bridge).find(tool => tool.name === 'inspect');
  await Promise.all([inspect.execute({ kind: 'flow' }), inspect.execute({ kind: 'node', node_id: node })]);
  assert.deepEqual(observed, ['flow', 'node']);
});

test('opted-in release Task inspection and advisory steering use the existing host tool', async () => {
  const bridge = new HostBridge(start(), () => {});
  const calls = [];
  bridge.tool = async (name, payload) => {
    calls.push([name, payload]);
    return { operation_status: 'confirmed', result: { status: name.endsWith('inspect') ? 'observed' : 'queued' } };
  };
  const tools = supervisorTools(bridge);
  const release_task_id = 'tsk_' + randomUUID();
  await tools.find(entry => entry.name === 'inspect').execute({ kind: 'release_tasks', node_id: node });
  await tools.find(entry => entry.name === 'inspect').execute({ kind: 'release_task', node_id: node, release_task_id });
  await tools.find(entry => entry.name === 'steer').execute({ node_id: node, release_task_id, run_id: randomUUID(), expected_attempt: 1,
    reason: 'Failed test', instruction: 'Repair the test and rerun critical suites', context: 'Provider log' });
  assert.deepEqual(calls.map(([name]) => name), ['flow_supervisor.inspect', 'flow_supervisor.inspect', 'flow_supervisor.steer']);
  assert.equal(calls[2][1].release_task_id, release_task_id);
  await assert.rejects(tools.find(entry => entry.name === 'steer').execute({ ...calls[2][1], deploy_anyway: true }), /unrecognized/i);
});

for (const name of ['steer', 'recover']) {
  test(`${name} retries a known rollback only after fresh successful inspection`, async () => {
    const bridge = new HostBridge(start(), () => {});
    let mutations = 0, observed = false;
    bridge.tool = async operation => {
      if (operation.endsWith('.inspect')) return { operation_status: 'confirmed', result: { status: observed ? 'observed' : 'unavailable' } };
      mutations++;
      return mutations === 1 ? { operation_status: 'rejected', error_code: 'supervisor_engine_busy',
        result: { status: 'refused', retry_after_inspection: true } }
        : { operation_status: 'confirmed', result: { status: 'requested' } };
    };
    const definitions = supervisorTools(bridge);
    const mutation = definitions.find(tool => tool.name === name);
    const inspect = definitions.find(tool => tool.name === 'inspect');
    const payload = name === 'steer' ? { node_id: node, run_id: 'run', expected_attempt: 1, reason: 'Keep scope small', instruction: 'Use the README', context: 'Record advice' }
      : { node_id: node, preview_id: randomUUID(), reason: 'Request permitted recovery' };
    assert.equal((await mutation.execute(payload)).isError, true);
    await mutation.execute(payload);
    assert.equal(mutations, 1);
    await inspect.execute({ kind: 'flow' });
    await mutation.execute(payload);
    assert.equal(mutations, 1, 'Unavailable inspection does not permit retry');
    observed = true;
    await inspect.execute({ kind: 'flow' });
    assert.equal((await mutation.execute(payload)).isError, false);
    await mutation.execute(payload);
    assert.equal(mutations, 2, 'Successful request remains idempotent');
  });
}

test('fresh inspection never replays unknown mutations or other conflicts', async () => {
  for (const refusal of [{ operation_status: 'unknown' }, { operation_status: 'rejected', error_code: 'supervisor_conflict' }]) {
    const bridge = new HostBridge(start(), () => {});
    let calls = 0;
    bridge.tool = async name => name.endsWith('.inspect') ? { operation_status: 'confirmed', result: { status: 'observed' } }
      : (calls++, refusal);
    const definitions = supervisorTools(bridge);
    const recover = definitions.find(tool => tool.name === 'recover');
    const payload = { node_id: node, preview_id: randomUUID(), reason: 'Existing policy only' };
    await recover.execute(payload);
    await definitions.find(tool => tool.name === 'inspect').execute({ kind: 'flow' });
    await recover.execute(payload);
    assert.equal(calls, 1);
  }
});

test('real Claude SDK continues from conflicts to inspection, guidance and report', { timeout: 45000 }, async () => {
  const initial = start();
  const bridge = new HostBridge(initial, () => {});
  let inspections = 0, steering = 0;
  bridge.tool = async name => {
    const busy = { operation_status: 'rejected', error_code: 'supervisor_engine_busy', result: { status: 'refused', retry_after_inspection: true } };
    if (name.endsWith('.inspect')) return ++inspections === 1 ? busy : { operation_status: 'confirmed', result: { status: 'observed' } };
    return ++steering === 1 ? busy : { operation_status: 'confirmed', result: { status: 'queued' } };
  };
  const guidance = { node_id: node, run_id: 'run', expected_attempt: 1, reason: 'Avoid scope drift', instruction: 'Use the README', context: 'Record guidance' };
  const steps = [['inspect', { kind: 'flow' }], ['inspect', { kind: 'flow' }], ['steer', guidance],
    ['inspect', { kind: 'flow' }], ['steer', guidance], ['submit_report', { summary: 'Guidance queued after fresh inspection.', uncertainties: ['Delivery unverified'] }]];
  let calls = 0;
  bridge.model = async () => {
    const [name, input] = steps[calls++];
    return { turn_id: randomUUID(), content: [{ type: 'tool_use', id: 'toolu_conflict' + calls, name: 'mcp__supervisor__' + name, input }],
      stop_reason: 'tool_use', usage: { input_tokens: 100, output_tokens: 50 } };
  };
  const report = await runSupervisor(initial, bridge);
  assert.equal(calls, 6);
  assert.equal(inspections, 3);
  assert.equal(steering, 2);
  assert.match(report.summary, /queued/);
  assert.deepEqual(report.uncertainties, ['Delivery unverified']);
});

test('real Claude SDK investigates, previews, requests recovery and reports the observed result', { timeout: 45000 }, async () => {
  const initial = start();
  initial.limits.max_turns = 4;
  const frames = [];
  const bridge = new HostBridge(initial, frame => frames.push(frame));
  const preview = randomUUID();
  const operations = [];
  bridge.tool = async (name, payload) => {
    operations.push([name, payload]);
    return { operation_status: 'confirmed', result: name.endsWith('.preview') ? { status: 'preview', preview_id: preview }
      : name.endsWith('.recover') ? { status: 'requested', message: 'Engine recovery requested; completion unverified' }
        : { status: 'observed', node_state: 'failed' } };
  };
  let calls = 0;
  const steps = [
    ['inspect', { kind: 'node', node_id: node }], ['preview', { node_id: node }],
    ['recover', { node_id: node, preview_id: preview, reason: 'Retry only within the existing engine allowance' }],
    ['submit_report', { summary: 'Engine recovery requested; delivery remains unverified.', uncertainties: ['Awaiting next engine observation'] }],
  ];
  bridge.model = async request => {
    assert.ok(request.tools.every(tool => tool.name.startsWith('mcp__supervisor__')));
    assert.ok(!['tool', 'any'].includes(request.tool_choice?.type), 'Opus 5.5 rejects forced tools, including final report turns');
    const [name, input] = steps[calls++];
    return { turn_id: randomUUID(), operation_status: 'confirmed', content: [{ type: 'tool_use', id: 'toolu_supervisor' + calls,
      name: 'mcp__supervisor__' + name, input }], stop_reason: 'tool_use', usage: { input_tokens: 100, output_tokens: 50 } };
  };
  const result = await runSupervisor(initial, bridge);
  assert.equal(calls, 4);
  assert.deepEqual(operations.map(([name]) => name), ['flow_supervisor.inspect', 'flow_supervisor.preview', 'flow_supervisor.recover']);
  assert.match(result.summary, /unverified/);
  assert.deepEqual(result.recommendations, []);
  const progress = frames.filter(frame => frame.type === 'progress');
  assert.deepEqual(progress.map(frame => frame.stage), ['evidence_inventory', 'synthesis']);
  assert.equal(new Set(progress.map(frame => frame.message)).size, 2);
});

test('SDK tool list denies implementation and approval requests', async () => {
  const initial = start();
  const bridge = new HostBridge(initial, () => {});
  let options;
  const sdkQuery = args => {
    options = args.options;
    return { close() {}, async *[Symbol.asyncIterator]() {
      bridge.report = { summary: 'Nothing to change', findings: [], recommendations: [], uncertainties: [], evidence_refs: [] };
      yield { type: 'result', subtype: 'success' };
    } };
  };
  await runSupervisor(initial, bridge, { sdkQuery, proxyFactory: async () => ({ url: 'http://127.0.0.1', token: 'test', close: async () => {} }) });
  assert.deepEqual(options.tools, []);
  assert.deepEqual(options.settingSources, []);
  for (const name of ['Bash', 'Write', 'Edit', 'Task', 'mcp__supervisor__approve_gate', 'mcp__supervisor__merge']) {
    assert.equal((await options.canUseTool(name, {})).behavior, 'deny');
  }
  assert.equal(options.persistSession, false);
});
