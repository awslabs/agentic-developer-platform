import { execFile } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';
import { pathToFileURL } from 'node:url';
import { superplaneForegroundOptions } from './superplane-foreground';
import { ClaudeProgress } from './claude-progress';
import { ExplanationEvents } from './explanation-events';
import { RunRecordCapture } from './run-record';

it.each(['developer', 'reviewer', 'operations', 'superplane-researcher', ''])('does not change %s query options', persona => {
  expect(superplaneForegroundOptions(persona, { PATH: '/example' })).toEqual({});
});

it('preserves inherited transport/auth configuration and overrides disabled foreground settings without mutating them', () => {
  const env = { PATH: '/example', ANTHROPIC_AUTH_TOKEN: 'fixture-only', ADP_MESSAGE_ID: 'fixture-run',
    ANTHROPIC_BASE_URL: 'http://127.0.0.1:1', CLAUDE_CODE_DISABLE_BACKGROUND_TASKS: '0', CLAUDE_CODE_DISABLE_CRON: 'false',
    CLAUDE_CODE_ENABLE_TASKS: 'true', CLAUDE_CODE_ENABLE_TODO_TOOLS: 'false' };
  const before = { ...env };
  const options = superplaneForegroundOptions('superplane-operator', env);
  expect(options.env).toEqual({ ...env, CLAUDE_CODE_DISABLE_BACKGROUND_TASKS: '1', CLAUDE_CODE_DISABLE_CRON: '1',
    CLAUDE_CODE_ENABLE_TASKS: 'false', CLAUDE_CODE_ENABLE_TODO_TOOLS: 'true' });
  expect(options.disallowedTools).toEqual(['ScheduleWakeup', 'CronCreate', 'Monitor']);
  expect(env).toEqual(before);
});

// Real pinned SDK + its packaged CLI. The only model endpoint is this local
// scripted server; no model credentials, cloud calls or paid inference are used.
it('removes wakeups and delivers a long foreground Bash result before completing the SDK query', async () => {
  const cwd = mkdtempSync(join(tmpdir(), 'superplane-foreground-'));
  const requests: any[] = [];
  const server = createServer(async (req, res) => {
    if (req.method !== 'POST' || !req.url?.startsWith('/v1/messages')) {
      res.writeHead(404).end();
      return;
    }
    let raw = '';
    for await (const chunk of req) raw += chunk;
    const body = JSON.parse(raw);
    if (req.url?.startsWith('/v1/messages/count_tokens')) {
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ input_tokens: 1 }));
      return;
    }
    requests.push(body);
    const n = requests.length;
    const block = n === 1
      ? { type: 'tool_use', id: 'wakeup', name: 'ScheduleWakeup', input: { delaySeconds: 60, reason: 'fixture', prompt: 'fixture', noop: true } }
      : n === 2
        ? { type: 'tool_use', id: 'foreground', name: 'Bash', input: { command: "sleep 12; printf 'foreground-complete\\n'", timeout: 20000 } }
        : n === 3
          ? { type: 'tool_use', id: 'continue-task', name: 'Bash', input: { command: "printf 'original-task-complete\\n'", timeout: 10000 } }
          : n === 4
            ? { type: 'tool_use', id: 'task-board', name: 'TodoWrite', input: { todos: [
              { content: 'Observe provisioned capacity', activeForm: 'Observing provisioned capacity', status: 'completed' },
              { content: 'Verify workload result', activeForm: 'Verifying workload result', status: 'in_progress' },
              { content: 'Verify cleanup', activeForm: 'Verifying cleanup', status: 'pending' },
            ] } }
            : { type: 'text', text: 'Verified foreground completion.' };
    const events: Array<[string, object]> = [
      ['message_start', { type: 'message_start', message: { id: `msg-${n}`, type: 'message', role: 'assistant', model: body.model,
        content: [], stop_reason: null, stop_sequence: null, usage: { input_tokens: 1, output_tokens: 1 } } }],
      ['content_block_start', { type: 'content_block_start', index: 0,
        content_block: block.type === 'tool_use' ? { ...block, input: {} } : { type: 'text', text: '' } }],
      ['content_block_delta', { type: 'content_block_delta', index: 0, delta: block.type === 'tool_use'
        ? { type: 'input_json_delta', partial_json: JSON.stringify(block.input) } : { type: 'text_delta', text: block.text } }],
      ['content_block_stop', { type: 'content_block_stop', index: 0 }],
      ['message_delta', { type: 'message_delta', delta: { stop_reason: n < 5 ? 'tool_use' : 'end_turn', stop_sequence: null }, usage: { output_tokens: 1 } }],
      ['message_stop', { type: 'message_stop' }],
    ];
    res.writeHead(200, { 'Content-Type': 'text/event-stream' });
    res.end(events.map(([event, data]) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`).join(''));
  });
  try {
    await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
    const port = (server.address() as { port: number }).port;
    const env = { PATH: process.env.PATH, HOME: cwd, CLAUDE_CONFIG_DIR: cwd,
      ANTHROPIC_API_KEY: 'offline-fixture', ANTHROPIC_BASE_URL: `http://127.0.0.1:${port}`,
      CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC: '1', DISABLE_TELEMETRY: '1' };
    const options = { ...superplaneForegroundOptions('superplane-operator', env), cwd,
      model: 'claude-opus-4-6', permissionMode: 'bypassPermissions', allowDangerouslySkipPermissions: true,
      settingSources: [], persistSession: false, maxTurns: 8 };
    const sdk = pathToFileURL(require.resolve('@anthropic-ai/claude-agent-sdk')).href;
    const code = `import {query} from ${JSON.stringify(sdk)};
      async function* input() {
        yield {type:'user', message:{role:'user', content:'Run the offline fixture.'}, parent_tool_use_id:null, session_id:''};
        await new Promise(resolve => setTimeout(resolve, 2000));
        yield {type:'user', message:{role:'user', content:'How are things going?'}, parent_tool_use_id:null, session_id:''};
      }
      const events = [];
      for await (const message of query({prompt: input(), options: JSON.parse(process.argv[1])})) {
        if (message.type === 'result' || message.type === 'assistant') events.push(message);
      }
      console.log(JSON.stringify(events));`;
    const started = Date.now();
    const { stdout } = await promisify(execFile)(process.execPath,
      ['--input-type=module', '-e', code, JSON.stringify(options)], { cwd, env, timeout: 60000, maxBuffer: 1024 * 1024 });
    expect(Date.now() - started).toBeGreaterThanOrEqual(12000);
    expect(requests).toHaveLength(5);
    const tools = requests[0].tools;
    for (const name of ['ScheduleWakeup', 'CronCreate', 'Monitor']) expect(tools.map((t: any) => t.name)).not.toContain(name);
    expect(tools.map((t: any) => t.name)).toContain('TodoWrite');
    expect(tools.map((t: any) => t.name)).not.toContain('TaskCreate');
    expect(tools.find((t: any) => t.name === 'Bash').input_schema.properties).not.toHaveProperty('run_in_background');
    const results = requests[2].messages.flatMap((m: any) => Array.isArray(m.content) ? m.content : []);
    expect(results.find((b: any) => b.tool_use_id === 'wakeup')).toMatchObject({ is_error: true });
    const foreground = results.find((b: any) => b.tool_use_id === 'foreground');
    expect(foreground).toMatchObject({ is_error: false });
    expect(foreground.content).toContain('foreground-complete');
    expect(foreground.content).not.toMatch(/running in the background|task-notification/i);
    expect(JSON.stringify(requests[2].messages)).toContain('How are things going?');
    expect(JSON.stringify(requests[3].messages)).toContain('original-task-complete');
    const messages = JSON.parse(stdout.trim());
    expect(messages.filter((m: any) => m.type === 'result')).toHaveLength(1);
    expect(messages.at(-1)).toMatchObject({ type: 'result', subtype: 'success', result: 'Verified foreground completion.' });
    const events = new ExplanationEvents('foreground-fixture', 1);
    const progress = new ClaudeProgress(events);
    messages.forEach((message: any) => progress.observe(message));
    const plans = events.replay().events.filter(event => event.payload.progress?.category === 'plan');
    expect(plans).toHaveLength(1);
    expect(plans[0].payload.text).toContain('1 of 3 tasks complete');
    expect(plans[0].payload.text).toContain('☑ Observe provisioned capacity');
    expect(plans[0].payload.text).toContain('☐ Verify workload result (in progress)');
    expect(plans[0].payload.text).toContain('☐ Verify cleanup');
    const recordPath = join(cwd, 'run-record.json');
    const capture = new RunRecordCapture({ persona: 'superplane-operator', model: 'fixture', repo: 'example/repo', issueNumber: 1 }, recordPath);
    capture.checklist(plans[0].payload.text!);
    const retained = JSON.parse(readFileSync(recordPath, 'utf8'));
    expect(retained.first_checklist.tasks.map((task: any) => task.status)).toEqual(['completed', 'in_progress', 'pending']);
    expect(retained.latest_checklist.tasks.map((task: any) => task.text)).toEqual([
      'Observe provisioned capacity', 'Verify workload result', 'Verify cleanup',
    ]);
  } finally {
    server.closeAllConnections();
    await new Promise<void>(resolve => server.close(() => resolve()));
    rmSync(cwd, { recursive: true, force: true });
  }
}, 70000);
