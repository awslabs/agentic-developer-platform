import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { Codex } from "@openai/codex-sdk";
import { z } from "zod";
import { HARNESS_CONTRACT_REVISION } from "./admission.js";
import { snapshotPersona } from "./persona.js";
import { runAdmittedSession } from "./session.js";
import { ToolOutcomeError } from "./tool-server.js";

test("a progress failure after token-limit delivery cannot authorize continuation", async t => {
  const snapshot = snapshotPersona(readFileSync(new URL("../personas/architect.json", import.meta.url), "utf8"), new Map());
  const caps = ["artifacts.publish"] as const;
  let turns = 0, modelCalls = 0;
  t.mock.method(Codex.prototype, "startThread", function (this: Codex) {
    const options = Reflect.get(this, "options") as { baseUrl: string; apiKey: string };
    return { id: "fixture-thread", async runStreamed() {
      turns++;
      return { events: (async function* () {
        const response = await fetch(`${options.baseUrl}/responses`, { method: "POST", headers: {
          authorization: `Bearer ${options.apiKey}`, "content-type": "application/json",
        }, body: JSON.stringify({ model: "fixture", stream: true, store: false, reasoning: { effort: "high" },
          input: [{ role: "user", content: [{ type: "input_text", text: "fixture" }] }] }) });
        assert.equal(response.status, 200);
        assert.match(await response.text(), /response.incomplete/);
        yield { type: "turn.started" as const };
      })() };
    } } as unknown as ReturnType<Codex["startThread"]>;
  });
  await assert.rejects(runAdmittedSession({ runId: "fixture", snapshot,
    policy: { personaKey: "gpt-architect", personaDigest: snapshot.digest, compatibilityClass: "codex-sdk",
      harnessRevision: HARNESS_CONTRACT_REVISION, canonicalModel: "fixture", allowedEfforts: ["high"],
      capabilityLayers: { tenant: caps, principal: caps, run: caps, surface: caps, runtime: caps },
      limits: { maxTurns: 4, maxContextBytes: 65536, maxDurationMs: 25000 }, deadlineMs: Date.now() + 25000 },
    source: { kind: "task-api", taskId: "task-fixture", generation: 1 }, prompt: "fixture",
    maxOutputTokens: 64, maxResponseBytes: 48000, signal: new AbortController().signal,
  }, { async assertCurrent() {}, async progress() { throw new Error("fixture progress unavailable"); }, async model() {
    modelCalls++;
    return { operationStatus: "confirmed", response: { id: "limit", status: "incomplete", output: [],
      incomplete_details: { reason: "max_output_tokens" }, usage: { input_tokens: 10, output_tokens: 64 } } };
  } }), /fixture progress unavailable/);
  assert.equal(turns, 1);
  assert.equal(modelCalls, 1);
});

// Replace SDK execution only. Admission, the model proxy, MCP transport and
// receipt history remain real, including their refusal and cleanup paths.
for (const continuation of ["history failure", "normal report"] as const) {
  test(`unconfirmed host tool remains terminal after SDK ${continuation}`, { timeout: 30000 }, async t => {
    const snapshot = snapshotPersona(readFileSync(new URL("../personas/architect.json", import.meta.url), "utf8"), new Map());
    const caps = ["artifacts.publish"] as const;
    const tool = { name: "publish_artifact", description: "Publish the admitted artifact.",
      capability: "artifacts.publish" as const, input: z.object({}), readOnly: false };
    const call = { id: "item_fixture", type: "function_call" as const, namespace: "mcp__adp" as const,
      name: tool.name, call_id: "call_fixture", arguments: "{}" };
    let modelCalls = 0, toolCalls = 0, historyRefused = false, reportReturned = false;
    const privateValues = ["private-provider-token-fixture"];
    t.mock.method(Codex.prototype, "startThread", function (this: Codex) {
      const options = Reflect.get(this, "options") as { baseUrl: string; apiKey: string;
        config: { mcp_servers: { adp: { url: string } } }; env: Record<string, string> };
      privateValues.push(options.apiKey, options.env.ADP_TOOL_SESSION_TOKEN!);
      const request = { model: "fixture", stream: true, store: false, reasoning: { effort: "high" },
        input: [{ role: "user", content: [{ type: "input_text", text: "Publish the fixture artifact." }] }],
        tools: [{ type: "namespace", name: "mcp__adp", tools: [{ type: "function", name: tool.name }] }] };
      const model = (value: object) => fetch(`${options.baseUrl}/responses`, { method: "POST", headers: {
        authorization: `Bearer ${options.apiKey}`, "content-type": "application/json",
      }, body: JSON.stringify(value) });
      const execute = (id: number) => fetch(options.config.mcp_servers.adp.url, { method: "POST", headers: {
        authorization: `Bearer ${options.env.ADP_TOOL_SESSION_TOKEN}`, "content-type": "application/json",
      }, body: JSON.stringify({ jsonrpc: "2.0", id, method: "tools/call", params: { name: tool.name, arguments: {} } }) });
      return { id: "fixture-thread", async runStreamed() {
        return { events: (async function* () {
          const first = await model(request);
          assert.equal(first.status, 200);
          assert.match(await first.text(), /response.function_call_arguments.done/);
          const result = await execute(1);
          assert.equal(result.status, 200);
          const refusal = await result.text();
          assert.match(refusal, /ADP tool request refused/);
          assert.doesNotMatch(refusal, /private-provider-token-fixture/);
          const replay = await execute(2);
          assert.equal(replay.status, 409); await replay.text();
          if (continuation === "history failure") {
            // The JSON is well formed, but no host-confirmed tool result exists.
            const next = await model({ ...request, input: [...request.input, call,
              { type: "function_call_output", call_id: call.call_id, output: refusal }] });
            assert.equal(next.status, 400);
            assert.match(await next.text(), /task_responses_refused/);
            historyRefused = true;
            throw new Error("SDK stopped after request_contract_invalid; private-provider-token-fixture");
          }
          reportReturned = true;
          yield { type: "turn.started" as const };
          yield { type: "item.completed" as const, item: { id: "report", type: "agent_message" as const, text: "Unverified completion claim" } };
          yield { type: "turn.completed" as const, usage: { input_tokens: 10, cached_input_tokens: 0,
            cache_write_input_tokens: 0, output_tokens: 10, reasoning_output_tokens: 0 } };
        })() };
      } } as unknown as ReturnType<Codex["startThread"]>;
    });
    await assert.rejects(runAdmittedSession({ runId: "failure-fixture", snapshot,
      policy: { personaKey: "gpt-architect", personaDigest: snapshot.digest, compatibilityClass: "codex-sdk",
        harnessRevision: HARNESS_CONTRACT_REVISION, canonicalModel: "fixture", allowedEfforts: ["high"],
        capabilityLayers: { tenant: caps, principal: caps, run: caps, surface: caps, runtime: caps },
        limits: { maxTurns: 4, maxContextBytes: 65536, maxDurationMs: 25000 }, deadlineMs: Date.now() + 25000 },
      source: { kind: "task-api", taskId: "task-fixture", generation: 1 }, prompt: "Publish the fixture artifact.",
      maxOutputTokens: 64, maxResponseBytes: 48000, signal: new AbortController().signal,
    }, { async assertCurrent() {}, async progress() {}, async model() {
      modelCalls++;
      return { operationStatus: "confirmed", response: { id: "response_fixture", status: "completed",
        output: [call], usage: { input_tokens: 10, output_tokens: 10 } } };
    }, toolBroker: { definitions: [tool], maxCalls: 2, repositoryCapabilities: [], async execute() {
      toolCalls++;
      throw new Error(privateValues[0]);
    } } }), error => {
      assert.ok(error instanceof ToolOutcomeError);
      assert.equal(error.code, "tool_outcome_unconfirmed");
      assert.equal(error.cause, undefined);
      const diagnostic = String(error) + JSON.stringify(error);
      assert.doesNotMatch(diagnostic, /request_contract_invalid|Unverified completion claim/);
      for (const value of privateValues) assert.equal(diagnostic.includes(value), false);
      return true;
    });
    assert.equal(modelCalls, 1, "Unconfirmed history must never reach another provider call");
    assert.equal(toolCalls, 1, "Unknown effects cannot be replayed");
    assert.equal(historyRefused, continuation === "history failure");
    assert.equal(reportReturned, continuation === "normal report");
  });
}
