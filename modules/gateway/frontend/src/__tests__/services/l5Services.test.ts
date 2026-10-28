import { beforeEach, describe, expect, it, vi } from 'vitest';
import { getSecurityBinding, getSecurityConfiguration, getSecurityOptions, saveSecurityConfiguration, startSecurityBindingOperation, listSecurityRuns, getSecurityRun, submitSecurityRun, mutateSecurityRun, listSecurityResults, getSecurityResult, listSecurityFindings, listSecurityTriage, setSecurityTriage, compareSecurityResults, getSecurityPublication, retrySecurityPublication } from '@/services/l5Services';

const fetchMock = vi.fn();

describe('Security configuration transport', () => {
  beforeEach(() => {
    vi.resetAllMocks();
    globalThis.fetch = fetchMock;
  });

  it('keeps the exact quoted server ETag and never requests setup or a run', async () => {
    const first = { revision: 2, settings: { capabilities: ['threat_model'] } };
    const second = { ...first, revision: 3 };
    fetchMock
      .mockResolvedValueOnce(new Response(JSON.stringify(first), { headers: { ETag: '"revision-two"' } }))
      .mockResolvedValueOnce(new Response(JSON.stringify(second), { headers: { ETag: '"revision-three"' } }));
    const read = await getSecurityConfiguration('product/a', 'project/b');
    const saved = await saveSecurityConfiguration('product/a', 'project/b', { enabled: true }, read.etag, 'fixed_receipt_123456');
    expect(read).toMatchObject({ value: first, etag: '"revision-two"' });
    expect(saved).toMatchObject({ value: second, etag: '"revision-three"' });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls[1][0]).toContain('/products/product%2Fa/projects/project%2Fb/services/security/configuration');
    expect(fetchMock.mock.calls[1][1]).toMatchObject({ method: 'PUT', headers: expect.objectContaining({ 'If-Match': '"revision-two"', 'Idempotency-Key': 'fixed_receipt_123456' }), body: '{"enabled":true}' });
  });

  it('uses conditional creation and fails closed when a revision header is missing', async () => {
    fetchMock.mockResolvedValueOnce(new Response('{}', { headers: { ETag: '"first"' } }))
      .mockResolvedValueOnce(new Response('{}'));
    await saveSecurityConfiguration('product', 'project', { enabled: false }, undefined, 'fixed_receipt_123456');
    expect(fetchMock.mock.calls[0][1].headers).toMatchObject({ 'If-None-Match': '*' });
    await expect(getSecurityConfiguration('product', 'project')).rejects.toThrow('revision token');
  });

  it('separates the binding token from the operation token for conditional lifecycle actions', async () => {
    fetchMock.mockResolvedValueOnce(new Response('{"binding_id":"binding-one","revision":2}', { headers: { ETag: '"binding-two"' } }))
      .mockResolvedValueOnce(new Response('{"operation_id":"operation-one","state":"accepted"}', { headers: { ETag: '"operation-one"' } }));
    const binding = await getSecurityBinding('product', 'project', 'binding-one');
    const result = await startSecurityBindingOperation('product', 'project', {
      action: 'suspend', configuration_revision: 4, binding_id: binding.value.binding_id,
    }, binding.etag, 'fixed_receipt_123456');
    expect(fetchMock.mock.calls[1][1].headers).toMatchObject({ 'If-Match': '"binding-two"', 'Idempotency-Key': 'fixed_receipt_123456' });
    expect(result.etag).toBe('"operation-one"');
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it('uses the scoped run API with explicit admission and reasoned recovery receipts', async () => {
    fetchMock.mockResolvedValueOnce(new Response('{"items":[],"next_cursor":"run-one"}'))
      .mockResolvedValueOnce(new Response('{"run_id":"run-one","state":"partial"}', { headers: { ETag: '"run-two"' } }))
      .mockResolvedValueOnce(new Response('{"run_id":"run-two","state":"admitted"}', { headers: { ETag: '"run-one"' } }))
      .mockResolvedValueOnce(new Response('{"run_id":"run-one","state":"cancel_requested"}', { headers: { ETag: '"run-three"' } }));
    await listSecurityRuns('product/a', 'project/a', 'run+one');
    const current = await getSecurityRun('product/a', 'project/a', 'run-one');
    expect(current.etag).toBe('"run-two"');
    await submitSecurityRun('product/a', 'project/a', { configuration_revision: 4, binding_id: 'binding-one', capability: 'threat_model', sources: [] }, 'fixed_receipt_123456');
    await mutateSecurityRun('product/a', 'project/a', 'run-one', 'cancel', 'User cancelled assessment', 'fixed_receipt_654321');
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      expect.stringContaining('/products/product%2Fa/projects/project%2Fa/services/security/runs?cursor=run%2Bone'),
      expect.stringContaining('/runs/run-one'),
      expect.stringContaining('/services/security/runs'),
      expect.stringContaining('/runs/run-one/cancel'),
    ]);
    expect(fetchMock.mock.calls[2][1]).toMatchObject({ method: 'POST', headers: expect.objectContaining({ 'Idempotency-Key': 'fixed_receipt_123456' }),
      body: JSON.stringify({ configuration_revision: 4, binding_id: 'binding-one', capability: 'threat_model', sources: [] }) });
    expect(fetchMock.mock.calls[3][1]).toMatchObject({ method: 'POST', headers: expect.objectContaining({ 'Idempotency-Key': 'fixed_receipt_654321' }), body: '{"reason":"User cancelled assessment"}' });
  });

  it('preserves response status on conflict and reads only authorized options', async () => {
    fetchMock.mockResolvedValueOnce(new Response('{"detail":{"code":"stale_revision"}}', { status: 412 }))
      .mockResolvedValueOnce(new Response('{"connections":[],"sources":[],"regions":[],"capabilities":[],"unavailable_reasons":[]}'));
    await expect(saveSecurityConfiguration('product', 'project', { enabled: true }, '"stale"', 'fixed_receipt_123456')).rejects.toMatchObject({ status: 412 });
    await getSecurityOptions('product', 'project');
    expect(fetchMock.mock.calls[1][0]).toContain('/configuration/options');
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
  it('scopes result, finding, triage, comparison and publication requests with exact revision and receipt', async () => {
    fetchMock.mockResolvedValueOnce(new Response('{"items":[]}'))
      .mockResolvedValueOnce(new Response('{"result_id":"result-one"}'))
      .mockResolvedValueOnce(new Response('{"items":[]}'))
      .mockResolvedValueOnce(new Response('{"items":[]}', { headers: { ETag: '"triage-empty"' } }))
      .mockResolvedValueOnce(new Response('{"finding_id":"finding-one","revision":1}', { headers: { ETag: '"triage-one"' } }))
      .mockResolvedValueOnce(new Response('{"comparability":"partial","reasons":[]}'))
      .mockResolvedValueOnce(new Response('{"publication_id":"publication-one"}'))
      .mockResolvedValueOnce(new Response('{"publication_id":"publication-one","state":"retry_wait"}'));
    await listSecurityResults('product/a', 'project/a', 'page+one');
    await getSecurityResult('product/a', 'project/a', 'result/one');
    await listSecurityFindings('product/a', 'project/a', 'result/one');
    const head = await listSecurityTriage('product/a', 'project/a', 'result/one', 'finding/one');
    await setSecurityTriage('product/a', 'project/a', 'result/one', 'finding/one', { decision: 'open', reason: 'Needs evidence' }, head.etag, 'fixed_receipt_123456');
    await compareSecurityResults('product/a', 'project/a', 'baseline', 'result/one');
    await getSecurityPublication('product/a', 'project/a', 'publication/one');
    await retrySecurityPublication('product/a', 'project/a', 'publication/one', 'Resume publication', 'fixed_receipt_654321');
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      expect.stringContaining('/products/product%2Fa/projects/project%2Fa/services/security/results?cursor=page%2Bone'),
      expect.stringContaining('/results/result%2Fone'), expect.stringContaining('/results/result%2Fone/findings'),
      expect.stringContaining('/findings/finding%2Fone/triage'), expect.stringContaining('/findings/finding%2Fone/triage'),
      expect.stringContaining('/services/security/comparisons'), expect.stringContaining('/publications/publication%2Fone'),
      expect.stringContaining('/publications/publication%2Fone/retry'),
    ]);
    expect(fetchMock.mock.calls[4][1]).toMatchObject({ method: 'PUT', headers: expect.objectContaining({ 'If-Match': '"triage-empty"', 'Idempotency-Key': 'fixed_receipt_123456' }), body: '{"decision":"open","reason":"Needs evidence"}' });
    expect(fetchMock.mock.calls[5][1]).toMatchObject({ method: 'POST', body: '{"baseline_result_id":"baseline","candidate_result_id":"result/one"}' });
    expect(fetchMock.mock.calls[7][1]).toMatchObject({ method: 'POST', headers: expect.objectContaining({ 'Idempotency-Key': 'fixed_receipt_654321' }), body: '{"reason":"Resume publication"}' });
  });

  it('refuses triage without the required current ETag', async () => {
    fetchMock.mockResolvedValueOnce(new Response('{"items":[]}'));
    await expect(listSecurityTriage('product', 'project', 'result', 'finding')).rejects.toThrow('revision token');
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

});
