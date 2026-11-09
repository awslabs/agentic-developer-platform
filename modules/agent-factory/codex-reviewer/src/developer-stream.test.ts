import test from 'node:test';
import assert from 'node:assert/strict';
import type { ThreadEvent } from '@openai/codex-sdk';
import { publishDeveloperEvent, runDeveloperStream, type DeveloperReporter } from './developer-stream.js';

function recorder() {
  const seen: string[] = [];
  const reporter: DeveloperReporter = {
    explanation: text => seen.push(`explanation:${text}`), activity: text => seen.push(`activity:${text}`),
    session: id => seen.push(`session:${id}`), async finish() {}, async fail() {},
  };
  return { seen, reporter };
}
const usage = { input_tokens: 10, output_tokens: 5, cached_input_tokens: 0, cache_write_input_tokens: 0, reasoning_output_tokens: 0 };

test('SDK activity is published before execution completes and private reasoning is omitted', async () => {
  const { seen, reporter } = recorder();
  async function* events(): AsyncGenerator<ThreadEvent> {
    yield { type: 'thread.started', thread_id: 'native-session' };
    yield { type: 'item.completed', item: { type: 'reasoning', id: 'private', text: 'PRIVATE REASONING' } };
    yield { type: 'item.completed', item: { type: 'agent_message', id: 'update', text: 'I found the failing parser and am fixing it.' } };
    yield { type: 'item.started', item: { type: 'command_execution', id: 'cmd', command: 'npm test', aggregated_output: '', status: 'in_progress' } };
    assert.ok(seen.some(text => text.includes('Running: npm test')), 'progress must reach sinks while the SDK is still executing');
    yield { type: 'item.completed', item: { type: 'command_execution', id: 'cmd', command: 'npm test', aggregated_output: 'secret output must not be published', status: 'completed', exit_code: 0 } };
    yield { type: 'item.completed', item: { type: 'agent_message', id: 'final', text: 'Tests passed; PR opened.' } };
    yield { type: 'turn.completed', usage };
  }
  const result = await runDeveloperStream({ id: 'native-session', runStreamed: async () => ({ events: events() }) }, 'task', {}, reporter);
  assert.equal(result.finalResponse, 'Tests passed; PR opened.');
  assert.ok(seen.includes('session:native-session'));
  assert.ok(seen.some(text => text.includes('Finished (exit 0): npm test')));
  assert.ok(!seen.join('\n').includes('PRIVATE REASONING'));
  assert.ok(!seen.join('\n').includes('secret output'));
});

test('failed SDK turns are never treated as a completed developer run', async () => {
  const { reporter } = recorder();
  await assert.rejects(runDeveloperStream({ id: null, runStreamed: async () => ({ events: (async function* () {
    yield { type: 'turn.failed', error: { message: 'model quota exceeded' } } as ThreadEvent;
  })() }) }, 'task', {}, reporter), /quota exceeded/);
});

test('tool errors remain visible without exposing raw tool output', () => {
  const { seen, reporter } = recorder();
  publishDeveloperEvent({ type: 'item.completed', item: { type: 'command_execution', id: 'bad', command: 'pytest', aggregated_output: 'private environment', status: 'failed', exit_code: 1 } }, reporter);
  assert.deepEqual(seen, ['activity:Finished (exit 1): pytest']);
});

test('operator cancellation never retries the Codex assignment', async () => {
  const { reporter } = recorder();
  const controller = new AbortController();
  let starts = 0;
  await assert.rejects(runDeveloperStream({ id: 'same-session', runStreamed: async () => {
    starts++;
    return { events: (async function* () {
      controller.abort();
      throw new Error('stream disconnected during operator abort');
    })() };
  } }, 'task', { signal: controller.signal }, reporter), /operator abort/);
  assert.equal(starts, 1);
});

test('shared progress receives partial messages, searches and plan updates with stable identities', () => {
  const { reporter } = recorder();
  const progress: unknown[] = [];
  reporter.progress = (text, detail) => progress.push({ text, ...detail });
  publishDeveloperEvent({ type: 'item.updated', item: { id: 'm', type: 'agent_message', text: 'Checking tests' } }, reporter);
  publishDeveloperEvent({ type: 'item.completed', item: { id: 'm', type: 'agent_message', text: 'Checking tests now.' } }, reporter);
  publishDeveloperEvent({ type: 'item.started', item: { id: 's', type: 'web_search', query: 'SDK docs' } }, reporter);
  publishDeveloperEvent({ type: 'item.completed', item: { id: 's', type: 'web_search', query: 'SDK docs' } }, reporter);
  publishDeveloperEvent({ type: 'item.updated', item: { id: 'p', type: 'todo_list', items: [{ text: 'Run tests', completed: true }] } }, reporter);
  assert.deepEqual(progress, [
    { text: 'Checking tests', id: 'm', category: 'message', state: 'running' },
    { text: 'Checking tests now.', id: 'm', category: 'message', state: 'completed' },
    { text: 'Searching the web: SDK docs', id: 's', category: 'tool', state: 'running' },
    { text: 'Searched the web: SDK docs', id: 's', category: 'tool', state: 'completed' },
    { text: '**1 of 1 tasks complete** (agent-reported)\n\n- ☑ Run tests', id: 'p', category: 'plan', state: 'running' },
  ]);
});

test('reused SDK item IDs in later turns cannot overwrite an earlier turn in the UI', async () => {
  const { scopedProgress } = await import('./developer-stream.js');
  const { reporter } = recorder();
  const ids: string[] = [];
  reporter.progress = (_text, detail) => ids.push(detail.id);
  const first = scopedProgress(reporter), second = scopedProgress(reporter);
  const event: ThreadEvent = { type: 'item.completed', item: { id: 'item_0', type: 'agent_message', text: 'Done' } };
  publishDeveloperEvent(event, first); publishDeveloperEvent(event, first); publishDeveloperEvent(event, second);
  assert.equal(ids[0], ids[1]); assert.notEqual(ids[0], ids[2]);
});

for (const terminalFailure of [false, true]) {
  test(`developer preserves native reconnects before ${terminalFailure ? 'terminal failure' : 'success'}`, async () => {
    const { reporter } = recorder();
    let starts = 0, notifications = 0;
    reporter.observeEvent = event => { if (event.type === 'error') notifications++; };
    const run = runDeveloperStream({ id: 'retained-thread', runStreamed: async () => {
      starts++;
      return { events: (async function* (): AsyncGenerator<ThreadEvent> {
        for (let retry = 1; retry <= 5; retry++) {
          yield { type: 'error', message: `Reconnecting... ${retry}/5 (stream disconnected before completion)` };
        }
        if (terminalFailure) yield { type: 'turn.failed', error: { message: 'stream disconnected before completion: retries exhausted' } };
        else yield { type: 'turn.completed', usage };
      })() };
    } }, 'task', {}, reporter);
    if (terminalFailure) await assert.rejects(run, /retries exhausted/);
    else assert.equal((await run).usage, usage);
    assert.equal(starts, terminalFailure ? 2 : 1);
    assert.equal(notifications, starts * 5);
  });
}

test('structured turns publish human plans, hide outcome JSON, and isolate scratch task lists', async () => {
  const { reporter, seen } = recorder();
  const progress: Array<{ text: string; plan_scope?: string }> = [];
  reporter.progress = (text, detail) => progress.push({ text, ...detail });
  const events = async function* (): AsyncGenerator<ThreadEvent> {
    yield { type: 'item.completed', item: { id: 'plan', type: 'agent_message', text: 'Keep conversations available after reconnecting.' } };
    yield { type: 'item.completed', item: { id: 'scratch', type: 'todo_list', items: [{ text: 'Read files', completed: true }] } };
    yield { type: 'item.updated', item: { id: 'outcome', type: 'agent_message', text: '{"outcome":' } };
    yield { type: 'item.completed', item: { id: 'outcome', type: 'agent_message', text: '{"outcome":"checkpoint"}' } };
    yield { type: 'turn.completed', usage: { input_tokens: 1, output_tokens: 1, cached_input_tokens: 0, cache_write_input_tokens: 0, reasoning_output_tokens: 0 } };
  };
  const result = await runDeveloperStream({ id: 'session', runStreamed: async () => ({ events: events() }) }, 'work', {}, reporter, () => {}, true);
  assert.equal(result.finalResponse, '{"outcome":"checkpoint"}');
  assert.equal(progress.length, 2);
  assert.match(progress[0]!.text, /Keep conversations/);
  assert.equal(progress[1]!.plan_scope, 'inspection');
  assert.ok(!JSON.stringify(progress).includes('checkpoint'));
  assert.deepEqual(seen, []);
});

test('SDK diagnostics remain in technical activity without replacing the human explanation', () => {
  const { reporter, seen } = recorder();
  publishDeveloperEvent({ type: 'item.completed', item: { id: 'warning', type: 'error', message: 'Model metadata unavailable' } }, reporter);
  assert.deepEqual(seen, ['activity:Agent reported: Model metadata unavailable']);
});

for (const eventType of ['item.updated', 'item.completed'] as const) {
  test(`structured whitespace loop stops on ${eventType}, closes its iterator and cannot earn completion`, async () => {
    const { reporter, seen } = recorder();
    let starts = 0, closed = false, continued = false;
    const events = async function* (): AsyncGenerator<ThreadEvent> {
      try {
        yield { type: eventType, item: { id: 'checkpoint', type: 'agent_message',
          text: '{"outcome":"checkpoint","summary":"PRIVATE CHECKPOINT","remainingWork":[]' + ' '.repeat(16_385) } };
        continued = true;
        yield { type: 'turn.completed', usage };
      } finally { closed = true; }
    };
    await assert.rejects(runDeveloperStream({ id: 'retained-session', runStreamed: async () => {
      starts++;
      return { events: events() };
    } }, 'work', {}, reporter, () => {}, true), /structured checkpoint exceeded/);
    assert.equal(starts, 1, 'malformed output must not be retried as a connection failure');
    assert.equal(closed, true, 'close the SDK iterator before handing failure to the controller');
    assert.equal(continued, false, 'do not wait for another model response or consume a later success');
    assert.ok(seen.some(text => text.includes('engine recovery')));
    assert.ok(!seen.join('\n').includes('PRIVATE CHECKPOINT'));
  });
}

test('large structured content and normal JSON formatting retain terminal verification', async () => {
  const { reporter, seen } = recorder();
  const text = JSON.stringify({ outcome: 'checkpoint', summary: 'x'.repeat(100_000),
    tasks: [], remainingWork: ['finish implementation'], pullRequestUrl: '' }, null, 2) + '\n';
  const result = await runDeveloperStream({ id: 'session', runStreamed: async () => ({ events: (async function* (): AsyncGenerator<ThreadEvent> {
    yield { type: 'item.completed', item: { id: 'checkpoint', type: 'agent_message', text } };
    yield { type: 'turn.completed', usage };
  })() }) }, 'work', {}, reporter, () => {}, true);
  assert.equal(result.finalResponse, text);
  assert.equal(result.usage, usage);
  assert.deepEqual(seen, []);
});

test('whitespace guard closes the pinned SDK child before engine recovery', { timeout: 5_000 }, async () => {
  const { Codex } = await import('@openai/codex-sdk');
  const { mkdtemp, writeFile, readFile, rm } = await import('node:fs/promises');
  const { tmpdir } = await import('node:os');
  const { join } = await import('node:path');
  const { setTimeout: pause } = await import('node:timers/promises');
  const directory = await mkdtemp(join(tmpdir(), 'adp-checkpoint-sdk-'));
  const executable = join(directory, 'fixture.cjs'), stopped = join(directory, 'stopped');
  try {
    await writeFile(executable, `#!/usr/bin/env node
const fs = require('node:fs');
process.on('SIGTERM', () => { fs.writeFileSync(${JSON.stringify(stopped)}, 'stopped'); process.exit(0); });
console.log(JSON.stringify({type:'thread.started',thread_id:'fixture-session'}));
console.log(JSON.stringify({type:'item.completed',item:{type:'agent_message',id:'bad',text:'{"outcome":"checkpoint"'+ ' '.repeat(16_385)}}));
setTimeout(() => process.exit(2), 2_000);
`, { mode: 0o700 });
    const thread = new Codex({ codexPathOverride: executable }).startThread();
    await assert.rejects(runDeveloperStream(thread, 'fixture only', {}, recorder().reporter, () => {}, true),
      /structured checkpoint exceeded/);
    let marker = '';
    for (let attempt = 0; attempt < 100 && !marker; attempt++) {
      marker = await readFile(stopped, 'utf8').catch(() => '');
      if (!marker) await pause(10);
    }
    assert.equal(marker, 'stopped', 'iterator closure must reach the real SDK child cleanup');
  } finally { await rm(directory, { recursive: true, force: true }); }
});
