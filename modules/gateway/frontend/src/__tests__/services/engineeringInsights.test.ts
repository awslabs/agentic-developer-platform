import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiClient } from '@/services/api';
import { createPipelineGrant, createPipelineJob, getBusinessContextEvidence, getPipelineHistory, getPipelineJob, isPipelinePublished, pipelineGrantRequest, pipelineJobRequest, preparePipelineSources } from '@/services/engineeringInsights';
vi.mock('@/services/api', async original => ({ ...await original<typeof import('@/services/api')>(), apiClient: { get: vi.fn(), request: vi.fn() } }));
const asOf = '2026-11-02T12:00:00.000Z';
const snapshot = { schema_version: 'results/1.0', view: 'business_context', product_id: 'p', project_id: 'j', as_of: asOf, dataset_version: 'one', mapping_versions: ['mapping'], coverage: 'complete', work_count: 4, cost_by_currency: { USD: '5.00' }, contexts: [], next_cursor: null };
const history = { schema_version: 'pipeline-history/1.0', product_id: 'p', project_id: 'j', dataset_version: 'version-one', as_of: asOf,
  window: { start: '2026-11-01T00:00:00.000Z', end: '2026-11-02T00:00:00.000Z' },
  coverage: { status: 'complete', reasons: [], sources: [{ provider: 'gitlab', connection_id: 'connection', scope: 'team/repo', binding_id: 'binding', binding_generation: 1, binding_revision: 2, input_receipts: [{ content_digest: 'digest', batch_id: null }] }], refresh: null },
  items: [{ provider: 'gitlab', source_name: 'build', native_id: 'job-one', url: 'https://gitlab.example.test/jobs/1', started_at: null, finished_at: null, duration_seconds: null, status: 'finished', result: 'success', original_status: 'success', original_result: null,
    source_ref: { tenant_id: 'tenant', project_id: 'j', source_connection_id: 'connection', record_type: 'cicd_pipelines', record_id: 'job-one', record_revision: 'r1' } }], next_cursor: 'opaque.cursor' };
const preparation = { schema_version: 'pipeline-preparation-v1', product_id: 'p', project_id: 'j', profile_revision: 7, generated_at: asOf,
  cell: { id: 'cell', consumer: 'consumer' }, sources: [
    { provider: 'gitlab', label: 'GitLab', binding_id: 'gitlab-binding', binding_generation: 1, binding_revision: 2, status: 'healthy', consent: { state: 'absent', grant_id: null, expires_at: null } },
    { provider: 'jenkins', label: 'Jenkins', binding_id: 'jenkins-binding', binding_generation: 3, binding_revision: 4, status: 'healthy', consent: { state: 'usable', grant_id: 'jenkins-grant', expires_at: '2026-11-02T13:00:00Z' } },
  ], refresh: { state: 'consent_required', reason: 'collection_consent_required' } } as const;
beforeEach(() => vi.resetAllMocks());
describe('Engineering Insights reader', () => {
  it('pins product, project, timestamp and pagination in each read', async () => {
    vi.mocked(apiClient.get).mockResolvedValue(snapshot);
    expect(await getBusinessContextEvidence('p', 'j', asOf, 'cursor-one')).toEqual(snapshot);
    const url = new URL(vi.mocked(apiClient.get).mock.calls[0][0], 'http://localhost');
    expect(url.pathname).toBe('/engineering-insights/v1/projects/j/results');
    expect(Object.fromEntries(url.searchParams)).toEqual({ view: 'business_context', product_id: 'p', as_of: asOf, limit: '25', cursor: 'cursor-one' });
  });
  it.each([{ product_id: 'foreign' }, { project_id: 'foreign' }, { as_of: 'old' }, { coverage: 'partial' }, { work_count: null }, { contexts: [{}] }, { cost_by_currency: { USD: 'unknown' } }, { schema_version: 'unknown' }])('rejects wrong scope or malformed evidence: %j', async patch => {
    vi.mocked(apiClient.get).mockResolvedValue({ ...snapshot, ...patch });
    await expect(getBusinessContextEvidence('p', 'j', asOf)).rejects.toThrow('Evidence does not match');
  });
});
describe('Pipeline history reader', () => {
  it('reads the requested window and opaque cursor without changing the scope', async () => {
    vi.mocked(apiClient.get).mockResolvedValue(history);
    const signal = new AbortController().signal;
    expect(await getPipelineHistory('p', 'j', history.window.start, history.window.end, 'opaque.cursor', signal)).toEqual(history);
    const url = new URL(vi.mocked(apiClient.get).mock.calls[0][0], 'http://localhost');
    expect(url.pathname).toBe('/engineering-insights/v1/projects/j/pipelines');
    expect(Object.fromEntries(url.searchParams)).toEqual({ product_id: 'p', start: history.window.start, end: history.window.end, limit: '25', cursor: 'opaque.cursor' });
    expect(vi.mocked(apiClient.get).mock.calls[0][1]).toBe(signal);
  });

  it.each([
    { product_id: 'foreign' }, { project_id: 'foreign' }, { window: { ...history.window, end: 'other' } },
    { schema_version: 'unknown' }, { coverage: { ...history.coverage, status: 'unknown' } },
    { coverage: { ...history.coverage, sources: ['unverified'] } }, { items: [{ ...history.items[0], source_ref: { ...history.items[0].source_ref, project_id: 'foreign' } }] },
    { items: [{ ...history.items[0], duration_seconds: '0' }] }, { next_cursor: 42 },
  ])('rejects malformed or foreign history %j', async patch => {
    vi.mocked(apiClient.get).mockResolvedValue({ ...history, ...patch });
    await expect(getPipelineHistory('p', 'j', history.window.start, history.window.end)).rejects.toThrow('Pipeline history does not match');
  });
});
describe('Native pipeline refresh contract', () => {
  it('sends exactly two selected bindings and rejects foreign preparation', async () => {
    vi.mocked(apiClient.get).mockResolvedValue(preparation);
    expect(await preparePipelineSources('p', 'j', 'gitlab-binding', 'jenkins-binding')).toEqual(preparation);
    const url = new URL(vi.mocked(apiClient.get).mock.calls[0][0], 'http://localhost');
    expect(url.pathname).toBe('/engineering-insights/v1/projects/j/pipeline-sources');
    expect(url.searchParams.getAll('binding_id')).toEqual(['gitlab-binding', 'jenkins-binding']);
    expect(url.searchParams.get('product_id')).toBe('p');
    vi.mocked(apiClient.get).mockResolvedValue({ ...preparation, project_id: 'foreign' });
    await expect(preparePipelineSources('p', 'j', 'gitlab-binding', 'jenkins-binding')).rejects.toThrow('Pipeline preparation does not match');
  });

  it('replays exactly the original consent body and headers after a lost response', async () => {
    const grantRequest = pipelineGrantRequest(preparation as never, preparation.sources[0] as never);
    vi.mocked(apiClient.request).mockRejectedValueOnce(new Error('response lost')).mockResolvedValue({ id: 'gitlab-grant', expires_at: '2026-11-02T13:00:00Z' });
    await expect(createPipelineGrant('p', 'j', grantRequest)).rejects.toThrow('response lost');
    await createPipelineGrant('p', 'j', grantRequest);
    const [endpoint, options] = vi.mocked(apiClient.request).mock.calls[0];
    expect(endpoint).toBe('/v1/products/p/projects/j/collection-grants');
    expect(options).toEqual({ method: 'POST', headers: { 'Idempotency-Key': grantRequest.key, 'If-Profile-Revision': '7' },
      body: { binding_id: 'gitlab-binding', binding_generation: 1, binding_revision: 2, cell_id: 'cell', consumer: 'consumer', purpose: 'collection' }, signal: undefined });
    expect(vi.mocked(apiClient.request).mock.calls[1]).toEqual(vi.mocked(apiClient.request).mock.calls[0]);
    expect(() => pipelineGrantRequest({ ...preparation, refresh: { state: 'blocked', reason: 'consent_revoked' } } as never, preparation.sources[0] as never)).toThrow('not eligible');
  });

  it('creates one job without an end field; replay preserves its exact request', async () => {
    const ready = { ...preparation, sources: [
      { ...preparation.sources[0], consent: { state: 'usable', grant_id: 'gitlab-grant', expires_at: '2026-11-02T13:00:00Z' } }, preparation.sources[1],
    ], refresh: { state: 'ready', reason: null } };
    const request = pipelineJobRequest(ready as never, history.window.start);
    vi.mocked(apiClient.request).mockRejectedValueOnce(new Error('response lost')).mockResolvedValue({ job_id: 'job', tenant_id: 'tenant', state: 'pending' });
    await expect(createPipelineJob('p', 'j', request)).rejects.toThrow('response lost');
    await createPipelineJob('p', 'j', request);
    expect(vi.mocked(apiClient.request).mock.calls[0]).toEqual(['/v1/products/p/projects/j/collection-jobs', {
      method: 'POST', headers: { 'Idempotency-Key': request.key, 'If-Profile-Revision': '7' },
      body: { grant_ids: ['gitlab-grant', 'jenkins-grant'], cutoff: history.window.start, page_size: 100, page_limit: 5 }, signal: undefined,
    }]);
    expect(vi.mocked(apiClient.request).mock.calls[1]).toEqual(vi.mocked(apiClient.request).mock.calls[0]);
    expect(request.key).not.toBe(pipelineGrantRequest(preparation as never, preparation.sources[0] as never).key);
  });

  it('reads a scoped native job and only accepts matching receipt and both sources', async () => {
    const selected_sources = [
      { tool: 'gitlab', connection_id: 'connection', scope: 'team/repo', binding_id: 'binding', generation: 1, revision: 2 },
      { tool: 'jenkins', connection_id: 'jenkins-connection', scope: 'team/job', binding_id: 'jenkins-binding', generation: 3, revision: 4 },
    ];
    const job = { job_id: 'job', tenant_id: 'tenant', product_id: 'p', project_id: 'j', cell_id: 'cell', created_at: asOf,
      state: 'succeeded', receipt: { content_digest: 'digest' }, selected_sources };
    vi.mocked(apiClient.get).mockResolvedValue(job);
    expect(await getPipelineJob('p', 'j', 'job')).toEqual(job);
    expect(vi.mocked(apiClient.get).mock.calls[0][0]).toBe('/v1/products/p/projects/j/collection-jobs/job');
    const published = { ...history, coverage: { ...history.coverage, sources: [...history.coverage.sources,
      { provider: 'jenkins', connection_id: 'jenkins-connection', scope: 'team/job', binding_id: 'jenkins-binding', binding_generation: 3, binding_revision: 4, input_receipts: [{ content_digest: 'digest', batch_id: null }] }] } };
    expect(isPipelinePublished(published as never, job as never)).toBe(true);
    expect(isPipelinePublished(published as never, { ...job, selected_sources: undefined } as never)).toBe(false);
    expect(isPipelinePublished(published as never, { ...job, receipt: { content_digest: 'other' } } as never)).toBe(false);
    expect(isPipelinePublished({ ...published, coverage: { ...published.coverage, sources: [{ ...published.coverage.sources[0], binding_id: 'foreign' }, published.coverage.sources[1]] } } as never, job as never)).toBe(false);
    expect(isPipelinePublished({ ...published, coverage: { ...published.coverage, status: 'stale' } } as never, job as never)).toBe(false);
  });
});
