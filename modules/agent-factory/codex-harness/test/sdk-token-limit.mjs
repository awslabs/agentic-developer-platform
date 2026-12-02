/** Real pinned SDK + shared session/proxy/MCP; local receipts, no model calls. */
import assert from 'node:assert/strict';
import { z } from 'zod';
import { snapshotPersona } from '../dist/persona.js';
import { HARNESS_CONTRACT_REVISION } from '../dist/admission.js';
import { runAdmittedSession } from '../dist/session.js';

for (const mode of ['recover', 'exhausted', 'budget', 'revoked', 'cancelled', 'unknown']) {
  const controller = new AbortController();
  const limits = { maxTurns: mode === 'budget' ? 2 : 6, maxContextBytes: 60000, maxDurationMs: 20000 };
  const snapshot = snapshotPersona(JSON.stringify({ schemaVersion: 1, key: 'gpt-fixture', revision: '1', displayName: 'Fixture',
    instructions: 'Continue the admitted work using confirmed evidence.', skills: [],
    requiredCapabilities: ['repository.read'], optionalCapabilities: [], surfaces: ['task-api'],
    completionPolicy: 'report', effort: 'medium', limits }), new Map());
  const capabilities = ['repository.read'];
  const layers = Object.fromEntries(['tenant', 'principal', 'run', 'surface', 'runtime'].map(key => [key, capabilities]));
  const input = { runId: 'fixture-run', snapshot, policy: {
    personaKey: 'gpt-fixture', personaDigest: snapshot.digest, compatibilityClass: 'codex-sdk', harnessRevision: HARNESS_CONTRACT_REVISION,
    canonicalModel: 'gpt-5-codex', allowedEfforts: ['medium'], capabilityLayers: layers, limits, deadlineMs: Date.now() + 30000 },
    source: { kind: 'task-api', taskId: 'tsk_fixture', generation: 1 },
    repository: { provider: 'github', repositoryId: 'fixture/repository', sourceRevision: 'a'.repeat(40) },
    prompt: 'Original requirement: retain the existing repair and read its checkpoint.',
    maxOutputTokens: 100, maxResponseBytes: 8192, signal: controller.signal };
  const requests = [], effects = [], progress = [];
  let revoked = false;
  const host = {
    async assertCurrent(signal) { signal.throwIfAborted(); if (revoked) throw new Error('fixture revoked'); },
    async progress(event) { progress.push(event); },
    toolBroker: { maxCalls: 2, repositoryCapabilities: capabilities,
      definitions: [{ name: 'read_checkpoint', description: 'Read retained work.', capability: 'repository.read',
        input: z.object({ step: z.number().int() }), readOnly: true }],
      async execute(name, args) {
        effects.push(args.step);
        assert.equal(effects.filter(step => step === args.step).length, 1, 'Confirmed effect replayed');
        return { status: 'confirmed', content: `retained-checkpoint-${args.step}`, isError: false };
      } },
    async model(body) {
      requests.push(body);
      const n = requests.length;
      assert.ok(n <= limits.maxTurns);
      if (n >= 3) {
        const history = JSON.stringify(body.input);
        assert.ok(history.includes('Original requirement'), 'Original task was lost');
        assert.ok(history.includes('retained-checkpoint-1'), 'Confirmed tool receipt was lost');
        assert.ok(history.includes('partial output and tool calls were discarded'), 'Continuation omitted its known cause');
      }
      if (n === 2 || (mode === 'exhausted' && n > 2)) {
        if (mode === 'unknown') throw new Error('unknown provider outcome');
        if (mode === 'revoked') revoked = true;
        if (mode === 'cancelled') controller.abort(new Error('fixture cancelled'));
        return { operationStatus: 'confirmed', response: { id: `limit-${n}`, status: 'incomplete', output: [],
          incomplete_details: { reason: 'max_output_tokens' }, usage: { input_tokens: 100, output_tokens: 100 } } };
      }
      const item = n === 1 || n === 3
        ? { id: `call-item-${n}`, type: 'function_call', call_id: `call-${n}`, name: 'read_checkpoint', namespace: 'mcp__adp',
          arguments: JSON.stringify({ step: n }), status: 'completed' }
        : { id: 'final-item', type: 'message', role: 'assistant', status: 'completed',
          content: [{ type: 'output_text', text: 'Existing repair continued.', annotations: [] }] };
      return { operationStatus: 'confirmed', response: { id: `response-${n}`, status: 'completed', output: [item],
        usage: { input_tokens: 100, output_tokens: 10 } } };
    },
  };
  if (mode === 'recover') {
    const result = await runAdmittedSession(input, host);
    assert.equal(result.response, 'Existing repair continued.');
    assert.equal(requests.length, 4);
    assert.deepEqual(effects, [1, 3]);
    assert.equal(progress.filter(event => event.type === 'turn.started').length, 2);
  } else {
    await assert.rejects(runAdmittedSession(input, host));
    assert.equal(requests.length, mode === 'exhausted' ? 4 : 2, 'Unauthorized continuation or provider replay');
    assert.deepEqual(effects, [1]);
  }
}
console.log('Pinned SDK token limit: retained evidence, bounded same-thread continuation, no repeated tools, and native stop cases passed.');
