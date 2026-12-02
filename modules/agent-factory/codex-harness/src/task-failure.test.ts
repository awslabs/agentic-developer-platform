/** Real packaged Task entrypoint and SDK, with fixture-only host receipts. */
import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import { createInterface } from 'node:readline';
import { randomUUID } from 'node:crypto';
import { taskToolName } from './task-adapter.js';

const cases = [
  { name: 'budget check refusal', fields: {}, code: 'process_failed', message: /before provider dispatch by the authorized budget check/ },
  { name: 'access refusal', fields: { error_code: 'model_access_denied', pre_provider_refusal: 'model_access_denied' },
    code: 'process_failed', message: /before provider dispatch by model access/ },
  { name: 'unknown outcome', fields: { operation_status: 'unknown' }, code: 'model_outcome_unknown', message: /outcome is unknown/ },
  { name: 'unmarked refusal', fields: { pre_provider_refusal: null } },
  { name: 'mismatched refusal', fields: { error_code: 'model_access_denied' } },
  { name: 'refusal with usage', fields: { usage: { input_tokens: 1, output_tokens: 0 } } },
  { name: 'refusal with Responses content', fields: { responses_response: { status: 'completed' } } },
  { name: 'unrecognized refusal', fields: { pre_provider_refusal: 'private diagnostic' } },
  { name: 'confirmed mismatch', fields: { operation_status: 'confirmed' } },
];

for (const scenario of cases) test(`Task retains ${scenario.name} without replay or raw diagnostics`, { timeout: 30000 }, async t => {
  const start = JSON.parse(await readFile(new URL('../../../../docs/task-api/contracts/v1/fixtures/valid/process-codex-start-frame.json', import.meta.url), 'utf8'));
  delete start.$fixture;
  start.deadline_at = new Date(Date.now() + 25000).toISOString();
  start.harness.policy.deadlineMs = Date.parse(start.deadline_at);
  start.instructions = 'Assess the supplied fixture evidence.';
  start.inputs = {}; start.artifacts = [];
  const child = spawn(process.execPath, [new URL('./task-entry.mjs', import.meta.url).pathname, '--embedded'], {
    env: { ...process.env, ADP_TASK_NETWORK: 'host-mediated-sdk' }, stdio: ['pipe', 'pipe', 'pipe'],
  });
  t.after(() => child.kill('SIGKILL'));
  const frames: any[] = [];
  let stderr = '', calls = 0;
  child.stderr.on('data', chunk => { stderr += chunk; });
  const send = (type: string, fields: object) => child.stdin.write(JSON.stringify({
    protocol_version: 1, request_id: randomUUID(), task_id: start.task_id, type, ...fields,
  }) + '\n');
  const exited = new Promise<number | null>(resolve => child.on('exit', resolve));
  child.stdin.write(JSON.stringify(start) + '\n');
  for await (const line of createInterface({ input: child.stdout })) {
    const frame = JSON.parse(line); frames.push(frame);
    if (frame.type === 'control.request') send('control.result', { request_id: frame.request_id, current: true });
    if (frame.type === 'model.request') {
      calls++;
      send('model.result', { turn_id: frame.turn_id, operation_status: 'rejected', error_code: 'budget_exceeded',
        pre_provider_refusal: 'budget_exceeded', message: 'secret provider diagnostic', ...scenario.fields });
    }
  }
  assert.equal(await exited, 1, JSON.stringify(frames.at(-1)) + stderr);
  assert.equal(calls, 1, 'A failed host operation must not be automatically replayed.');
  assert.equal(frames.filter(frame => frame.type === 'result').length, 0);
  const failures = frames.filter(frame => frame.type === 'error');
  assert.equal(failures.length, 1);
  assert.equal(failures[0].code, scenario.code ?? 'process_failed');
  assert.doesNotMatch(failures[0].message, /secret|private|exceeded/);
  if (scenario.message) assert.match(failures[0].message, scenario.message);
  else assert.doesNotMatch(failures[0].message, /before provider dispatch|outcome is unknown/);
});

test('packaged Task preserves an unknown tool outcome after the real SDK rejects its history', { timeout: 30000 }, async t => {
  const start = JSON.parse(await readFile(new URL('../../../../docs/task-api/contracts/v1/fixtures/valid/process-codex-start-frame.json', import.meta.url), 'utf8'));
  delete start.$fixture;
  start.deadline_at = new Date(Date.now() + 25000).toISOString();
  start.harness.policy.deadlineMs = Date.parse(start.deadline_at);
  start.instructions = 'Read the supplied fixture artifact.';
  start.inputs = {}; start.artifacts = [];
  const permission = 'task_artifacts.read', name = taskToolName(permission);
  start.harness.tools = [{ permission, capability: 'artifacts.publish', definition: {
    type: 'function', name, description: 'Read the admitted fixture artifact.', strict: false,
    parameters: { type: 'object', properties: {}, additionalProperties: false },
  } }];
  const child = spawn(process.execPath, [new URL('./task-entry.mjs', import.meta.url).pathname, '--embedded'], {
    env: { ...process.env, ADP_TASK_NETWORK: 'host-mediated-sdk' }, stdio: ['pipe', 'pipe', 'pipe'],
  });
  t.after(() => child.kill('SIGKILL'));
  const frames: any[] = [];
  let stderr = '', modelCalls = 0, toolCalls = 0;
  child.stderr.on('data', chunk => { stderr += chunk; });
  const send = (type: string, fields: object) => child.stdin.write(JSON.stringify({
    protocol_version: 1, request_id: randomUUID(), task_id: start.task_id, type, ...fields,
  }) + '\n');
  const exited = new Promise<number | null>(resolve => child.on('exit', resolve));
  child.stdin.write(JSON.stringify(start) + '\n');
  for await (const line of createInterface({ input: child.stdout })) {
    const frame = JSON.parse(line); frames.push(frame);
    if (frame.type === 'control.request') send('control.result', { request_id: frame.request_id, current: true });
    if (frame.type === 'model.request') {
      modelCalls++;
      send('model.result', { turn_id: frame.turn_id, operation_status: 'confirmed', responses_response: {
        id: 'response_fixture', status: 'completed', output: [{ id: 'item_fixture', type: 'function_call',
          namespace: 'mcp__adp', name, call_id: 'call_fixture', arguments: '{}' }],
        usage: { input_tokens: 10, output_tokens: 10 },
      } });
    }
    if (frame.type === 'tool.request') {
      toolCalls++;
      assert.equal(frame.tool, permission);
      assert.equal(frame.model_call.call_id, 'call_fixture');
      send('tool.result', { request_id: frame.request_id, tool: permission, operation_status: 'unknown',
        message: 'private-provider-token-fixture' });
    }
  }
  assert.equal(await exited, 1, JSON.stringify(frames.at(-1)) + stderr);
  assert.equal(modelCalls, 1, 'Invalid tool history must be refused before another provider dispatch');
  assert.equal(toolCalls, 1, 'An unknown effect cannot be replayed');
  assert.equal(frames.filter(frame => ['result', 'completion.request'].includes(frame.type)).length, 0);
  const failures = frames.filter(frame => frame.type === 'error');
  assert.equal(failures.length, 1);
  assert.equal(failures[0].code, 'process_failed');
  assert.equal(failures[0].message, 'Codex Task tool outcome is unconfirmed; host reconciliation is required before retrying.');
  assert.doesNotMatch(JSON.stringify(frames) + stderr, /private-provider-token-fixture|request_contract_invalid/);
});
