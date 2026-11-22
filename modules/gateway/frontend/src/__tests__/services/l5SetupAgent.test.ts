import { webcrypto } from 'node:crypto';
import { afterEach, expect, it, vi } from 'vitest';
import { downloadSetupDocument, type SetupTask } from '@/services/l5SetupAgent';
vi.mock('@/services/auth', () => ({ getAccessToken: () => 'fixture-token' }));
vi.mock('@/config/runtime', () => ({ deploymentSetting: () => '/api' }));
afterEach(() => vi.unstubAllGlobals());
const task: SetupTask = { task_id: 'tsk_10000000-0000-4000-8000-000000000000', status: 'completed', idempotency_key: 'key',
  request: { inputs: { l5_setup: { context_id: 'ctx', capability: 'release_readiness',
    selection: { repository_binding_id: 'repo', environment_binding_id: 'env' }, evidence: [{ id: 'repository' }] } } } };
const document = { schema_version: 'l5.setup-autofill.v1', context_id: 'ctx', capability: 'release_readiness',
  values: { branch: 'main' }, sources: { branch: 'repository' }, notes: [] };
const snapshot = { task_id: task.task_id!, status: 'completed', input_request: null, error: null,
  result: { artifact_ids: ['art_20000000-0000-4000-8000-000000000000'] } };
it('reads the ordinary host report envelope through the authenticated artifact route and verifies bytes', async () => {
  vi.stubGlobal('crypto', webcrypto);
  const bytes = new TextEncoder().encode(JSON.stringify({ summary: 'Setup populated', documents: [
    { name: 'setup-autofill.json', media_type: 'application/json', content: JSON.stringify(document) },
  ] }));
  const digest = Buffer.from(await webcrypto.subtle.digest('SHA-256', bytes)).toString('hex');
  const fetcher = vi.fn().mockImplementation(async () => new Response(bytes, { headers: { 'Content-Type': 'application/json', 'X-Adp-Content-Sha256': digest } }));
  vi.stubGlobal('fetch', fetcher);
  expect(await downloadSetupDocument(task, snapshot, ['branch'], new AbortController().signal)).toEqual(document);
  expect(fetcher).toHaveBeenCalledWith(expect.stringContaining(`/v1/tasks/${task.task_id}/artifacts/`), expect.objectContaining({
    headers: { Authorization: 'Bearer fixture-token' }, redirect: 'error', cache: 'no-store',
  }));
  fetcher.mockImplementationOnce(async () => new Response(bytes, { headers: { 'Content-Type': 'application/json', 'X-Adp-Content-Sha256': '0'.repeat(64) } }));
  await expect(downloadSetupDocument(task, snapshot, ['branch'], new AbortController().signal)).rejects.toThrow('integrity check');
});
it('rejects oversized artifacts while streaming', async () => {
  vi.stubGlobal('crypto', webcrypto);
  vi.stubGlobal('fetch', async () => new Response(new Uint8Array(1048577), { headers: { 'Content-Type': 'application/json' } }));
  await expect(downloadSetupDocument(task, snapshot, ['branch'], new AbortController().signal)).rejects.toThrow('artifact limit');
});
