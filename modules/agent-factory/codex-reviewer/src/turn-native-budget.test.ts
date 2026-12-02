import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Codex } from '@openai/codex-sdk';
import { runResumableTurn } from './turn.js';

// Exercise the pinned SDK/CLI's actual HTTP errors and native retry defaults.
// Every model request goes to this loopback fixture; no provider credentials.
test('native 503 retries exhaust before one bounded resume of the retained reviewer', { timeout: 60000 }, async () => {
  const directory = await mkdtemp(join(tmpdir(), 'reviewer-budget-http-'));
  let requests = 0, waits = 0, available = false;
  const threadIds: string[] = [];
  const server = createServer((request, response) => {
    request.resume();
    request.on('end', () => {
      requests++;
      if (!available) {
        response.writeHead(503, { 'Content-Type': 'application/json' });
        response.end(JSON.stringify({ error: 'budget_check_unavailable', message: 'Budget check temporarily unavailable' }));
        return;
      }
      const item = { type: 'message', id: 'msg_fixture', role: 'assistant', content: [{ type: 'output_text', text: 'verified fixture' }] };
      response.writeHead(200, { 'Content-Type': 'text/event-stream' });
      for (const [type, data] of [
        ['response.created', { response: { id: 'resp_fixture', status: 'in_progress' } }],
        ['response.output_item.done', { output_index: 0, item }],
        ['response.completed', { response: { id: 'resp_fixture', status: 'completed', output: [item], usage: { input_tokens: 10, output_tokens: 1, total_tokens: 11 } } }],
      ] as const) response.write(`event: ${type}\ndata: ${JSON.stringify({ type, ...data })}\n\n`);
      response.end();
    });
  });
  try {
    await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
    const address = server.address();
    assert.ok(address && typeof address !== 'string');
    const client = new Codex({
      env: { PATH: process.env.PATH ?? '', CODEX_HOME: directory },
      config: { model_provider: 'fixture', model_providers: { fixture: {
        name: 'fixture', base_url: `http://127.0.0.1:${address.port}/v1`, wire_api: 'responses',
      } } },
    });
    const thread = client.startThread({ workingDirectory: directory, skipGitRepoCheck: true,
      model: 'gpt-5-codex', approvalPolicy: 'never', sandboxMode: 'read-only', webSearchMode: 'disabled' });
    const result = await runResumableTurn(thread, 'Return the fixture result without using tools.',
      { signal: AbortSignal.timeout(50000) }, async ms => {
        assert.equal(ms, 2000);
        assert.ok(requests > 1, 'native client must retry HTTP 503 before wrapper recovery');
        waits++;
        available = true;
      }, undefined, event => {
        if (event.type === 'thread.started') threadIds.push(event.thread_id);
      });
    assert.equal(result.finalResponse, 'verified fixture');
    assert.equal(waits, 1);
    assert.equal(threadIds.length, 2, 'native exhaustion must resume the existing thread');
    assert.equal(new Set(threadIds).size, 1);
    assert.equal(thread.id, threadIds[0]);
  } finally {
    server.closeAllConnections();
    await new Promise<void>(resolve => server.close(() => resolve()));
    await rm(directory, { recursive: true, force: true });
  }
});
