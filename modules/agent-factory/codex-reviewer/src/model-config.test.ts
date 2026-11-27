import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Codex } from '@openai/codex-sdk';
import { meteredModelConfig } from './model-config.js';
import { runResumableTurn } from './turn.js';
import { runDeveloperStream } from './developer-stream.js';

// Exercise the real pinned CLI and both hosts. An accepted stream can incur a
// provider charge even when it ends without usage. It must produce one request.
for (const host of ['reviewer', 'developer'] as const) {
  test(`${host} does not replay an accepted stream without final usage`, { timeout: 30000 }, async () => {
    const directory = await mkdtemp(join(tmpdir(), 'metered-stream-'));
    let requests = 0;
    const server = createServer((request, response) => {
      request.resume();
      request.on('end', () => {
        requests++;
        response.writeHead(200, { 'Content-Type': 'text/event-stream' });
        response.end('event: response.created\ndata: {"type":"response.created","response":{"id":"resp_fixture","status":"in_progress"}}\n\n');
      });
    });
    try {
      await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
      const address = server.address();
      assert.ok(address && typeof address !== 'string');
      const thread = new Codex({
        apiKey: 'loopback-fixture',
        env: { PATH: process.env.PATH ?? '', CODEX_HOME: directory },
        config: meteredModelConfig('Use no tools.', `http://127.0.0.1:${address.port}/v1`),
      }).startThread({ workingDirectory: directory, skipGitRepoCheck: true, model: 'gpt-5-codex',
        approvalPolicy: 'never', sandboxMode: 'read-only', webSearchMode: 'disabled' });
      const options = { signal: AbortSignal.timeout(20000) };
      await assert.rejects(host === 'reviewer'
        ? runResumableTurn(thread, 'Return done.', options, async () => assert.fail('no host replay'))
        : runDeveloperStream(thread, 'Return done.', options, {
          explanation() {}, activity() {}, session() {}, async finish() {}, async fail() {},
        }), /stream disconnected|response.completed/);
      assert.equal(requests, 1);
    } finally {
      server.closeAllConnections();
      await new Promise<void>(resolve => server.close(() => resolve()));
      // SDK teardown kills the CLI without awaiting exit; plugin writes can race rm.
      await rm(directory, { recursive: true, force: true, maxRetries: 3, retryDelay: 100 });
    }
  });
}
