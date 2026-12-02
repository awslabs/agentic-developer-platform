import { createHash } from 'node:crypto';
import profiles from './task-profiles.json';
import { canonicalJson } from './canonical-json';

const request = JSON.parse(profiles['agent-task-gpt-developer'].body);
request.input = [{ role: 'user', content: [
  { type: 'input_text', text: 'Transport qualification evidence. ' + 'x'.repeat(24000) },
  { type: 'input_text', text: 'y'.repeat(24000) },
  { type: 'input_text', text: 'z'.repeat(24000) + ' Call task_probe with value OK.' },
] }];
const body = canonicalJson(request);
export const taskInputProfile = { transport: 'openai_responses', revision: 'task-codex-sdk-serial-tools-v4',
  body, digest: createHash('sha256').update(body).digest('hex') } as const;
