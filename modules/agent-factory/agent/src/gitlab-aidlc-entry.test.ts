jest.mock('@anthropic-ai/claude-agent-sdk', () => ({ query: jest.fn() }));
jest.mock('./control-runtime-factory', () => ({ startControlRuntime: jest.fn() }));
import { query } from '@anthropic-ai/claude-agent-sdk';
import { startControlRuntime } from './control-runtime-factory';
import { mkdtempSync, readFileSync, existsSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { main, stageSchema } from './gitlab-aidlc-entry';

let directory: string;
let original: NodeJS.ProcessEnv;
beforeEach(() => {
  original = process.env;
  directory = mkdtempSync(join(tmpdir(), 'gitlab-aidlc-'));
  process.env = { ...original, AGENT_TYPE: 'aidlc', ADP_REPOSITORY_PROVIDER: 'gitlab',
    ADP_AIDLC_STAGE_OUTPUT: join(directory, 'stage.json'), WORK_DIR: directory, ANTHROPIC_MODEL: 'selected-model' };
  (startControlRuntime as jest.Mock).mockResolvedValue({ outcome: { started: false, reason: 'disabled' } });
});
afterEach(() => { process.env = original; rmSync(directory, { recursive: true, force: true }); jest.clearAllMocks(); });

it('uses the selected Claude model and saves structured output without publication tools', async () => {
  const output = { report: 'Plan', questions: [], stories: [],
    execution_bounds: { max_spend_usd: '25', expires_at: '2026-11-28T00:00:00Z' } };
  (query as jest.Mock).mockImplementation(async function* () {
    yield { type: 'result', subtype: 'success', structured_output: output };
    throw new Error('Must stop at the terminal result');
  });
  await main(JSON.stringify({ prompt: 'Plan with Product facts' }));
  const options = (query as jest.Mock).mock.calls[0][0].options;
  expect(options.model).toBe('selected-model');
  expect(options.tools).toEqual([]);
  expect(options.allowedTools).toEqual([]);
  expect(options.settingSources).toEqual([]);
  expect(options.outputFormat.type).toBe('json_schema');
  expect(options.outputFormat.schema.required).toContain('execution_bounds');
  expect(JSON.parse(readFileSync(process.env.ADP_AIDLC_STAGE_OUTPUT!, 'utf8'))).toEqual(output);
});

it.each([
  ['0.25', true], ['25.50', true], ['25', true],
  ['25x50', false], ['25\\50', false], ['NaN', false], ['-1', false],
])('the emitted spend schema validates %s as %s', (amount, expected) => {
  const bounds = stageSchema.properties.execution_bounds.anyOf[0];
  const pattern = bounds.properties!.max_spend_usd.pattern;
  expect(new RegExp(pattern).test(amount as string)).toBe(expected);
});

it.each(['error_max_turns', 'error_during_execution'])('does not save a successful artifact for %s', async subtype => {
  (query as jest.Mock).mockImplementation(async function* () { yield { type: 'result', subtype }; });
  await expect(main('{"prompt":"Plan"}')).rejects.toThrow('structured output');
  expect(existsSync(process.env.ADP_AIDLC_STAGE_OUTPUT!)).toBe(false);
});

it('does not start a model if configured controls cannot start', async () => {
  (startControlRuntime as jest.Mock).mockResolvedValue({ outcome: { started: false, reason: 'invalid_environment' } });
  await expect(main('{"prompt":"Plan"}')).rejects.toThrow('controls unavailable');
  expect(query).not.toHaveBeenCalled();
});
