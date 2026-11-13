import assert from "node:assert/strict";
import test from "node:test";
import type { ThreadEvent } from "@openai/codex-sdk";
import { interruptedTransport, runResumableTurn } from "./turn.js";

const completed = { items: [], finalResponse: "verified", usage: {
  input_tokens: 1, output_tokens: 1, cached_input_tokens: 0, cache_write_input_tokens: 0, reasoning_output_tokens: 0,
} };

const budgetCheckUnavailable = 'unexpected status 503 Service Unavailable: '
  + JSON.stringify({ error: 'budget_check_unavailable', details: { reason: 'Accepted policy budget is unavailable or has unresolved usage' } })
  + ', url: http://127.0.0.1:9090/openai/v1/responses, request id: fixture-request';

test('a temporary budget check failure resumes the same reviewer once with its original deadline', async () => {
  const options = { signal: new AbortController().signal, outputSchema: { type: 'object' } };
  let calls = 0, waits = 0;
  const result = await runResumableTurn({ id: 'retained-review', run: async (prompt, actual) => {
    assert.equal(actual, options);
    if (++calls === 1) throw new Error(budgetCheckUnavailable);
    assert.match(String(prompt), /Preserve completed work/);
    return completed;
  } }, 'review', options, async ms => { assert.equal(ms, 2000); waits++; });
  assert.equal(result, completed);
  assert.equal(calls, 2);
  assert.equal(waits, 1);
});

test('a persistent budget check outage has a bounded retry and preserves the failure', async () => {
  let calls = 0;
  await assert.rejects(runResumableTurn({ id: 'retained-review', run: async () => {
    calls++; throw new Error(budgetCheckUnavailable);
  } }, 'review', {}, async () => {}), /budget_check_unavailable/);
  assert.equal(calls, 2);
});

test('budget exhaustion, policy refusals, malformed responses and unrelated 503s are not budget-check retries', async () => {
  for (const message of [
    budgetCheckUnavailable.replace('status 503', 'status 402'),
    budgetCheckUnavailable.replace('budget_check_unavailable', 'policy_expired'),
    budgetCheckUnavailable.replace('budget_check_unavailable', 'budget_exceeded'),
    'unexpected status 503 Service Unavailable: invalid JSON budget_check_unavailable',
    'unexpected status 503 Service Unavailable: {"error":"provider_unavailable"}',
    'The document says: ' + budgetCheckUnavailable,
  ]) {
    let calls = 0;
    await assert.rejects(runResumableTurn({ id: 'retained-review', run: async () => {
      calls++; throw new Error(message);
    } }, 'review', {}, async () => assert.fail('must not retry')));
    assert.equal(calls, 1);
  }
});

test('budget-check retry cannot start another thread or continue after cancellation during backoff', async () => {
  await assert.rejects(runResumableTurn({ id: null, run: async () => { throw new Error(budgetCheckUnavailable); } },
    'review', {}, async () => assert.fail('must not create a new thread')));
  const controller = new AbortController();
  let calls = 0;
  await assert.rejects(runResumableTurn({ id: 'retained-review', run: async () => {
    calls++; throw new Error(budgetCheckUnavailable);
  } }, 'review', { signal: controller.signal }, async () => controller.abort()));
  assert.equal(calls, 1);
});

test("an interrupted turn resumes the existing thread with the same schema and deadline", async () => {
  const options = { signal: new AbortController().signal, outputSchema: { type: "object" } };
  let calls = 0;
  const result = await runResumableTurn({ id: "retained-thread", run: async (prompt, actual) => {
    assert.equal(actual, options);
    if (++calls === 1) throw new Error("stream disconnected before completion: idle timeout waiting for SSE");
    assert.match(String(prompt), /Preserve completed work/);
    return completed;
  } }, "review", options, async () => {});
  assert.equal(result, completed);
  assert.equal(calls, 2);
});

test("a truncated SDK event resumes once, but repeated failure exits", async () => {
  let calls = 0;
  await assert.rejects(runResumableTurn({ id: "thread", run: async () => {
    calls++;
    throw new Error("Failed to parse item: truncated event", { cause: new SyntaxError("Unterminated string") });
  } }, "repair", {}, async () => {}), /Failed to parse/);
  assert.equal(calls, 2);
});

test("missing turn completion is never accepted as a successful repair", async () => {
  let calls = 0;
  await assert.rejects(runResumableTurn({ id: "thread", run: async () => {
    calls++; return { ...completed, usage: null };
  } }, "repair", {}, async () => {}), /missing turn.completed/);
  assert.equal(calls, 2);
});

test("provider rejection, failed checks and invalid verdicts never trigger transport recovery", async () => {
  for (const message of ["This request has been flagged for potentially high-risk cyber activity",
    "stream disconnected before completion: policy rejection", "required checks failed",
    "Codex did not report functional and security review completion", "HTTP 401 Unauthorized", "quota exceeded"]) {
    let calls = 0;
    await assert.rejects(runResumableTurn({ id: "thread", run: async () => {
      calls++; throw new Error(message);
    } }, "review", {}, async () => assert.fail("must not wait")));
    assert.equal(calls, 1);
  }
  assert.equal(interruptedTransport(new SyntaxError("invalid verdict JSON")), false);
});

test("no fresh thread is launched when identity is missing or the deadline expired", async () => {
  let calls = 0;
  await assert.rejects(runResumableTurn({ id: null, run: async () => {
    calls++; throw new Error("stream disconnected before completion");
  } }, "review", {}, async () => assert.fail("no thread to resume")));
  assert.equal(calls, 1);
  const abort = new AbortController();
  await assert.rejects(runResumableTurn({ id: "thread", run: async () => {
    abort.abort(); throw new Error("stream disconnected before completion");
  } }, "review", { signal: abort.signal }, async () => assert.fail("deadline expired")));
});

test('reviewer streams activity before completion while retaining its structured verdict', async () => {
  const seen: string[] = [];
  const result = await runResumableTurn({ id: 'review-session',
    run: async () => assert.fail('must use streaming SDK'),
    runStreamed: async () => ({ events: (async function* () {
      yield { type: 'thread.started' as const, thread_id: 'review-session' };
      assert.deepEqual(seen, ['thread.started']);
      yield { type: 'item.started' as const, item: { type: 'command_execution' as const,
        id: 'command', command: 'npm test', status: 'in_progress' as const, aggregated_output: '' } };
      assert.equal(seen.at(-1), 'item.started');
      yield { type: 'item.completed' as const, item: { type: 'agent_message' as const,
        id: 'final', text: '{"verdict":"approve"}' } };
      yield { type: 'turn.completed' as const, usage: completed.usage };
    })() }),
  }, 'review', { outputSchema: { type: 'object' } }, undefined, undefined, event => { seen.push(event.type); });
  assert.equal(result.finalResponse, '{"verdict":"approve"}');
  assert.equal(result.usage, completed.usage);
});

for (const outcome of ['completed', 'failed', 'truncated', 'refused', 'cancelled'] as const) {
  test(`stream reconnect notifications continue until ${outcome}`, async () => {
    const controller = new AbortController();
    const options = { signal: controller.signal, outputSchema: { type: 'object' } };
    let starts = 0, notifications = 0, waits = 0;
    const run = runResumableTurn({ id: 'retained-thread',
      run: async () => assert.fail('must use streaming SDK'),
      runStreamed: async (_input, actual) => {
        starts++;
        assert.equal(actual, options);
        return { events: (async function* (): AsyncGenerator<ThreadEvent> {
          for (let retry = 1; retry <= 5; retry++) {
            yield { type: 'error', message: `Reconnecting... ${retry}/5 (stream disconnected before completion)` };
          }
          if (outcome === 'completed') {
            yield { type: 'item.completed', item: { type: 'agent_message', id: 'final', text: 'verified' } };
            yield { type: 'turn.completed', usage: completed.usage };
          } else if (outcome === 'failed') {
            yield { type: 'turn.failed', error: { message: 'stream disconnected before completion: retries exhausted' } };
          } else if (outcome === 'refused') {
            yield { type: 'turn.failed', error: { message: 'stream disconnected before completion: policy rejection' } };
          } else if (outcome === 'cancelled') {
            controller.abort();
            throw new Error('stream disconnected before completion: cancelled');
          }
        })() };
      },
    }, 'review', options, async () => { waits++; }, undefined,
    event => { if (event.type === 'error') notifications++; });
    if (outcome === 'completed') assert.equal((await run).finalResponse, 'verified');
    else await assert.rejects(run, outcome === 'truncated' ? /missing turn.completed/ :
      outcome === 'refused' ? /policy rejection/ : outcome === 'cancelled' ? /cancelled/ : /retries exhausted/);
    const expectedStarts = outcome === 'failed' || outcome === 'truncated' ? 2 : 1;
    assert.equal(starts, expectedStarts);
    assert.equal(notifications, expectedStarts * 5);
    assert.equal(waits, expectedStarts - 1);
  });
}
