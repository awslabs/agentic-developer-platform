import { revealDetails } from '../../../fixtures/revealDetails';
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
    if (operation === 'attempts') return response({ current_attempt_id: null, attempts: [] });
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
    ? ['context', 'attempts', 'status', 'prepare', 'task-artifacts', 'prepare', 'tasks', 'verify']
    : ['context', 'attempts', 'status', 'prepare', 'tasks', 'verify']);
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
});

it('submits and restores one linked board attempt through the real UI transport without requesting a scan', async () => {
  const predecessor = 'tsk_b8d19fa1-9920-4dcb-9834-36a4382ef47c';
  const attemptId = '168eedc0-11dc-4e68-9c74-f49dd123da07';
  const taskId = 'tsk_cc2e84f4-38bd-45a6-90a9-e408d20eaa04';
  const taskRequest = { schema_version: '1.0', persona: 'agent-task-gpt-developer',
    inputs: { repository_binding: 'product-repo' }, acceptance_criteria: ['Keep the original checks.'] };
  const original: SecurityRemediationReceipt = { attempt_id: null, attempt_number: 1, state: 'task_pending', fixed: false,
    idempotency_key: 'original-task-key', task_id: predecessor, task_request: taskRequest,
    auto_rescan: false, delivery_mode: 'pull_request', patch_artifact_ids: ['patch'], review_constraints: ['Preserve the original contract.'],
    task_observation: { state: 'failed', error: { code: 'request_bound_exceeded', message: 'Original Task stopped before model work.' } } };
  const successor: SecurityRemediationReceipt = { ...original, attempt_id: attemptId, attempt_number: 2,
    predecessor_task_id: predecessor, state: 'awaiting_artifacts', task_id: undefined, task_observation: undefined,
    retry_allowed: false, idempotency_key: 'linked-task-key', task_board_enabled: true,
    patch_upload: { content_type: 'application/json', patch: '{}', parts: [{ offset: 0, content_length: 2, content_sha256: 'evidence-digest' }] } };
  const board: SecurityRemediationReceipt = { ...successor, state: 'awaiting_board',
    task_request: { ...taskRequest, artifact_ids: ['fresh-evidence'] },
    board_upload: { content: '{}', content_sha256: 'board-digest', content_length: 2 } };
  const ready: SecurityRemediationReceipt = { ...board, state: 'reviewed', task_request: {
    ...taskRequest, artifact_ids: ['fresh-evidence', 'fresh-board'],
    inputs: { ...taskRequest.inputs, task_board: { artifact_id: 'fresh-board' } },
  } };
  const running: SecurityRemediationReceipt = { ...ready, state: 'task_pending', task_id: taskId, task_observation: { state: 'running' } };
  const result = { result_id: 'result', continuum: { artifacts: [{ artifactId: 'patch', artifactType: 'PATCH',
    issue_id: 'issue', body: { patch: { patch: 'retained patch' } } }] } } as SecurityResult;
  const response = (value: unknown) => new Response(JSON.stringify(value), { headers: { 'Content-Type': 'application/json' } });
  const calls: string[] = [];
  let currentAttempt: string | null = null;
  const fetchMock = vi.fn(async (url: string, init: RequestInit) => {
    const route = new URL(url, 'https://adp.test');
    const operation = route.pathname.split('/').pop()!;
    calls.push(operation);
    if (operation === 'context') return response({ repository_alias: 'product-repo', repository: { repository: 'example/app' },
      acceptance_criteria: ['Changed defaults'], review_constraints: [], patch_artifact_ids: ['patch'], validation_checks: [] });
    if (operation === 'status') {
      const selected = route.searchParams.get('attempt_id');
      expect(selected === null || selected === attemptId).toBe(true);
      return response(selected ? running : original);
    }
    if (operation === 'attempts') return response({ current_attempt_id: currentAttempt, attempts: [{
      attempt_id: null, attempt_number: 1, predecessor_task_id: null, task_id: predecessor,
      state: 'failed', error: original.task_observation!.error, retry_allowed: currentAttempt === null, retry_blocker: null,
    }, ...(currentAttempt ? [{ attempt_id: currentAttempt, attempt_number: 2, predecessor_task_id: predecessor,
      task_id: taskId, state: 'task_pending', retry_allowed: false, retry_blocker: null }] : [])] });
    if (operation === 'retry') {
      expect(JSON.parse(init.body as string)).toEqual({ expected_predecessor_task_id: predecessor,
        reason: 'Continue the repair with a task board using the retained scan evidence.' });
      expect((init.headers as Record<string, string>)['Idempotency-Key']).toBe(`continuum-retry-${predecessor}`);
      currentAttempt = attemptId;
      return response(successor);
    }
    if (operation === 'task-artifacts') {
      const metadata = JSON.parse((init.body as FormData).get('metadata') as string);
      expect(metadata.content_type).toBe('application/json');
      return response({ artifact_id: metadata.filename === 'task-board.json' ? 'fresh-board' : 'fresh-evidence',
        content_sha256: metadata.content_sha256 });
    }
    if (operation === 'prepare') {
      expect(route.searchParams.get('attempt_id')).toBe(attemptId);
      const body = JSON.parse(init.body as string);
      expect(body).toMatchObject({ repository_alias: 'product-repo', acceptance_criteria: taskRequest.acceptance_criteria,
        review_constraints: original.review_constraints, artifact_ids: ['fresh-evidence'], patch_artifact_ids: ['patch'],
        auto_rescan: false, delivery_mode: 'pull_request', task_board: true });
      if (body.board_artifact_id) expect(body.board_artifact_id).toBe('fresh-board');
      return response(body.board_artifact_id ? ready : board);
    }
    if (operation === 'tasks') {
      expect(JSON.parse(init.body as string)).toEqual(ready.task_request);
      expect((init.headers as Record<string, string>)['Idempotency-Key']).toBe('linked-task-key');
      return response({ task_id: taskId });
    }
    if (operation === 'verify') {
      expect(route.searchParams.get('attempt_id')).toBe(attemptId);
      expect(JSON.parse(init.body as string)).toEqual({ task_id: taskId });
      return response(running);
    }
    throw new Error(`Unexpected route ${url}`);
  });
  vi.stubGlobal('fetch', fetchMock);
  render(<SecurityContinuumResults productId="product" projectId="project" result={result} />);
  fireEvent.click(await screen.findByRole('button', { name: 'Retry repair' }));
  expect(revealDetails(await screen.findByText('Applying the repair, running checks, and opening a pull request'))).toBeVisible();
  expect(revealDetails(screen.getByText('Attempt 1: failed.'))).toBeVisible();
  fireEvent.click(screen.getByRole('button', { name: 'Refresh repair status' }));
  await waitFor(() => expect(calls).toEqual(['context', 'attempts', 'status', 'retry', 'task-artifacts', 'prepare',
    'task-artifacts', 'prepare', 'tasks', 'verify', 'attempts', 'status']));
  expect(revealDetails(screen.getByText(/Repair attempt 2/))).toBeVisible();
  expect(revealDetails(screen.getByText(/Original Task stopped before model work/))).toBeVisible();
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
});
