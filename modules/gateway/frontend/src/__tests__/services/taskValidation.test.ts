import { afterEach, expect, it, vi } from 'vitest';
import { parseTaskValidation, readTaskValidation } from '@/services/taskValidation';
import { validation } from '../fixtures/taskValidation';
vi.mock('@/services/auth', () => ({ getAccessToken: () => 'fixture-token' }));
afterEach(() => vi.unstubAllGlobals());
const task = validation.task_id;
const native = { schema_version: '1.0', task_id: task, invocation_id: validation.invocation_id,
  generation: validation.generation, runtime_attempt_id: validation.runtime_attempt_id };
it('reads an exact owner-bound snapshot without any mutation or artifact discovery', async () => {
  const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ...native, validation_results: validation })));
  vi.stubGlobal('fetch', fetch);
  expect(await readTaskValidation(task, new AbortController().signal)).toEqual(validation);
  expect(fetch).toHaveBeenCalledOnce();
  expect(fetch.mock.calls[0][0]).toContain(`/v1/tasks/${task}`);
  expect(fetch.mock.calls[0][1]).toMatchObject({ headers: { Authorization: 'Bearer fixture-token' }, redirect: 'error', cache: 'no-store' });
});
it('keeps older servers compatible without inventing a validation success', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify(native))));
  expect(await readTaskValidation(task, new AbortController().signal)).toBeNull();
});
it.each(['timeout', 'cancelled', 'output_limit'])('preserves a confirmed %s without a reported exit', reason => {
  const copy = structuredClone(validation);
  copy.items[0] = { ...copy.items[0], reason, exit_code: null };
  copy.items.push({ ...validation.items[0], call_id: 'later-pass', status: 'passed', reason: 'completed', exit_code: 0 });
  expect(parseTaskValidation(copy, task).items.map(item => item.exit_code)).toEqual([null, 0]);
});
it.each([
  ['passed', 'completed', null], ['failed', 'process_failed', null], ['failed', 'unknown', null],
  ['failed', 'timeout', false], ['failed', 'timeout', '0'],
])('refuses an invalid %s/%s exit receipt', (status, reason, exit_code) => {
  const copy = structuredClone(validation);
  Object.assign(copy.items[0], { status, reason, exit_code });
  expect(() => parseTaskValidation(copy, task)).toThrow();
});
it.each(['foreign_task', 'stale_attempt', 'unknown', 'bad_digest', 'fake_success', 'extra_fields', 'counts', 'too_many', 'duplicate', 'coerced_status'])('refuses %s evidence', fault => {
  const copy = structuredClone(validation);
  const item = copy.items[0] as unknown as Record<string, unknown>;
  if (fault === 'foreign_task') copy.task_id = 'tsk_foreign';
  if (fault === 'stale_attempt') copy.runtime_attempt_id = 'old';
  if (fault === 'unknown') item.status = 'completed';
  if (fault === 'bad_digest') copy.items[0].evidence.content_sha256 = 'bad';
  if (fault === 'fake_success') copy.items[0].status = 'passed';
  if (fault === 'extra_fields') item.output = 'PASSED';
  if (fault === 'counts') item.passed_count = 40;
  if (fault === 'too_many') copy.items = Array(33).fill(copy.items[0]);
  if (fault === 'duplicate') copy.items.push(copy.items[0]);
  if (fault === 'coerced_status') item.status = ['passed'];
  expect(() => parseTaskValidation(copy, task)).toThrow();
});
it('refuses a valid-looking projection from another native attempt', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ ...native,
    runtime_attempt_id: 'b2c3d4e5-f6a7-4829-ab3c-4d5e6f708192', validation_results: validation }))));
  await expect(readTaskValidation(task, new AbortController().signal)).rejects.toThrow('attempt differs');
});
it('bounds reads and cancels downloads that exceed the Task snapshot limit', async () => {
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('x'.repeat(1048577))));
  await expect(readTaskValidation(task, new AbortController().signal)).rejects.toThrow('read bound');
});
