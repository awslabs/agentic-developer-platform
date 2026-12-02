import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiClient } from '@/services/api';
import preparationAsgi from '@/__tests__/fixtures/pipeline-preparation-asgi.json';
import historyAsgi from '@/__tests__/fixtures/pipeline-history-asgi.json';
import { createPipelineGrant, createPipelineJob, getBusinessContextEvidence, getPipelineHistory, getPipelineJob, getStoryEvidence, isPipelinePublished, pipelineGrantRequest, pipelineJobRequest, preparePipelineSources } from '@/services/engineeringInsights';
vi.mock('@/services/api', async original => ({ ...await original<typeof import('@/services/api')>(), apiClient: { get: vi.fn(), request: vi.fn(), requestVerifiedBlob: vi.fn() } }));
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
  it('passes the selected window, page and digest to the authenticated report transport', async () => {
    const source = { source_connection_id: 'source-a', source_system: 'github' as const, source_scope: '42', native_number: '3' };
    const node = { tenant_id: 'tenant-a', project_id: 'project-a', source_connection_id: 'source-a',
      record_type: 'source_evidence', record_id: 'report', record_revision: 'v1', event_time: asOf,
      evidence_token: 'admitted-token', report: { artifact_id: 'report', version_id: 'v1', sha256: 'a'.repeat(64) } };
    const blob = new Blob(['report']);
    vi.mocked(apiClient.requestVerifiedBlob).mockResolvedValue(blob);
    expect(await getStoryEvidence('product-a', 'project-a', source, asOf, asOf, 'page-one', node)).toBe(blob);
    const [path, digest] = vi.mocked(apiClient.requestVerifiedBlob).mock.calls[0];
    const url = new URL(path, 'http://localhost');
    expect(url.pathname).toMatch(/^\/engineering-insights\/v2\/projects\/project-a\/stories\/[A-Za-z0-9_-]+\/evidence\/admitted-token$/);
    expect(Object.fromEntries(url.searchParams)).toEqual({ product_id: 'product-a', start: asOf, end: asOf, limit: '100', cursor: 'page-one' });
    expect(digest).toBe(node.report.sha256);
    await expect(getStoryEvidence('product-a', 'project-a', source, asOf, asOf, undefined,
      { ...node, evidence_token: undefined })).rejects.toThrow('No admitted report');
  });
  it.each(Object.entries(historyAsgi))('reads actual ASGI %s history and confirms only pinned receipts', async (selection, response) => {
    vi.mocked(apiClient.get).mockResolvedValue(response);
    const bindingIds = response.coverage.sources.map(source => source.binding_id);
    const result = await getPipelineHistory(response.product_id, response.project_id, response.window.start, response.window.end,
      undefined, undefined, bindingIds);
    expect(result).toEqual(response);
    const job = {
      job_id: 'job', tenant_id: 'tenant', product_id: response.product_id, project_id: response.project_id, cell_id: 'cell',
      created_at: response.as_of, state: 'succeeded', receipt: { content_digest: 'b'.repeat(64), batch_id: '123e4567-e89b-42d3-a456-426614174001' },
      selected_sources: result.coverage.sources.map(source => ({ tool: source.provider, connection_id: source.connection_id, scope: source.scope,
        binding_id: source.binding_id, generation: 1, revision: 1 })),
    };
    expect(isPipelinePublished(result, job)).toBe(selection !== 'legacy');
    expect(isPipelinePublished(result, { ...job, receipt: { ...job.receipt, content_digest: 'c'.repeat(64) } })).toBe(false);
    expect(isPipelinePublished(result, { ...job, selected_sources: job.selected_sources.map(source => ({ ...source, revision: 2 })) })).toBe(false);
    await expect(getPipelineHistory(response.product_id, response.project_id, response.window.start, response.window.end,
      undefined, undefined, ['foreign-binding'])).rejects.toThrow('does not match');
    if (selection === 'legacy') {
      expect(await getPipelineHistory(response.product_id, response.project_id, response.window.start, response.window.end)).toEqual(response);
      vi.mocked(apiClient.get).mockResolvedValue({ ...response, coverage: { ...response.coverage, sources: response.coverage.sources.map(source =>
        ({ ...source, input_receipts: [{ content_digest: 'b'.repeat(64), batch_id: null }] })) } });
      await expect(getPipelineHistory(response.product_id, response.project_id, response.window.start, response.window.end)).rejects.toThrow('does not match');
    }
  });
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
  it('accepts GitHub attempt lineage from a pipeline API page and rejects mismatched attempts', async () => {
    const row = historyAsgi.single.items[0];
    const nativeId = 'github:GithubRun:connection-0:42:91:2';
    const github = { ...historyAsgi.single,
      coverage: { ...historyAsgi.single.coverage, sources: [{ ...historyAsgi.single.coverage.sources[0], provider: 'github', scope: '42' }] },
      items: [{ ...row, provider: 'github', native_id: nativeId, original_status: 'completed', original_result: 'failure',
        source_ref: { ...row.source_ref, record_id: nativeId, run_id: '91', run_attempt: 2 } }] };
    vi.mocked(apiClient.get).mockResolvedValue(github);
    expect(await getPipelineHistory(github.product_id, github.project_id, github.window.start, github.window.end,
      undefined, undefined, ['binding-0'])).toEqual(github);
    vi.mocked(apiClient.get).mockResolvedValue({ ...github, items: [{ ...github.items[0],
      source_ref: { ...github.items[0].source_ref, run_attempt: 1 } }] });
    await expect(getPipelineHistory(github.product_id, github.project_id, github.window.start, github.window.end))
      .rejects.toThrow('does not match');
  });
  it('requires selected coverage and repeats requested binding IDs exactly', async () => {
    vi.mocked(apiClient.get).mockResolvedValue(history);
    expect(await getPipelineHistory('p', 'j', history.window.start, history.window.end, undefined, undefined, ['binding'])).toEqual(history);
    const url = new URL(vi.mocked(apiClient.get).mock.calls[0][0], 'http://localhost');
    expect(url.searchParams.getAll('binding_id')).toEqual(['binding']);
    await expect(getPipelineHistory('p', 'j', history.window.start, history.window.end, undefined, undefined, ['other'])).rejects.toThrow('does not match');
    await expect(getPipelineHistory('p', 'j', history.window.start, history.window.end, undefined, undefined, ['binding', 'binding'])).rejects.toThrow('distinct');
  });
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
  it('accepts the normalized response verified by the real ASGI preparation route', async () => {
    vi.mocked(apiClient.get).mockResolvedValue(preparationAsgi);
    expect(await preparePipelineSources('product', 'project', ['jenkins-binding', 'gitlab-binding'])).toEqual(preparationAsgi);
    expect(preparationAsgi.sources.map(source => source.consent.state)).toEqual(['absent', 'absent']);
  });
  it('prepares single and repeated-provider sets and rejects invalid selections before API calls', async () => {
    const single = { ...preparation, sources: [preparation.sources[1]] };
    vi.mocked(apiClient.get).mockResolvedValue(single);
    expect(await preparePipelineSources('p', 'j', ['jenkins-binding'])).toEqual(single);
    const twoGitlab = { ...preparation, sources: [preparation.sources[0],
      { ...preparation.sources[0], binding_id: 'second-gitlab' }] };
    vi.mocked(apiClient.get).mockResolvedValue(twoGitlab);
    expect(await preparePipelineSources('p', 'j', ['gitlab-binding', 'second-gitlab'])).toEqual(twoGitlab);
    expect(new URL(vi.mocked(apiClient.get).mock.calls.at(-1)![0], 'http://localhost').searchParams.getAll('binding_id'))
      .toEqual(['gitlab-binding', 'second-gitlab']);
    const calls = vi.mocked(apiClient.get).mock.calls.length;
    for (const ids of [[], ['gitlab-binding', 'gitlab-binding'], Array.from({ length: 21 }, (_, index) => `source-${index}`)]) {
      await expect(preparePipelineSources('p', 'j', ids)).rejects.toThrow('distinct pipeline sources');
    }
    expect(vi.mocked(apiClient.get).mock.calls).toHaveLength(calls);
    const granted = { ...twoGitlab, refresh: { state: 'ready', reason: null }, sources: twoGitlab.sources.map((source, index) =>
      ({ ...source, consent: { state: 'usable', grant_id: `grant-${index}`, expires_at: '2026-11-02T13:00:00Z' } })) };
    expect(pipelineJobRequest(granted as never, history.window.start).body.grant_ids).toEqual(['grant-0', 'grant-1']);
    expect(pipelineJobRequest({ ...granted, sources: [granted.sources[0]] } as never, history.window.start).body.grant_ids).toEqual(['grant-0']);
  });

  it('accepts the ASGI provider order when selected IDs have a different lexical order', async () => {
    vi.mocked(apiClient.get).mockResolvedValue(preparation);
    expect(await preparePipelineSources('p', 'j', ['jenkins-binding', 'gitlab-binding'])).toEqual(preparation);
    vi.mocked(apiClient.get).mockResolvedValue({ ...preparation, sources: [preparation.sources[0], preparation.sources[0]] });
    await expect(preparePipelineSources('p', 'j', ['jenkins-binding', 'gitlab-binding'])).rejects.toThrow('does not match');
  });

  it('matches every receipt and rejects duplicate or extra coverage for repeated providers', () => {
    const selected_sources = [
      { tool: 'gitlab', connection_id: 'first', scope: 'repo-one', binding_id: 'first', generation: 1, revision: 1 },
      { tool: 'gitlab', connection_id: 'second', scope: 'repo-two', binding_id: 'second', generation: 1, revision: 1 },
    ];
    const job = { state: 'succeeded', receipt: { content_digest: 'batch-one' }, selected_sources };
    const sources = selected_sources.map(source => ({ provider: source.tool, connection_id: source.connection_id, scope: source.scope,
      binding_id: source.binding_id, binding_generation: source.generation, binding_revision: source.revision,
      input_receipts: [{ content_digest: 'batch-one', batch_id: null }] }));
    const published = { ...history, coverage: { ...history.coverage, sources } };
    expect(isPipelinePublished(published as never, job as never)).toBe(true);
    expect(isPipelinePublished({ ...published, coverage: { ...published.coverage, sources: [sources[0]] } } as never, job as never)).toBe(false);
    expect(isPipelinePublished({ ...published, coverage: { ...published.coverage, sources: [sources[0], { ...sources[1], input_receipts: [] }] } } as never, job as never)).toBe(false);
    expect(isPipelinePublished({ ...published, coverage: { ...published.coverage, sources: [sources[0], sources[0]] } } as never, job as never)).toBe(false);
  });
  it('sends exactly two selected bindings and rejects foreign preparation', async () => {
    vi.mocked(apiClient.get).mockResolvedValue(preparation);
    expect(await preparePipelineSources('p', 'j', ['gitlab-binding', 'jenkins-binding'])).toEqual(preparation);
    const url = new URL(vi.mocked(apiClient.get).mock.calls[0][0], 'http://localhost');
    expect(url.pathname).toBe('/engineering-insights/v1/projects/j/pipeline-sources');
    expect(url.searchParams.getAll('binding_id')).toEqual(['gitlab-binding', 'jenkins-binding']);
    expect(url.searchParams.get('product_id')).toBe('p');
    vi.mocked(apiClient.get).mockResolvedValue({ ...preparation, project_id: 'foreign' });
    await expect(preparePipelineSources('p', 'j', ['gitlab-binding', 'jenkins-binding'])).rejects.toThrow('Pipeline preparation does not match');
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
