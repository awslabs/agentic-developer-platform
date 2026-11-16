import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test, { type TestContext } from "node:test";
import { Codex } from "@openai/codex-sdk";
import { z } from "zod";
import { HARNESS_CONTRACT_REVISION } from "./admission.js";
import { snapshotPersona } from "./persona.js";
import { runAdmittedSession } from "./session.js";
import { startToolServer } from "./tool-server.js";
import { sessionToolTimeoutMs, TASK_HOST_TOOL_RECEIPT_MS, TASK_TOOL_TRANSPORT_MARGIN_MS } from "./task-timeouts.js";

// Advance only AbortSignal deadlines. HTTP and promise scheduling stay real;
// no test waits minutes or scales down the production timeout constants.
function deadlines(t: TestContext) {
  let now = 0;
  const pending: { at: number; controller: AbortController }[] = [];
  const durations: number[] = [];
  t.mock.method(AbortSignal, "timeout", (duration: number) => {
    const controller = new AbortController();
    pending.push({ at: now + duration, controller }); durations.push(duration);
    return controller.signal;
  });
  return { durations, advance(duration: number) {
    now += duration;
    for (const entry of pending) if (entry.at <= now && !entry.controller.signal.aborted)
      entry.controller.abort(new DOMException("Deadline elapsed", "TimeoutError"));
  } };
}

const tool = { name: "host_tool", description: "Execute an admitted host operation.",
  capability: "tests.run" as const, input: z.object({}), readOnly: false };
function deferred() {
  let resolve!: () => void;
  const promise = new Promise<void>(done => { resolve = done; });
  return { promise, resolve };
}
async function post(server: Awaited<ReturnType<typeof startToolServer>>, id: number, name = tool.name) {
  const response = await fetch(server.url, { method: "POST", headers: {
    authorization: `Bearer ${server.token}`, "content-type": "application/json",
  }, body: JSON.stringify({ jsonrpc: "2.0", id, method: "tools/call", params: { name, arguments: {} } }) });
  return { status: response.status, text: await response.text() };
}
const policy = (signal: AbortSignal, remaining = 600_000) => ({ capabilities: [tool.capability], maxCalls: 2,
  maxRequestBytes: 2048, maxResultBytes: 2048, timeoutMs: sessionToolTimeoutMs("task-api", remaining), signal });

test("Task tool transport is bound to the Python host budget without changing other transports", () => {
  const host = readFileSync(new URL("../../agent-worker-image/lib/task_host.py", import.meta.url), "utf8");
  const hostSeconds = /^_TOOL_RECEIPT_SECONDS = (\d+(?:\.\d+)?)$/m.exec(host)?.[1];
  assert.ok(hostSeconds, "Keep the cross-language receipt deadline contract explicit");
  assert.equal(TASK_HOST_TOOL_RECEIPT_MS, Number(hostSeconds) * 1000);
  assert.equal(sessionToolTimeoutMs("task-api", 600_000), TASK_HOST_TOOL_RECEIPT_MS + TASK_TOOL_TRANSPORT_MARGIN_MS);
  assert.equal(sessionToolTimeoutMs("task-api", 90_000), 90_000);
  for (const source of ["github", "gitlab", "delegation"] as const) {
    assert.equal(sessionToolTimeoutMs(source, 600_000), 120_000);
    assert.equal(sessionToolTimeoutMs(source, 90_000), 90_000);
  }
  for (const invalid of [0, -1, NaN, Infinity, 1.5]) assert.throws(() => sessionToolTimeoutMs("task-api", invalid));
});

test("admitted Task session wires the same host allowance into the real server and SDK configuration", async t => {
  const clock = deadlines(t);
  const snapshot = snapshotPersona(readFileSync(new URL("../personas/architect.json", import.meta.url), "utf8"), new Map());
  const caps = ["artifacts.publish"] as const;
  let configured = false;
  t.mock.method(Codex.prototype, "startThread", function (this: Codex) {
    // The pinned SDK stores its constructor options; only its child execution
    // is replaced. Session admission, transport setup and cleanup remain real.
    const options = Reflect.get(this, "options") as { config: { mcp_servers: { adp: {
      url: string; tool_timeout_sec: number; startup_timeout_sec: number;
    } } }; env: Record<string, string> };
    const mcp = options.config.mcp_servers.adp;
    assert.equal(mcp.tool_timeout_sec, 210);
    assert.equal(mcp.startup_timeout_sec, 120);
    configured = true;
    return { id: "fixture-thread", async runStreamed() {
      return { events: (async function* () {
        const response = await fetch(mcp.url, { method: "POST", headers: {
          authorization: `Bearer ${options.env.ADP_TOOL_SESSION_TOKEN}`, "content-type": "application/json",
        }, body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "ping" }) });
        assert.equal(response.status, 200); await response.text();
        assert.ok(clock.durations.includes(210_000), "Session must configure its actual MCP server, too");
        yield { type: "turn.started" as const };
        yield { type: "item.completed" as const, item: { id: "report", type: "agent_message" as const, text: "fixture" } };
        yield { type: "turn.completed" as const, usage: { input_tokens: 0, cached_input_tokens: 0,
          cache_write_input_tokens: 0, output_tokens: 0, reasoning_output_tokens: 0 } };
      })() };
    } } as unknown as ReturnType<Codex["startThread"]>;
  });
  const result = await runAdmittedSession({ runId: "timeout-fixture", snapshot,
    policy: { personaKey: "gpt-architect", personaDigest: snapshot.digest, compatibilityClass: "codex-sdk",
      harnessRevision: HARNESS_CONTRACT_REVISION, canonicalModel: "fixture", allowedEfforts: ["high"],
      capabilityLayers: { tenant: caps, principal: caps, run: caps, surface: caps, runtime: caps },
      limits: { maxTurns: 4, maxContextBytes: 65536, maxDurationMs: 600_000 }, deadlineMs: Date.now() + 600_000 },
    source: { kind: "task-api", taskId: "task-fixture", generation: 1 }, prompt: "Report the fixture.",
    maxOutputTokens: 64, maxResponseBytes: 48000, signal: new AbortController().signal,
  }, { async assertCurrent() {}, async progress() {}, async model() { throw new Error("Unexpected inference"); },
    toolBroker: { definitions: [{ ...tool, capability: "artifacts.publish" }], maxCalls: 2, repositoryCapabilities: [],
      async execute() { throw new Error("Unexpected effect"); } } });
  assert.equal(configured, true);
  assert.equal(result.response, "fixture");
});

for (const [operation, name, capability] of [["validation", "validation_run", "tests.run"],
  ["publication", "change_create", "change.create"]] as const) {
  test(`${operation} receipt can finish after 120 seconds and before the host deadline`, async t => {
    const clock = deadlines(t);
    const entered = deferred(), receipt = deferred();
    let active: AbortSignal | undefined, calls = 0, authorityChecks = 0;
    const server = await startToolServer([{ ...tool, name, capability }], {
      async assertCurrent() { authorityChecks++; }, async execute(_name, _args, signal) {
        active = signal; calls++; entered.resolve(); await receipt.promise;
        return { status: "confirmed", content: `${operation} confirmed` };
      },
    }, { ...policy(AbortSignal.timeout(600_000)), capabilities: [capability] });
    try {
      const outcome = post(server, 1, name); void outcome.catch(() => {});
      await entered.promise;
      clock.advance(150_000);
      assert.equal(active?.aborted, false);
      receipt.resolve();
      const response = await outcome;
      assert.equal(response.status, 200);
      assert.equal(JSON.parse(response.text).result.content[0].text, `${operation} confirmed`);
      assert.equal(calls, 1); assert.equal(authorityChecks, 2);
    } finally { receipt.resolve(); await server.close(); }
  });
}

for (const stop of ["transport deadline", "Task deadline", "cancellation"] as const) {
  test(`${stop} still aborts an uncooperative host and refuses replay`, async t => {
    const clock = deadlines(t);
    const controller = new AbortController();
    const entered = deferred(), receipt = deferred();
    let active: AbortSignal | undefined, calls = 0;
    const outer = stop === "Task deadline" ? AbortSignal.timeout(80_000) : controller.signal;
    const server = await startToolServer([tool], { async assertCurrent() {}, async execute(_name, _args, signal) {
      active = signal; calls++; entered.resolve(); await receipt.promise;
      return { status: "confirmed", content: "late result must not be disclosed" };
    } }, policy(outer));
    try {
      const outcome = post(server, 1).catch(() => undefined);
      await entered.promise;
      if (stop === "cancellation") controller.abort();
      else clock.advance(stop === "Task deadline" ? 80_000 : 210_000);
      assert.equal(active?.aborted, true);
      receipt.resolve();
      assert.doesNotMatch((await outcome)?.text ?? "", /late result/);
      assert.equal((await post(server, 2)).status, 409);
      assert.equal(calls, 1);
      assert.throws(() => server.advanceClient(), /cannot advance/);
    } finally { receipt.resolve(); await server.close(); }
  });
}
