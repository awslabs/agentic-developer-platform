import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import SecurityContinuumResults from '@/pages/products/services/SecurityContinuumResults';
import type { SecurityRemediationReceipt, SecurityResult } from '@/services/l5Services';

vi.mock('@/services/taskActivity', () => ({ readTaskEvents: vi.fn(async () => {}) }));

afterEach(() => vi.unstubAllGlobals());

it.each(['reviewed', 'awaiting_artifacts'])('resumes a CLI-prepared %s receipt through real UI API calls without changing review constraints', async state => {
  const constraints = [' Preserve the existing callback.\nKeep its exact response. ', 'Preserve idempotent retries.'];
  const criteria = ['Original suite passes.\nNo skips.'];
  const bundle = JSON.stringify({ patches: [{ patch: 'original native patch é' }],
    review_context: { owner_constraints: constraints } });
  const taskRequest = { schema_version: '1.0', persona: 'agent-task-gpt-developer',
    inputs: { repository_binding: 'product-repo', continuum_remediation: {
      review_context_sha256: 'context-digest', review_bundle_sha256: 'bundle-digest',
      patch_payload_format: 'CONTINUUM_REMEDIATION_BUNDLE_JSON_V1' } }, acceptance_criteria: criteria };
  const receipt: SecurityRemediationReceipt = { state, fixed: false, idempotency_key: 'original-task-key',
    task_request: taskRequest, review_constraints: constraints, patch_artifact_ids: ['patch'], auto_rescan: true,
    ...(state === 'awaiting_artifacts' ? { patch_upload: { patch: bundle,
      parts: [{ offset: 0, content_length: new TextEncoder().encode(bundle).length, content_sha256: 'part-digest' }] } } : {}) };
  const result = { result_id: 'result', continuum: { artifacts: [{ artifactId: 'patch', artifactType: 'PATCH',
    issue_id: 'issue', body: { patch: { patch: 'original native patch é' } } }] } } as SecurityResult;
  const calls: string[] = [];
  const taskBody = state === 'awaiting_artifacts' ? { ...taskRequest, artifact_ids: ['uploaded-artifact'] } : taskRequest;
  const response = (value: unknown) => new Response(JSON.stringify(value), { headers: { 'Content-Type': 'application/json' } });
  const fetchMock = vi.fn(async (url: string, init: RequestInit) => {
    const operation = url.split('/').pop()!;
    calls.push(operation);
    if (operation === 'context') return response({ repository_alias: 'product-repo', repository: { repository: 'example/app' }, acceptance_criteria: ['new defaults must not replace retained review'], review_constraints: [], patch_artifact_ids: ['patch'], validation_checks: [] });
    if (operation === 'status') return response(receipt);
    if (operation === 'verify') {
      return response(JSON.parse(init.body as string).task_id ? { ...receipt, state: 'task_pending', task_id: 'task' } : receipt);
    }
    if (operation === 'prepare') {
      const body = JSON.parse(init.body as string);
      expect(body).toEqual({ repository_alias: 'product-repo', acceptance_criteria: criteria,
        review_constraints: constraints, patch_artifact_ids: ['patch'], auto_rescan: true, delivery_mode: 'pull_request',
        ...(body.artifact_ids ? { artifact_ids: ['uploaded-artifact'] } : {}) });
      return response(body.artifact_ids ? { ...receipt, state: 'reviewed', task_request: taskBody } : receipt);
    }
    if (operation === 'task-artifacts') {
      const form = init.body as FormData;
      expect(JSON.parse(form.get('metadata') as string)).toMatchObject({
        content_sha256: 'part-digest', content_length: new TextEncoder().encode(bundle).length });
      const uploaded = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result as string);
        reader.onerror = reject;
        reader.readAsText(form.get('content') as Blob);
      });
      expect(uploaded).toBe(bundle);
      return response({ artifact_id: 'uploaded-artifact', content_sha256: 'part-digest' });
    }
    if (operation === 'tasks') {
      expect(JSON.parse(init.body as string)).toEqual(taskBody);
      expect((init.headers as Record<string, string>)['Idempotency-Key']).toBe('original-task-key');
      return response({ task_id: 'task' });
    }
    throw new Error(`Unexpected route ${url}`);
  });
  vi.stubGlobal('fetch', fetchMock);
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  await waitFor(() => expect(screen.getByRole('button', { name: 'Continue repair and verification' })).toBeEnabled());
  expect(screen.getByText('Preserve idempotent retries.')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Continue repair and verification' }));
  expect(await screen.findByText('Applying the repair, running checks, and opening a pull request')).toBeInTheDocument();
  expect(calls).toEqual(state === 'awaiting_artifacts'
    ? ['context', 'status', 'prepare', 'task-artifacts', 'prepare', 'tasks', 'verify']
    : ['context', 'status', 'prepare', 'tasks', 'verify']);
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
});
