import { beforeEach, expect, it, vi } from 'vitest';
import { prepareContinuumRemediation, uploadContinuumPatchArtifacts, startContinuumRemediationTask, type SecurityRemediationReceipt } from '@/services/l5Services';
const fetchMock = vi.fn();
beforeEach(() => { vi.resetAllMocks(); globalThis.fetch = fetchMock; });
const receipt: SecurityRemediationReceipt = { state: 'reviewed', fixed: false, idempotency_key: 'retained-key', task_request: { inputs: { repository_binding: 'repo' }, acceptance_criteria: ['check'] } };
it('uses Product-scoped review and ordinary authenticated Task submission', async () => {
  fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(receipt))).mockResolvedValueOnce(new Response('{"task_id":"task"}'));
  const prepared = await prepareContinuumRemediation('product/a', 'project/b', 'result', 'patch', 'repo', ['check']);
  await startContinuumRemediationTask(prepared);
  expect(fetchMock.mock.calls[0][0]).toContain('/products/product%2Fa/projects/project%2Fb/services/security/results/result/continuum-patches/patch/prepare');
  expect(fetchMock.mock.calls[1][0]).toContain('/v1/tasks');
  expect(fetchMock.mock.calls[1][1].headers['Idempotency-Key']).toBe('retained-key');
  expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual(receipt.task_request);
});
it('uploads exact patch metadata as multipart then retains artifact IDs', async () => {
  fetchMock.mockResolvedValueOnce(new Response('{"artifact_id":"artifact","content_sha256":"digest"}'))
    .mockResolvedValueOnce(new Response(JSON.stringify({ ...receipt, task_request: { ...receipt.task_request, artifact_ids: ['artifact'] } })));
  await uploadContinuumPatchArtifacts('product','project','result','patch',{ ...receipt, state:'awaiting_artifacts',
    patch_upload:{ patch:'patch', parts:[{offset:0,content_length:5,content_sha256:'digest'}] } });
  expect(fetchMock.mock.calls[0][0]).toContain('/v1/task-artifacts');
  const request = fetchMock.mock.calls[0][1];
  expect(request.body).toBeInstanceOf(FormData);
  expect(request.headers['Content-Type']).toBeUndefined();
  expect(JSON.parse(request.body.get('metadata'))).toMatchObject({ content_length:5,content_sha256:'digest',content_type:'text/plain' });
  expect(JSON.parse(fetchMock.mock.calls[1][1].body).artifact_ids).toEqual(['artifact']);
});
it('preserves selected patch IDs separately from uploaded Task artifacts', async () => {
  fetchMock.mockResolvedValueOnce(new Response('{"artifact_id":"artifact","content_sha256":"digest"}'))
    .mockResolvedValueOnce(new Response(JSON.stringify(receipt)));
  await uploadContinuumPatchArtifacts('product','project','result','patch',{ ...receipt, state:'awaiting_artifacts',
    patch_artifact_ids:['patch','second'], patch_upload:{ patch:'[]',parts:[{offset:0,content_length:2,content_sha256:'digest'}] } });
  expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toMatchObject({
    patch_artifact_ids:['patch','second'], artifact_ids:['artifact'], repository_alias:'repo', acceptance_criteria:['check'],
  });
});

it('keeps status/context reads separate from explicit bounded rescan operations', async () => {
  const {getContinuumRemediationContext,getContinuumRemediationStatus,planContinuumRemediationRescan,startContinuumRemediationRescan} = await import('@/services/l5Services');
  fetchMock.mockImplementation(async () => new Response(JSON.stringify(receipt)));
  await getContinuumRemediationContext('product/a','project/b','result/c','patch/d');
  await getContinuumRemediationStatus('product/a','project/b','result/c','patch/d');
  await planContinuumRemediationRescan('product/a','project/b','result/c','patch/d');
  await startContinuumRemediationRescan('product/a','project/b','result/c','patch/d');
  expect(fetchMock.mock.calls.map(([url,request]) => [url.split('/').pop(),request.method])).toEqual([
    ['context','GET'],['status','GET'],['rescan-plan','POST'],['rescan-start','POST'],
  ]);
  expect(fetchMock.mock.calls.every(([url]) => url.includes('/products/product%2Fa/projects/project%2Fb/services/security/results/result%2Fc/continuum-patches/patch%2Fd/'))).toBe(true);
  expect(JSON.parse(fetchMock.mock.calls[3][1].body)).toEqual({});
});
it('retains the explicit auto-rescan intent across artifact upload', async () => {
  fetchMock.mockResolvedValueOnce(new Response('{"artifact_id":"artifact","content_sha256":"digest"}'))
    .mockResolvedValueOnce(new Response(JSON.stringify(receipt)));
  await uploadContinuumPatchArtifacts('product','project','result','patch',{...receipt,auto_rescan:true,state:'awaiting_artifacts',
    patch_upload:{patch:'[]',parts:[{offset:0,content_length:2,content_sha256:'digest'}]}});
  expect(JSON.parse(fetchMock.mock.calls[1][1].body).auto_rescan).toBe(true);
});

it('advances merge only through the empty Product-scoped request', async () => {
  const {mergeContinuumRemediation} = await import('@/services/l5Services');
  fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(receipt)));
  await mergeContinuumRemediation('product/a','project/b','result/c','patch/d');
  expect(fetchMock.mock.calls[0][0]).toContain('/products/product%2Fa/projects/project%2Fb/services/security/results/result%2Fc/continuum-patches/patch%2Fd/merge');
  expect(fetchMock.mock.calls[0][1].method).toBe('POST');
  expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({});
});

it('uploads JSON evidence, then the immutable board, preserving exact retained review and artifact references', async () => {
  const boardContent = '{"schema_version":"1.0","items":[]}';
  const boardReceipt: SecurityRemediationReceipt = { ...receipt, state: 'awaiting_board', task_board_enabled: true,
    task_request: { ...receipt.task_request, artifact_ids: ['art_evidence'] },
    review_constraints: [' Preserve exact review text. '], auto_rescan: false, delivery_mode: 'auto_merge',
    board_upload: { content: boardContent, content_length: new TextEncoder().encode(boardContent).length, content_sha256: 'board-digest' } };
  const ready = { ...boardReceipt, state: 'reviewed', task_request: { ...boardReceipt.task_request, artifact_ids: ['art_evidence', 'art_board'] } };
  fetchMock.mockResolvedValueOnce(new Response('{"artifact_id":"art_evidence","content_sha256":"data-digest"}'))
    .mockResolvedValueOnce(new Response(JSON.stringify(boardReceipt)))
    .mockResolvedValueOnce(new Response('{"artifact_id":"art_board","content_sha256":"board-digest"}'))
    .mockResolvedValueOnce(new Response(JSON.stringify(ready)));
  expect(await uploadContinuumPatchArtifacts('product', 'project', 'result', 'patch', { ...receipt, task_board_enabled: true,
    state: 'awaiting_artifacts', patch_upload: { patch: '{}', content_type: 'application/json',
      parts: [{ offset: 0, content_length: 2, content_sha256: 'data-digest' }] } })).toEqual(ready);
  const first = fetchMock.mock.calls[0][1].body as FormData;
  expect(JSON.parse(first.get('metadata') as string)).toMatchObject({ content_type: 'application/json', filename: 'continuum-0.json' });
  const board = fetchMock.mock.calls[2][1].body as FormData;
  expect(JSON.parse(board.get('metadata') as string)).toMatchObject({ content_type: 'application/json', filename: 'task-board.json', content_sha256: 'board-digest' });
  expect(JSON.parse(fetchMock.mock.calls[3][1].body)).toEqual({ repository_alias: 'repo', acceptance_criteria: ['check'],
    artifact_ids: ['art_evidence'], board_artifact_id: 'art_board', task_board: true,
    review_constraints: [' Preserve exact review text. '], auto_rescan: false, delivery_mode: 'auto_merge' });
});

it('resumes an awaiting-board receipt without uploading evidence again', async () => {
  fetchMock.mockResolvedValueOnce(new Response('{"artifact_id":"art_board","content_sha256":"digest"}'))
    .mockResolvedValueOnce(new Response(JSON.stringify(receipt)));
  await uploadContinuumPatchArtifacts('product', 'project', 'result', 'patch', { ...receipt, state: 'awaiting_board', task_board_enabled: true,
    task_request: { ...receipt.task_request, artifact_ids: ['art_original'] },
    board_upload: { content: '{}', content_length: 2, content_sha256: 'digest' } });
  expect(fetchMock).toHaveBeenCalledTimes(2);
  expect(JSON.parse(fetchMock.mock.calls[1][1].body).artifact_ids).toEqual(['art_original']);
});

it.each(['length', 'digest', 'missing'])('stops board upload on %s failure before a Task can start', async fault => {
  fetchMock.mockResolvedValueOnce(new Response('{"artifact_id":"art_board","content_sha256":"wrong-digest"}'));
  await expect(uploadContinuumPatchArtifacts('product', 'project', 'result', 'patch', { ...receipt, state: 'awaiting_board', task_board_enabled: true,
    ...(fault === 'missing' ? {} : { board_upload: { content: '{}', content_length: fault === 'length' ? 4 : 2, content_sha256: 'digest' } }) })).rejects.toThrow();
  expect(fetchMock.mock.calls.filter(([url]) => url.endsWith('/prepare') || url.endsWith('/v1/tasks'))).toHaveLength(0);
});

it('retries the expected predecessor with a stable key across repeated browser requests', async () => {
  const { retryContinuumRemediation } = await import('@/services/l5Services');
  const successor = { ...receipt, attempt_id: 'successor', attempt_number: 2, predecessor_task_id: 'original-task' };
  fetchMock.mockImplementation(async () => new Response(JSON.stringify(successor)));
  await retryContinuumRemediation('product/a', 'project/b', 'result/c', 'patch/d', 'original-task', 'Resume retained work.');
  await retryContinuumRemediation('product/a', 'project/b', 'result/c', 'patch/d', 'original-task', 'Resume retained work.');
  for (const [url, request] of fetchMock.mock.calls) {
    expect(url).toContain('/products/product%2Fa/projects/project%2Fb/services/security/results/result%2Fc/continuum-patches/patch%2Fd/retry');
    expect(request.method).toBe('POST');
    expect(request.headers['Idempotency-Key']).toBe('continuum-retry-original-task');
    expect(JSON.parse(request.body)).toEqual({ expected_predecessor_task_id: 'original-task', reason: 'Resume retained work.' });
  }
});

it.each([{ ...receipt }, { ...receipt, attempt_id: 'successor', predecessor_task_id: 'different-task' }])(
  'refuses an unlinked retry response before Task submission', async response => {
    const { retryContinuumRemediation } = await import('@/services/l5Services');
    fetchMock.mockResolvedValue(new Response(JSON.stringify(response)));
    await expect(retryContinuumRemediation('product', 'project', 'result', 'patch', 'original-task', 'Retry retained work.')).rejects.toThrow('linked repair attempt');
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

it('selects the same child for status, verification, rescan and merge and preserves root URLs when omitted', async () => {
  const api = await import('@/services/l5Services');
  const successor = { ...receipt, attempt_id: 'attempt/id' };
  fetchMock.mockImplementation(async () => new Response(JSON.stringify(successor)));
  await api.getContinuumRemediationStatus('product', 'project', 'result', 'patch', 'attempt/id');
  await api.verifyContinuumRemediation('product', 'project', 'result', 'patch', 'new-task', undefined, 'attempt/id');
  await api.planContinuumRemediationRescan('product', 'project', 'result', 'patch', 'attempt/id');
  await api.startContinuumRemediationRescan('product', 'project', 'result', 'patch', 'attempt/id');
  await api.mergeContinuumRemediation('product', 'project', 'result', 'patch', 'attempt/id');
  expect(fetchMock.mock.calls.map(([url]) => url.split('/').pop())).toEqual([
    'status?attempt_id=attempt%2Fid', 'verify?attempt_id=attempt%2Fid', 'rescan-plan?attempt_id=attempt%2Fid',
    'rescan-start?attempt_id=attempt%2Fid', 'merge?attempt_id=attempt%2Fid',
  ]);
  expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({ task_id: 'new-task' });
  expect(fetchMock.mock.calls.slice(2).every(([, request]) => request.body === '{}')).toBe(true);
  fetchMock.mockResolvedValueOnce(new Response(JSON.stringify(receipt)));
  await api.getContinuumRemediationStatus('product', 'project', 'result', 'patch');
  expect(fetchMock.mock.calls.at(-1)![0]).toMatch(/\/status$/);
});

it('refuses a root receipt returned for a child stage', async () => {
  const { getContinuumRemediationStatus, verifyContinuumRemediation, mergeContinuumRemediation } = await import('@/services/l5Services');
  fetchMock.mockImplementation(async () => new Response(JSON.stringify(receipt)));
  await expect(getContinuumRemediationStatus('product', 'project', 'result', 'patch', 'successor')).rejects.toThrow('repair attempt changed');
  await expect(verifyContinuumRemediation('product', 'project', 'result', 'patch', 'new-task', undefined, 'successor')).rejects.toThrow('repair attempt changed');
  await expect(mergeContinuumRemediation('product', 'project', 'result', 'patch', 'successor')).rejects.toThrow('repair attempt changed');
});

it('attaches fresh evidence and board only to the child attempt', async () => {
  const successor = { ...receipt, attempt_id: 'successor', task_board_enabled: true };
  const awaitingBoard = { ...successor, state: 'awaiting_board', task_request: { ...receipt.task_request, artifact_ids: ['new-evidence'] },
    board_upload: { content: '{}', content_length: 2, content_sha256: 'board-sha' } };
  fetchMock.mockResolvedValueOnce(new Response('{"artifact_id":"new-evidence","content_sha256":"data-sha"}'))
    .mockResolvedValueOnce(new Response(JSON.stringify(awaitingBoard)))
    .mockResolvedValueOnce(new Response('{"artifact_id":"new-board","content_sha256":"board-sha"}'))
    .mockResolvedValueOnce(new Response(JSON.stringify({ ...awaitingBoard, state: 'reviewed' })));
  await uploadContinuumPatchArtifacts('product', 'project', 'result', 'patch', { ...successor, state: 'awaiting_artifacts',
    patch_upload: { content_type: 'application/json', patch: '{}', parts: [{ offset: 0, content_length: 2, content_sha256: 'data-sha' }] } });
  for (const index of [1, 3]) {
    expect(fetchMock.mock.calls[index][0]).toMatch(/\/prepare\?attempt_id=successor$/);
    expect(fetchMock.mock.calls[index][1].headers['Idempotency-Key']).toBe('continuum-prepare-successor');
  }
  expect(JSON.parse(fetchMock.mock.calls[3][1].body)).toMatchObject({ artifact_ids: ['new-evidence'], board_artifact_id: 'new-board' });
  expect(fetchMock.mock.calls.some(([url]) => /\/(tasks|rescan-start|retry)$/.test(url))).toBe(false);
});
