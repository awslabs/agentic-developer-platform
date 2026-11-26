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

test('real Claude SDK investigates, previews, requests recovery and reports the observed result', { timeout: 45000 }, async () => {
  const initial = start();
  initial.limits.max_turns = 4;
  const bridge = new HostBridge(initial, () => {});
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
