import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, within, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import ProductInsights from '@/pages/products/ProductInsights';
import { getInsightEvents, getInsightSourcesStatus } from '@/services/insightsEvents';
import { createPipelineGrant, createPipelineJob, getBusinessContextEvidence, getPipelineHistory, getPipelineJob, getStoryEvidence, getStoryTrace, preparePipelineSources } from '@/services/engineeringInsights';
import { getProduct, getSharedProductProfile, listSourceBindings, verifySourceBinding } from '@/services/products';
import traceOracle from '../../fixtures/story-trace-oracle.json';

vi.mock('@/services/insightsEvents', () => ({ getInsightEvents: vi.fn(), getInsightSourcesStatus: vi.fn() }));

const auth = vi.hoisted(() => ({ user: { id: 'owner', orgId: 'tenant' } }));
vi.mock('@/hooks/useAuth', () => ({ useAuth: () => ({ user: auth.user }) }));
vi.mock('@/services/engineeringInsights', async original => ({ ...await original<typeof import('@/services/engineeringInsights')>(),
  getBusinessContextEvidence: vi.fn(), getPipelineHistory: vi.fn(), getStoryTrace: vi.fn(), getStoryEvidence: vi.fn(), preparePipelineSources: vi.fn(), createPipelineGrant: vi.fn(), createPipelineJob: vi.fn(), getPipelineJob: vi.fn() }));
vi.mock('@/services/products', async original => ({ ...await original<typeof import('@/services/products')>(), listSourceBindings: vi.fn(), getSharedProductProfile: vi.fn(), getProduct: vi.fn(), verifySourceBinding: vi.fn() }));
const evidence = { schema_version: 'results/1.0', view: 'business_context', product_id: 'product', project_id: 'project', as_of: new Date().toISOString(), dataset_version: 'dataset-one', mapping_versions: ['mapping-one'], coverage: 'complete', work_count: 7, cost_by_currency: { USD: '18.50' }, contexts: [{ subject_ref: { record_id: 'story-one', record_type: 'story', record_revision: '4' } }], next_cursor: null } as const;
const history = { schema_version: 'pipeline-history/1.0', product_id: 'product', project_id: 'project', dataset_version: 'dataset-one', as_of: '2026-11-02T12:00:00Z', window: { start: '', end: '' },
  coverage: { status: 'complete', reasons: [], sources: [{ provider: 'gitlab', connection_id: 'connection', scope: 'team/repo', binding_id: 'binding', binding_generation: 1, binding_revision: 1, input_receipts: [{ content_digest: 'receipt', batch_id: null }] }], refresh: null },
  items: [{ provider: 'gitlab', source_name: 'Build pipeline', native_id: 'run-one', url: 'https://gitlab.example.test/jobs/1', started_at: '2026-11-01T10:00:00Z', finished_at: null, duration_seconds: null, status: 'finished', result: 'success', original_status: 'passed', original_result: null,
    source_ref: { tenant_id: 'tenant', project_id: 'project', source_connection_id: 'connection', record_type: 'cicd_pipelines', record_id: 'run-one', record_revision: 'r1' } }], next_cursor: 'next-cursor' } as const;
const bindings = { items: [
  { id: 'gitlab-binding', project_id: 'project', status: 'healthy', selection: { provider: 'gitlab', namespace: 'team', kind: 'repository', native_id: 'repo' } },
  { id: 'jenkins-binding', project_id: 'project', status: 'healthy', selection: { provider: 'jenkins', namespace: 'team', kind: 'job', native_id: 'build' } },
] };
const ready = { schema_version: 'pipeline-preparation-v1', product_id: 'product', project_id: 'project', profile_revision: 4, generated_at: '2026-11-21T00:00:00Z',
  cell: { id: 'cell', consumer: 'consumer' }, sources: [
    { provider: 'gitlab', label: 'GitLab team/repo', binding_id: 'gitlab-binding', binding_generation: 1, binding_revision: 2, status: 'healthy', consent: { state: 'usable', grant_id: 'gitlab-grant', expires_at: new Date(Date.now() + 3600000).toISOString() } },
    { provider: 'jenkins', label: 'Jenkins build', binding_id: 'jenkins-binding', binding_generation: 3, binding_revision: 4, status: 'healthy', consent: { state: 'usable', grant_id: 'jenkins-grant', expires_at: new Date(Date.now() + 3600000).toISOString() } },
  ], refresh: { state: 'ready', reason: null } } as const;
const completedJob = { job_id: 'job-one', tenant_id: 'tenant', product_id: 'product', project_id: 'project', cell_id: 'cell', created_at: '2026-11-21T00:00:00Z', state: 'succeeded', receipt: { content_digest: 'expected-digest' }, selected_sources: [
  { tool: 'gitlab', connection_id: 'connection', scope: 'team/repo', binding_id: 'gitlab-binding', generation: 1, revision: 2 },
  { tool: 'jenkins', connection_id: 'jenkins-connection', scope: 'team/build', binding_id: 'jenkins-binding', generation: 3, revision: 4 },
] } as const;
const publishedHistory = { ...history, dataset_version: 'dataset-two', next_cursor: null,
  items: [{ ...history.items[0], source_name: 'Published pipeline' }], coverage: { ...history.coverage, sources: [
    { provider: 'gitlab', connection_id: 'connection', scope: 'team/repo', binding_id: 'gitlab-binding', binding_generation: 1, binding_revision: 2, input_receipts: [{ content_digest: 'expected-digest', batch_id: null }] },
    { provider: 'jenkins', connection_id: 'jenkins-connection', scope: 'team/build', binding_id: 'jenkins-binding', binding_generation: 3, binding_revision: 4, input_receipts: [{ content_digest: 'expected-digest', batch_id: null }] },
  ] } } as const;
function preparationFor(state: 'usable' | 'absent' | 'expired' | 'revoked' | 'stale') {
  const refresh = state === 'usable' ? { state: 'ready', reason: null }
    : state === 'absent' || state === 'expired' ? { state: 'consent_required', reason: 'collection_consent_required' }
      : { state: 'blocked', reason: state === 'revoked' ? 'consent_revoked' : 'stale_source_or_profile' };
  return { ...ready, sources: [{ ...ready.sources[0], status: state === 'stale' ? 'stale' : 'healthy',
    consent: { state, grant_id: state === 'usable' ? 'gitlab-grant' : null,
      expires_at: state === 'usable' ? ready.sources[0].consent.expires_at : null } }, ready.sources[1]], refresh };
}
function mount(initialEntry = "/") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[initialEntry]}><ProductInsights productId="product" projectId="project" /></MemoryRouter></QueryClientProvider>);
  return { ...view, client, changeScope: (projectId: string) => view.rerender(<QueryClientProvider client={client}><MemoryRouter><ProductInsights productId="product" projectId={projectId} /></MemoryRouter></QueryClientProvider>),
    changeProduct: (productId: string) => view.rerender(<QueryClientProvider client={client}><MemoryRouter><ProductInsights productId={productId} projectId="project" /></MemoryRouter></QueryClientProvider>) };
}
beforeEach(() => { auth.user = { id: 'owner', orgId: 'tenant' }; vi.resetAllMocks(); vi.mocked(listSourceBindings).mockResolvedValue(bindings); vi.mocked(getProduct).mockResolvedValue({ revision: 4 } as never); vi.mocked(verifySourceBinding).mockResolvedValue({ operation_id: 'verify-1', status: 'succeeded', coverage: 'complete' }); vi.mocked(preparePipelineSources).mockResolvedValue(ready as never); vi.mocked(getBusinessContextEvidence).mockResolvedValue(evidence as never); vi.mocked(getPipelineHistory).mockResolvedValue(history as never); });
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllEnvs(); vi.unstubAllGlobals(); });

describe('Product Insights', () => {

  it('opens DORA from its URL and removes it when switching views with the keyboard', async () => {
    vi.mocked(getSharedProductProfile).mockResolvedValue({ resources: [], environments: [] } as never);
    vi.mocked(getInsightEvents).mockResolvedValue({ items: [], sources: [], event_types: [], next_cursor: null } as never);
    vi.mocked(getInsightSourcesStatus).mockResolvedValue({ enabled: true, sources: [] } as never);
    mount('/products/product/projects/project/insights?view=dora');
    const dora = screen.getByRole('tab', { name: 'DORA metrics' });
    expect(dora).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('region', { name: 'DORA metrics' })).toBeVisible();
    dora.focus();
    fireEvent.keyDown(dora, { key: 'End' });
    expect(screen.getByRole('tab', { name: 'Activity stream' })).toHaveFocus();
    expect(screen.queryByRole('region', { name: 'DORA metrics' })).not.toBeInTheDocument();
    expect(await screen.findByRole('region', { name: 'Received Insights events' })).toBeVisible();
    fireEvent.keyDown(screen.getByRole('tab', { name: 'Activity stream' }), { key: 'ArrowRight' });
    expect(screen.getByRole('tab', { name: 'Overview' })).toHaveFocus();
  });
  it('opens the shared Deliveries view directly from its URL', async () => {
    vi.mocked(getInsightEvents).mockResolvedValue({ items: [], next_cursor: null } as never);
    mount('/products/product/projects/project/insights?view=deliveries');
    expect(screen.getByRole('tab', { name: 'Deliveries' })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('region', { name: 'Project deliveries' })).toBeVisible();
    await waitFor(() => expect(getInsightEvents).toHaveBeenCalled());
    expect(screen.queryByRole('button', { name: 'Pipeline history' })).not.toBeInTheDocument();
  });
  it('keeps the optional story reader off without changing the existing pipeline control', () => {
    mount();
    expect(screen.queryByRole('button', { name: 'Story trace' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Pipeline history' })).toBeVisible();
    expect(listSourceBindings).not.toHaveBeenCalled();
    expect(getStoryTrace).not.toHaveBeenCalled();
  });
  it('keeps an expired repository visible and verifies it before a story read', async () => {
    vi.stubEnv('VITE_INSIGHTS_STORY_TRACE_ENABLED', 'true');
    const repository = { id: 'github', project_id: 'project', status: 'degraded',
      selection: { provider: 'github', namespace: 'example', kind: 'repository', native_id: '42', connection_ref: { kind: 'github_installation', id: 'source-a' } } };
    vi.mocked(listSourceBindings).mockResolvedValueOnce({ items: [repository] } as never)
      .mockResolvedValue({ items: [{ ...repository, status: 'healthy' }] } as never);
    vi.mocked(getStoryTrace).mockRejectedValue({ status: 409, error: { code: 'snapshot_pending' } });
    mount();
    await userEvent.click(screen.getByRole('button', { name: 'Story trace' }));
    expect(await screen.findByRole('option', { name: /Recheck needed/ })).toBeVisible();
    await userEvent.selectOptions(screen.getByLabelText('Repository'), 'github');
    await userEvent.type(screen.getByLabelText('Issue number'), '3');
    await userEvent.click(screen.getByRole('button', { name: 'Show delivery' }));
    await waitFor(() => expect(getStoryTrace).toHaveBeenCalled());
    expect(verifySourceBinding).toHaveBeenCalledWith('product', 'project', 'github', 4);
    expect(vi.mocked(verifySourceBinding).mock.invocationCallOrder[0]).toBeLessThan(vi.mocked(getStoryTrace).mock.invocationCallOrder[0]);
  });
  it('does not read story evidence after repository verification is denied', async () => {
    vi.stubEnv('VITE_INSIGHTS_STORY_TRACE_ENABLED', 'true');
    vi.mocked(listSourceBindings).mockResolvedValue({ items: [{ id: 'github', status: 'degraded', selection: {
      provider: 'github', kind: 'repository', native_id: '42', connection_ref: { id: 'source-a' } } }] } as never);
    vi.mocked(verifySourceBinding).mockRejectedValue({ status: 403 });
    mount();
    await userEvent.click(screen.getByRole('button', { name: 'Story trace' }));
    await userEvent.selectOptions(await screen.findByLabelText('Repository'), 'github');
    await userEvent.type(screen.getByLabelText('Issue number'), '3');
    await userEvent.click(screen.getByRole('button', { name: 'Show delivery' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not verify repository access');
    expect(getStoryTrace).not.toHaveBeenCalled();
  });
  it('hides a previously loaded story when repository verification is later denied', async () => {
    vi.stubEnv('VITE_INSIGHTS_STORY_TRACE_ENABLED', 'true');
    vi.mocked(listSourceBindings).mockResolvedValue({ items: [{ ...bindings.items[0], status: 'healthy',
      selection: { provider: 'github', namespace: 'example', kind: 'repository', native_id: '42',
        connection_ref: { kind: 'installation', id: 'source-a' } } }] } as never);
    vi.mocked(getStoryTrace).mockResolvedValue({ dataset_version: 'old-revision', nodes: [], gaps: [], freshness: {},
      accounting_by_currency_and_basis: {}, next_cursor: null } as never);
    mount();
    await userEvent.click(screen.getByRole('button', { name: 'Story trace' }));
    await userEvent.selectOptions(await screen.findByLabelText('Repository'), bindings.items[0].id);
    await userEvent.type(screen.getByLabelText('Issue number'), '3');
    const read = screen.getByRole('button', { name: 'Show delivery' });
    await userEvent.click(read);
    await userEvent.click(await screen.findByText('Technical evidence and downloads'));
    expect(screen.getByText(/Dataset old-revision/)).toBeVisible();
    vi.mocked(verifySourceBinding).mockRejectedValueOnce({ status: 403 });
    await userEvent.click(read);
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not verify repository access');
    expect(screen.queryByText(/Dataset old-revision/)).not.toBeInTheDocument();
    expect(getStoryTrace).toHaveBeenCalledTimes(1);
  });
  it.each([
    [409, 'snapshot_pending', 'Story snapshot pending.'],
    [409, 'stale_cursor', 'Story cursor stale. Read the story again.'],
    [429, 'capacity_exceeded', 'Story trace exceeds the read limit.'],
  ])('explains story status %s (%s) without presenting empty success', async (status, code, message) => {
    vi.stubEnv('VITE_INSIGHTS_STORY_TRACE_ENABLED', 'true');
    vi.mocked(listSourceBindings).mockResolvedValue({ items: [{ ...bindings.items[0], status: 'healthy',
      selection: { provider: 'github', namespace: 'example', kind: 'repository', native_id: '42',
        connection_ref: { kind: 'installation', id: 'source-a' } } }] } as never);
    vi.mocked(getStoryTrace).mockRejectedValueOnce({ status, error: { code } });
    mount();
    await userEvent.click(screen.getByRole('button', { name: 'Story trace' }));
    await userEvent.selectOptions(await screen.findByLabelText('Repository'), bindings.items[0].id);
    await userEvent.type(screen.getByLabelText('Issue number'), '3');
    await userEvent.click(screen.getByRole('button', { name: 'Show delivery' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(message);
    expect(screen.queryByText(/No admitted story records in this window/)).not.toBeInTheDocument();
  });
  it('retries pending stories and refreshes loaded evidence from the first page', async () => {
    vi.stubEnv('VITE_INSIGHTS_STORY_TRACE_ENABLED', 'true');
    vi.mocked(listSourceBindings).mockResolvedValue({ items: [{ ...bindings.items[0], status: 'healthy',
      selection: { provider: 'github', namespace: 'example', kind: 'repository', native_id: '42',
        connection_ref: { kind: 'installation', id: 'source-a' } } }] } as never);
    const trace = { dataset_version: 'revision-one', nodes: [], gaps: [], freshness: {}, accounting_by_currency_and_basis: {}, next_cursor: 'next-page' };
    vi.mocked(getStoryTrace).mockRejectedValueOnce({ status: 409, error: { code: 'snapshot_pending' } })
      .mockResolvedValueOnce(trace as never)
      .mockResolvedValueOnce({ ...trace, dataset_version: 'revision-two' } as never)
      .mockResolvedValueOnce({ ...trace, dataset_version: 'page-two', next_cursor: null } as never)
      .mockResolvedValueOnce({ ...trace, dataset_version: 'revision-three' } as never);
    mount();
    await userEvent.click(screen.getByRole('button', { name: 'Story trace' }));
    await userEvent.selectOptions(await screen.findByLabelText('Repository'), bindings.items[0].id);
    await userEvent.type(screen.getByLabelText('Issue number'), '3');
    const read = screen.getByRole('button', { name: 'Show delivery' });
    await userEvent.click(read);
    expect(await screen.findByRole('alert')).toHaveTextContent('Story snapshot pending.');
    await userEvent.click(read);
    await userEvent.click(await screen.findByText('Technical evidence and downloads'));
    expect(screen.getByText(/revision-one/)).toBeVisible();
    await userEvent.click(read);
    await userEvent.click(await screen.findByText('Technical evidence and downloads'));
    expect(screen.getByText(/revision-two/)).toBeVisible();
    expect(getStoryTrace).toHaveBeenCalledTimes(3);
    await userEvent.click(screen.getByRole('button', { name: 'Next story events' }));
    await userEvent.click(await screen.findByText('Technical evidence and downloads'));
    expect(screen.getByText(/page-two/)).toBeVisible();
    expect(vi.mocked(getStoryTrace).mock.calls[3][5]).toBe('next-page');
    await userEvent.click(read);
    await userEvent.click(await screen.findByText('Technical evidence and downloads'));
    expect(screen.getByText(/revision-three/)).toBeVisible();
    expect(getStoryTrace).toHaveBeenCalledTimes(5);
    expect(vi.mocked(getStoryTrace).mock.calls[4][5]).toBeUndefined();
    await userEvent.type(screen.getByLabelText('Issue number'), '4');
    expect(getStoryTrace).toHaveBeenCalledTimes(5);
    expect(screen.queryByText(/revision-three/)).not.toBeInTheDocument();
  });
  it('reads a qualified story only after selection and displays native evidence dates and revisions', async () => {
    vi.stubEnv('VITE_INSIGHTS_STORY_TRACE_ENABLED', 'true');
    vi.mocked(listSourceBindings).mockResolvedValue({ items: [{ ...bindings.items[0], status: 'healthy',
      selection: { provider: 'github', namespace: 'example', kind: 'repository', native_id: '42',
        connection_ref: { kind: 'installation', id: 'source-a' } } }] } as never);
    vi.mocked(getStoryTrace).mockResolvedValue({ schema_version: 'story-trace/1.0', product_id: 'product', project_id: 'project',
      dataset_version: 'dataset-one', dependencies: ['source-a', 'adp.delivery'],
      subject_ref: { source_connection_id: 'source-a', source_system: 'github', source_scope: '42', native_number: '3' },
      nodes: [{ tenant_id: 'tenant', project_id: 'project', source_connection_id: 'source-a', record_type: 'story_issue',
        record_id: traceOracle.story_issue, record_revision: '2026-11-21T14:03:00Z',
        event_time: '2025-09-01T01:00:00Z', historical_membership: 'unknown', reviewed_sha: 'reviewed-sha' },
      { tenant_id: 'tenant', project_id: 'project', source_connection_id: 'adp.delivery', record_type: 'native_run_report',
        record_id: traceOracle.native_run, record_revision: 'native-revision', event_time: '2026-11-21T14:03:00Z',
        payload: { attempt: 1, terminal_receipt: { outcome: 'failed' } } },
      { tenant_id: 'tenant', project_id: 'project', source_connection_id: 'source-a', record_type: 'source_evidence',
        record_id: traceOracle.coverage_report, record_revision: 'ci-revision', event_time: '2026-11-01T10:00:00Z',
        report: { artifact_id: 'coverage-report', version_id: 'v1', sha256: traceOracle.coverage_sha256 }, evidence_token: 'admitted-token',
        coverage: traceOracle.coverage },
      { tenant_id: 'tenant', project_id: 'project', source_connection_id: 'adp.delivery', record_type: 'deployment_attempt',
        record_id: traceOracle.deployment_attempt, record_revision: 'deploy-revision', event_time: '2026-11-21T14:03:00Z',
        deployment_id: 'deploy-1', outcome: 'unknown', receipt_sha256: 'b'.repeat(64) }],
      edges: [], freshness: { published_at: '2026-11-22T01:00:00Z', source_observed_at: '2026-11-21T00:00:00Z' },
      gaps: ['earlier_body_unavailable', 'report_missing'], accounting_by_currency_and_basis: { USD: {
        metered: { known_subtotal: '1.35', complete: false }, settled: { known_subtotal: '0.00', complete: true },
      } }, next_cursor: null } as never);
    mount();
    expect(getStoryTrace).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: 'Story trace' }));
    await userEvent.selectOptions(await screen.findByLabelText('Repository'), bindings.items[0].id);
    await userEvent.type(screen.getByLabelText('Issue number'), '3');
    expect(getStoryTrace).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: 'Show delivery' }));
    await userEvent.click(await screen.findByText('Technical evidence and downloads'));
    expect(screen.getByText(/story_issue · github:42:story_issue:100/)).toBeVisible();
    await userEvent.click(screen.getByText(/story_issue · github:42:story_issue:100/));
    expect(screen.getByText(/Reviewed SHA: reviewed-sha/)).toBeVisible();
    expect(screen.getByText(/Missing: earlier_body_unavailable/)).toBeVisible();
    expect(screen.getByText(/USD · metered: 1.35 known · Total unknown/)).toBeVisible();
    expect(screen.getByText(/USD · settled: 0.00 known/)).toBeVisible();
    expect(screen.getByText(/Source observed: 2026-11-21T00:00:00Z · Aggregated: Unknown · Published: 2026-11-22T01:00:00Z/)).toBeVisible();
    await userEvent.click(screen.getByText(/native_run_report · run_report:run-1/));
    expect(screen.getByText(/Developer\/reviewer attempt 1 · Outcome: failed/)).toBeVisible();
    await userEvent.click(screen.getByText(/source_evidence · coverage-run\/2\/job-tests\/coverage-report/));
    expect(screen.getByText(/Admitted report: coverage-report · SHA-256/)).toBeVisible();
    expect(screen.getByText('Code coverage: 8/10')).toBeVisible();
    await userEvent.click(screen.getByText(/deployment_attempt · deploy-1\/deploy-action/));
    expect(screen.getByText(/Deployment attempt: deploy-1 · Outcome: unknown · Receipt SHA-256:/)).toBeVisible();
    const createUrl = vi.fn(() => 'blob:admitted-report');
    const revokeUrl = vi.fn();
    vi.stubGlobal('URL', Object.assign(class extends URL {}, { createObjectURL: createUrl, revokeObjectURL: revokeUrl }));
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    vi.mocked(getStoryEvidence).mockResolvedValueOnce(new Blob(['admitted report']));
    await userEvent.click(screen.getByRole('button', { name: 'Download admitted report' }));
    await waitFor(() => expect(revokeUrl).toHaveBeenCalledWith('blob:admitted-report'));
    expect(createUrl).toHaveBeenCalledOnce();
    vi.mocked(getStoryEvidence).mockRejectedValueOnce({ status: 403 });
    await userEvent.click(screen.getByRole('button', { name: 'Download admitted report' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Report access denied.');
    expect(screen.queryByText(/Admitted report: coverage-report · SHA-256/)).not.toBeInTheDocument();
    expect(getStoryEvidence).toHaveBeenCalledWith('product', 'project',
      { source_connection_id: 'source-a', source_system: 'github', source_scope: '42', native_number: '3' },
      expect.any(String), expect.any(String), undefined, expect.objectContaining({ evidence_token: 'admitted-token' }));
    expect(getStoryTrace).toHaveBeenCalledWith('product', 'project',
      { source_connection_id: 'source-a', source_system: 'github', source_scope: '42', native_number: '3' },
      expect.any(String), expect.any(String), undefined, expect.any(AbortSignal));
  });
  it('prepares a GitHub-only source and shows run, attempt, result and original state', async () => {
    const githubBinding = { ...bindings.items[0], id: 'github-binding',
      selection: { provider: 'github', namespace: 'example-org', kind: 'repository', native_id: '42' } };
    vi.mocked(listSourceBindings).mockResolvedValue({ items: [githubBinding] });
    vi.mocked(preparePipelineSources).mockResolvedValue({ ...ready, sources: [{ ...ready.sources[0],
      provider: 'github', label: 'GitHub example-org/ci-repo', binding_id: 'github-binding' }] } as never);
    const nativeId = 'github:GithubRun:connection:42:91:2';
    vi.mocked(getPipelineHistory).mockResolvedValue({ ...history,
      coverage: { ...history.coverage, sources: [{ ...history.coverage.sources[0], provider: 'github', scope: '42', binding_id: 'github-binding' }] },
      items: [{ ...history.items[0], provider: 'github', native_id: nativeId, status: 'DONE', result: 'FAILURE',
        original_status: 'completed', original_result: 'failure', source_ref: { ...history.items[0].source_ref,
          record_id: nativeId, run_id: '91', run_attempt: 2 } }] } as never);
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    expect(await screen.findByRole('checkbox', { name: 'github source example-org/42' })).toBeChecked();
    expect(await screen.findByText('GitHub run 91 · Attempt 2')).toBeVisible();
    expect(screen.getByText(/Result: FAILURE.*Original status: completed.*Original result: failure/)).toBeVisible();
    expect(preparePipelineSources).toHaveBeenCalledWith('product', 'project', ['github-binding'], expect.any(AbortSignal));
  });
  it('automatically prepares and refreshes the sole Jenkins source', async () => {
    vi.mocked(listSourceBindings).mockResolvedValue({ items: [bindings.items[1]] });
    vi.mocked(preparePipelineSources).mockResolvedValue({ ...ready, sources: [ready.sources[1]] } as never);
    vi.mocked(createPipelineJob).mockResolvedValue({ job_id: 'jenkins-job', tenant_id: 'tenant', state: 'pending' });
    vi.mocked(getPipelineJob).mockResolvedValue({ ...completedJob, state: 'pending', receipt: null } as never);
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    expect(await screen.findByRole('checkbox', { name: 'jenkins source team/build' })).toBeChecked();
    expect(preparePipelineSources).toHaveBeenCalledWith('product', 'project', ['jenkins-binding'], expect.any(AbortSignal));
    await userEvent.click(await screen.findByRole('button', { name: 'Refresh pipelines' }));
    await waitFor(() => expect(createPipelineJob).toHaveBeenCalledWith('product', 'project', expect.objectContaining({
      body: expect.objectContaining({ grant_ids: ['jenkins-grant'] }),
    }), expect.any(AbortSignal)));
    expect(getPipelineHistory).toHaveBeenCalledWith('product', 'project', expect.any(String), expect.any(String), undefined,
      expect.any(AbortSignal), ['jenkins-binding']);
  });
  it('prepares and refreshes one Jenkins or two GitLab bindings without requiring the other provider', async () => {
    const second = { ...bindings.items[0], id: 'other-gitlab', selection: { ...bindings.items[0].selection, native_id: 'other-repo' } };
    vi.mocked(listSourceBindings).mockResolvedValue({ items: [bindings.items[0], second] });
    vi.mocked(preparePipelineSources).mockImplementation(async (_productId, _projectId, ids) => ({ ...ready,
      sources: ids.map(id => ({ ...ready.sources[0], binding_id: id, consent: { ...ready.sources[0].consent, grant_id: `grant-${id}` } })) }) as never);
    vi.mocked(createPipelineJob).mockResolvedValue({ job_id: 'job-one', tenant_id: 'tenant', state: 'pending' });
    vi.mocked(getPipelineJob).mockResolvedValue({ ...completedJob, state: 'pending', receipt: null } as never);
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    expect(screen.queryByRole('button', { name: 'Refresh pipelines' })).not.toBeInTheDocument();
    await userEvent.click(await screen.findByRole('checkbox', { name: 'gitlab source team/repo' }));
    await userEvent.click(screen.getByRole('checkbox', { name: 'gitlab source team/other-repo' }));
    expect(await screen.findByRole('button', { name: 'Refresh pipelines' })).toBeEnabled();
    expect(preparePipelineSources).toHaveBeenLastCalledWith('product', 'project', ['gitlab-binding', 'other-gitlab'], expect.any(AbortSignal));
    await userEvent.click(screen.getByRole('button', { name: 'Refresh pipelines' }));
    await waitFor(() => expect(createPipelineJob).toHaveBeenCalledWith('product', 'project', expect.objectContaining({
      body: expect.objectContaining({ grant_ids: ['grant-gitlab-binding', 'grant-other-gitlab'] }),
    }), expect.any(AbortSignal)));
    expect(getPipelineHistory).toHaveBeenCalledWith('product', 'project', expect.any(String), expect.any(String), undefined, expect.any(AbortSignal), ['gitlab-binding', 'other-gitlab']);
  });

  it('clears one Product’s rows and cursors before reading a second Product', async () => {
    const view = mount();
    await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    expect(await screen.findByText(/Build pipeline/)).toBeVisible();
    let release!: (value: typeof history) => void;
    vi.mocked(getPipelineHistory).mockImplementationOnce(() => new Promise(resolve => { release = resolve; }) as never);
    await userEvent.click(screen.getByRole('button', { name: 'Next pipelines' }));
    await waitFor(() => expect(release).toBeDefined());
    const signal = vi.mocked(getPipelineHistory).mock.calls.at(-1)![5];
    vi.mocked(getPipelineHistory).mockResolvedValue({ ...history, product_id: 'other-product', items: [], next_cursor: null } as never);
    view.changeProduct('other-product');
    expect(signal?.aborted).toBe(true);
    expect(screen.queryByText(/Build pipeline/)).not.toBeInTheDocument();
    await act(async () => release(history));
    expect(await screen.findByText(/No pipeline records in this window/)).toBeVisible();
    expect(getPipelineHistory).toHaveBeenLastCalledWith('other-product', 'project', expect.any(String), expect.any(String), undefined,
      expect.any(AbortSignal), ['gitlab-binding', 'jenkins-binding']);
    expect(view.client.getQueryCache().findAll({ queryKey: ['pipeline-history', 'tenant', 'owner', 'product', 'project'] })).toHaveLength(0);
  });
  it.each(['usable', 'absent', 'expired', 'revoked', 'stale'] as const)('maps %s preparation consent to its allowed action', async state => {
    vi.mocked(listSourceBindings).mockResolvedValue(bindings); vi.mocked(getProduct).mockResolvedValue({ revision: 4 } as never); vi.mocked(verifySourceBinding).mockResolvedValue({ operation_id: 'verify-1', status: 'succeeded', coverage: 'complete' });
    vi.mocked(preparePipelineSources).mockResolvedValue(preparationFor(state) as never);
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    expect(await screen.findByText(new RegExp(`GitLab team/repo.*consent ${state}`))).toBeVisible();
    if (state === 'usable') expect(screen.getByRole('button', { name: 'Refresh pipelines' })).toBeEnabled();
    else if (state === 'absent' || state === 'expired') {
      expect(screen.getByText(new RegExp(`missing or expired for GitLab team/repo`))).toBeVisible();
      expect(screen.getByRole('button', { name: 'Authorize collection for selected sources' })).toBeEnabled();
      expect(screen.queryByRole('button', { name: 'Refresh pipelines' })).not.toBeInTheDocument();
    } else {
      expect(screen.getByText(state === 'revoked' ? /consent was revoked/ : /sources or consent are stale/)).toBeVisible();
      expect(screen.getByRole('button', { name: 'Recheck selected sources' })).toBeVisible();
      expect(screen.getByRole('link', { name: 'Review Product source setup' })).toHaveAttribute('href', '/products/product/projects/project#product-connections');
      expect(screen.queryByRole('button', { name: 'Authorize collection for selected sources' })).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Refresh pipelines' })).not.toBeInTheDocument();
    }
    expect(createPipelineGrant).not.toHaveBeenCalled();
    expect(createPipelineJob).not.toHaveBeenCalled();
  });

  it.each(['disabled', 'runtime_unavailable'] as const)('explains %s without offering a collection mutation', async reason => {
    vi.mocked(listSourceBindings).mockResolvedValue(bindings); vi.mocked(getProduct).mockResolvedValue({ revision: 4 } as never); vi.mocked(verifySourceBinding).mockResolvedValue({ operation_id: 'verify-1', status: 'succeeded', coverage: 'complete' });
    vi.mocked(preparePipelineSources).mockResolvedValue({ ...preparationFor('absent'), cell: null,
      sources: preparationFor('absent').sources.map(source => ({ ...source, consent: { state: 'absent', grant_id: null, expires_at: null } })),
      refresh: { state: 'blocked', reason } } as never);
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    expect(await screen.findByText(reason === 'disabled' ? /refresh is disabled in this deployment/ : /No eligible collection runtime/)).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Authorize collection for selected sources' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Refresh pipelines' })).not.toBeInTheDocument();
    expect(createPipelineGrant).not.toHaveBeenCalled();
    expect(createPipelineJob).not.toHaveBeenCalled();
  });

  it('never presents empty stale or incomplete coverage as confirmed no pipelines', async () => {
    vi.mocked(getPipelineHistory).mockResolvedValue({ ...history, items: [], next_cursor: null,
      coverage: { ...history.coverage, status: 'stale' } } as never);
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    expect(await screen.findByText(/records are unavailable for this window while coverage is stale/)).toBeVisible();
    expect(screen.queryByText(/No pipeline records/)).not.toBeInTheDocument();
    vi.mocked(getPipelineHistory).mockResolvedValue({ ...history, items: [], next_cursor: null,
      coverage: { ...history.coverage, status: 'incomplete' } } as never);
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'History window' }), '1');
    expect(await screen.findByText(/records are unavailable for this window while coverage is incomplete/)).toBeVisible();
    expect(screen.queryByText(/No pipeline records/)).not.toBeInTheDocument();
  });

  it('blocks revoked or stale rechecks and requires confirmation before renewing expired consent', async () => {
    vi.mocked(listSourceBindings).mockResolvedValue(bindings); vi.mocked(getProduct).mockResolvedValue({ revision: 4 } as never); vi.mocked(verifySourceBinding).mockResolvedValue({ operation_id: 'verify-1', status: 'succeeded', coverage: 'complete' });
    vi.mocked(preparePipelineSources).mockResolvedValueOnce(preparationFor('revoked') as never)
      .mockResolvedValueOnce(preparationFor('stale') as never).mockResolvedValueOnce(preparationFor('expired') as never)
      .mockResolvedValue(ready as never);
    vi.mocked(createPipelineGrant).mockResolvedValue({ id: 'gitlab-grant', expires_at: new Date(Date.now() + 3600000).toISOString() });
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    expect(await screen.findByText(/consent was revoked/)).toBeVisible();
    await userEvent.click(screen.getByRole('button', { name: 'Recheck selected sources' }));
    expect(await screen.findByText(/sources or consent are stale/)).toBeVisible();
    await userEvent.click(screen.getByRole('button', { name: 'Recheck selected sources' }));
    expect(await screen.findByText(/consent expired/)).toBeVisible();
    expect(createPipelineGrant).not.toHaveBeenCalled();
    expect(createPipelineJob).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: 'Authorize collection for selected sources' }));
    expect(createPipelineGrant).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: 'Confirm collection consent' }));
    await waitFor(() => expect(createPipelineGrant).toHaveBeenCalledWith('product', 'project', expect.objectContaining({
      body: { binding_id: 'gitlab-binding', binding_generation: 1, binding_revision: 2, cell_id: 'cell', consumer: 'consumer', purpose: 'collection' },
      profileRevision: 4, key: expect.any(String) }), expect.any(AbortSignal)));
    expect(await screen.findByRole('button', { name: 'Refresh pipelines' })).toBeVisible();
    expect(createPipelineGrant).toHaveBeenCalledTimes(1);
    expect(createPipelineJob).not.toHaveBeenCalled();
  });

  it('stops a rejected grant and reprepares instead of silently retrying or collecting', async () => {
    vi.mocked(listSourceBindings).mockResolvedValue(bindings); vi.mocked(getProduct).mockResolvedValue({ revision: 4 } as never); vi.mocked(verifySourceBinding).mockResolvedValue({ operation_id: 'verify-1', status: 'succeeded', coverage: 'complete' });
    vi.mocked(preparePipelineSources).mockResolvedValueOnce(preparationFor('expired') as never)
      .mockResolvedValue(preparationFor('stale') as never);
    vi.mocked(createPipelineGrant).mockRejectedValue({ status: 409, detail: { code: 'stale_source_or_profile' } });
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    await userEvent.click(await screen.findByRole('button', { name: 'Authorize collection for selected sources' }));
    await userEvent.click(screen.getByRole('button', { name: 'Confirm collection consent' }));
    expect(await screen.findByText(/sources or consent are stale/)).toBeVisible();
    expect(screen.getByRole('alert')).toHaveTextContent('stale_source_or_profile');
    expect(screen.queryByRole('button', { name: 'Retry the same grant request' })).not.toBeInTheDocument();
    expect(createPipelineGrant).toHaveBeenCalledTimes(1);
    expect(createPipelineJob).not.toHaveBeenCalled();
  });

  it('does not infer empty history or collect when preparation is unavailable', async () => {
    vi.mocked(listSourceBindings).mockResolvedValue(bindings); vi.mocked(getProduct).mockResolvedValue({ revision: 4 } as never); vi.mocked(verifySourceBinding).mockResolvedValue({ operation_id: 'verify-1', status: 'succeeded', coverage: 'complete' });
    vi.mocked(preparePipelineSources).mockRejectedValue({ status: 503 });
    vi.mocked(getPipelineHistory).mockRejectedValue({ status: 503 });
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    expect(await screen.findByRole('button', { name: 'Retry preparation' })).toBeVisible();
    expect(await screen.findByText('Pipeline history is not available right now.')).toBeVisible();
    expect(screen.queryByText(/No pipeline records/)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Refresh pipelines' })).not.toBeInTheDocument();
    expect(createPipelineGrant).not.toHaveBeenCalled();
    expect(createPipelineJob).not.toHaveBeenCalled();
  });

  it('discards a delayed page, cursor and old refresh status on Project and actor changes', async () => {
    const view = mount();
    await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    expect(await screen.findByText(/Build pipeline/)).toBeVisible();
    let release!: (value: typeof history) => void;
    vi.mocked(getPipelineHistory).mockImplementationOnce(() => new Promise(resolve => { release = resolve; }) as never);
    await userEvent.click(screen.getByRole('button', { name: 'Next pipelines' }));
    await waitFor(() => expect(release).toBeDefined());
    const oldSignal = vi.mocked(getPipelineHistory).mock.calls.at(-1)![5];
    vi.mocked(getPipelineHistory).mockResolvedValue({ ...history, project_id: 'other-project', items: [], next_cursor: null } as never);
    view.changeScope('other-project');
    expect(screen.queryByText(/Build pipeline/)).not.toBeInTheDocument();
    expect(oldSignal?.aborted).toBe(true);
    await act(async () => release(history));
    expect(screen.queryByText(/Build pipeline/)).not.toBeInTheDocument();
    expect(await screen.findByText(/No pipeline records in this window/)).toBeVisible();
    expect(getPipelineHistory).toHaveBeenLastCalledWith('product', 'other-project', expect.any(String), expect.any(String), undefined, expect.any(AbortSignal), ['gitlab-binding', 'jenkins-binding']);
    expect(view.client.getQueryCache().findAll({ queryKey: ['pipeline-history', 'tenant', 'owner', 'product', 'project'] })).toHaveLength(0);
    const readsBeforeActorSwitch = vi.mocked(getPipelineHistory).mock.calls.length;
    auth.user = { id: 'other-actor', orgId: 'tenant' };
    view.changeScope('other-project');
    expect(screen.queryByText(/No pipeline records in this window/)).not.toBeInTheDocument();
    await waitFor(() => expect(getPipelineHistory).toHaveBeenCalledTimes(readsBeforeActorSwitch + 1));
    expect(view.client.getQueryCache().findAll({ queryKey: ['pipeline-history', 'tenant', 'owner', 'product', 'other-project'] })).toHaveLength(0);
  });

  it('cancels a delayed source page and discards its cursor when the source selection changes', async () => {
    vi.mocked(listSourceBindings).mockResolvedValue({ items: [...bindings.items,
      { ...bindings.items[0], id: 'alternate-gitlab', selection: { ...bindings.items[0].selection, native_id: 'other-repo' } }] });
    vi.mocked(preparePipelineSources).mockResolvedValue(ready as never);
    mount();
    await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    await userEvent.click(await screen.findByRole('checkbox', { name: 'gitlab source team/repo' }));
    await userEvent.click(screen.getByRole('checkbox', { name: 'jenkins source team/build' }));
    expect(await screen.findByText(/Build pipeline/)).toBeVisible();
    let release!: (value: typeof history) => void;
    vi.mocked(getPipelineHistory).mockImplementationOnce(() => new Promise(resolve => { release = resolve; }) as never);
    await userEvent.click(screen.getByRole('button', { name: 'Next pipelines' }));
    await waitFor(() => expect(release).toBeDefined());
    const oldSignal = vi.mocked(getPipelineHistory).mock.calls.at(-1)![5];
    vi.mocked(getPipelineHistory).mockResolvedValue({ ...history, items: [], next_cursor: null } as never);
    await userEvent.click(screen.getByRole('checkbox', { name: 'gitlab source team/other-repo' }));
    expect(oldSignal?.aborted).toBe(true);
    await act(async () => release(history));
    expect(await screen.findByText(/No pipeline records in this window/)).toBeVisible();
    expect(screen.queryByText(/Build pipeline/)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Next pipelines' })).toBeDisabled();
    expect(getPipelineHistory).toHaveBeenLastCalledWith('product', 'project', expect.any(String), expect.any(String), undefined, expect.any(AbortSignal), ['alternate-gitlab', 'gitlab-binding', 'jenkins-binding']);
  });

  it('clears old rows, cursor and in-flight refresh when polling loses access', async () => {
    vi.mocked(listSourceBindings).mockResolvedValue(bindings); vi.mocked(getProduct).mockResolvedValue({ revision: 4 } as never); vi.mocked(verifySourceBinding).mockResolvedValue({ operation_id: 'verify-1', status: 'succeeded', coverage: 'complete' });
    vi.mocked(preparePipelineSources).mockResolvedValue(ready as never);
    vi.mocked(createPipelineJob).mockResolvedValue({ job_id: 'job-one', tenant_id: 'tenant', state: 'pending' });
    vi.mocked(getPipelineJob).mockRejectedValue({ status: 403 });
    const view = mount();
    await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    expect(await screen.findByText(/Build pipeline/)).toBeVisible();
    await userEvent.click(await screen.findByRole('button', { name: 'Refresh pipelines' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('unavailable for this scope or current access');
    expect(screen.queryByText(/Build pipeline/)).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Next pipelines' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Check existing job again' })).not.toBeInTheDocument();
    expect(view.client.getQueryCache().findAll({ queryKey: ['pipeline-history', 'tenant', 'owner', 'product', 'project'] }).every(entry => entry.state.data === undefined)).toBe(true);
    expect(createPipelineJob).toHaveBeenCalledTimes(1);
  });

  it('shows scoped schema rows, UTC window, nullable fields and opaque pagination', async () => {
    mount();
    expect(getPipelineHistory).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    expect(await screen.findByText(/Build pipeline/)).toBeVisible();
    expect(screen.getByRole('link', { name: 'Open source pipeline' })).toHaveAttribute('href', 'https://gitlab.example.test/jobs/1');
    expect(screen.getByText(/Finished: Unavailable · Duration: Unavailable/)).toBeVisible();
    expect(screen.getByText(/Original status: passed · Original result: Unavailable/)).toBeVisible();
    expect(screen.getByText(/Coverage: complete · Last published:/)).toBeVisible();
    expect(screen.getByText(/UTC window:.*Z to .*Z/)).toBeVisible();
    const firstCall = vi.mocked(getPipelineHistory).mock.calls[0];
    expect(firstCall).toEqual(['product', 'project', expect.any(String), expect.any(String), undefined, expect.any(AbortSignal), ['gitlab-binding', 'jenkins-binding']]);
    await userEvent.click(screen.getByRole('button', { name: 'Next pipelines' }));
    await waitFor(() => expect(getPipelineHistory).toHaveBeenCalledWith('product', 'project', firstCall[2], firstCall[3], 'next-cursor', expect.any(AbortSignal), ['gitlab-binding', 'jenkins-binding']));
    await userEvent.selectOptions(screen.getByLabelText('History window'), '1');
    await waitFor(() => expect(getPipelineHistory).toHaveBeenLastCalledWith('product', 'project', expect.any(String), firstCall[3], undefined, expect.any(AbortSignal), ['gitlab-binding', 'jenkins-binding']));
  });

  it('keeps complete empty coverage distinct from failed refresh and unsafe links', async () => {
    vi.mocked(getPipelineHistory).mockResolvedValue({ ...history, items: [], next_cursor: null } as never);
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    expect(await screen.findByText(/No pipeline records in this window. Coverage: complete/)).toBeVisible();
    vi.mocked(getPipelineHistory).mockResolvedValue({ ...history, items: [{ ...history.items[0], url: 'javascript:alert(1)' }], coverage: { ...history.coverage, status: 'stale', refresh: { state: 'failed', content_digest: null, reason: 'source_unavailable' } } } as never);
    await userEvent.click(screen.getByRole('button', { name: 'Check latest pipelines' }));
    expect(await screen.findByText(/Latest refresh failed: source_unavailable/)).toBeVisible();
    expect(screen.getByText(/Source link unavailable/)).toBeVisible();
    expect(screen.queryByRole('link', { name: 'Open source pipeline' })).not.toBeInTheDocument();
  });

  it('connects explicit refresh to one native job and waits for its exact source and receipt publication', async () => {
    vi.mocked(listSourceBindings).mockResolvedValue(bindings); vi.mocked(getProduct).mockResolvedValue({ revision: 4 } as never); vi.mocked(verifySourceBinding).mockResolvedValue({ operation_id: 'verify-1', status: 'succeeded', coverage: 'complete' });
    vi.mocked(preparePipelineSources).mockResolvedValue(ready as never);
    vi.mocked(createPipelineJob).mockResolvedValue({ job_id: 'job-one', tenant_id: 'tenant', state: 'pending' });
    const selected_sources = [
      { tool: 'gitlab', connection_id: 'connection', scope: 'team/repo', binding_id: 'gitlab-binding', generation: 1, revision: 2 },
      { tool: 'jenkins', connection_id: 'jenkins-connection', scope: 'team/build', binding_id: 'jenkins-binding', generation: 3, revision: 4 },
    ];
    vi.mocked(getPipelineJob).mockResolvedValue({ job_id: 'job-one', tenant_id: 'tenant', product_id: 'product', project_id: 'project', cell_id: 'cell', created_at: '2026-11-21T00:00:00Z', state: 'succeeded', receipt: { content_digest: 'expected-digest' }, selected_sources } as never);
    const matching = { ...history, coverage: { ...history.coverage, sources: [
      { provider: 'gitlab', connection_id: 'connection', scope: 'team/repo', binding_id: 'gitlab-binding', binding_generation: 1, binding_revision: 2, input_receipts: [{ content_digest: 'expected-digest', batch_id: null }] },
      { provider: 'jenkins', connection_id: 'jenkins-connection', scope: 'team/build', binding_id: 'jenkins-binding', binding_generation: 3, binding_revision: 4, input_receipts: [{ content_digest: 'expected-digest', batch_id: null }] },
    ] } };
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    const refresh = await screen.findByRole('button', { name: 'Refresh pipelines' });
    vi.mocked(getPipelineHistory).mockResolvedValue(matching as never);
    await userEvent.click(refresh);
    expect(createPipelineJob).toHaveBeenCalledTimes(1);
    expect(createPipelineJob).toHaveBeenCalledWith('product', 'project', expect.objectContaining({ body: { grant_ids: ['gitlab-grant', 'jenkins-grant'], cutoff: expect.any(String), page_size: 100, page_limit: 5 }, profileRevision: 4, key: expect.any(String) }), expect.any(AbortSignal));
    expect(createPipelineGrant).not.toHaveBeenCalled();
    expect(await screen.findByText('Matching pipeline publication is available.')).toBeVisible();
    expect(getPipelineJob).toHaveBeenCalledWith('product', 'project', 'job-one', expect.any(AbortSignal));
    expect(createPipelineJob).toHaveBeenCalledTimes(1);
  });

  it('retries an ambiguous admission with the identical job payload, revision and key', async () => {
    vi.mocked(listSourceBindings).mockResolvedValue(bindings); vi.mocked(getProduct).mockResolvedValue({ revision: 4 } as never); vi.mocked(verifySourceBinding).mockResolvedValue({ operation_id: 'verify-1', status: 'succeeded', coverage: 'complete' });
    vi.mocked(preparePipelineSources).mockResolvedValue(ready as never);
    vi.mocked(createPipelineJob).mockRejectedValueOnce(new Error('response lost')).mockResolvedValueOnce({ job_id: 'job-one', tenant_id: 'tenant', state: 'pending' });
    vi.mocked(getPipelineJob).mockResolvedValue({ job_id: 'job-one', tenant_id: 'tenant', product_id: 'product', project_id: 'project', cell_id: 'cell', created_at: '2026-11-21T00:00:00Z', state: 'pending', receipt: null } as never);
    const mounted = mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    const refresh = await screen.findByRole('button', { name: 'Refresh pipelines' });
    await userEvent.click(refresh);
    expect(await screen.findByRole('alert')).toHaveTextContent('Retry the same request');
    expect(refresh).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Check latest pipelines' })).toBeDisabled();
    await userEvent.click(screen.getByRole('button', { name: 'Retry the same job request' }));
    await waitFor(() => expect(getPipelineJob).toHaveBeenCalledTimes(1));
    expect(vi.mocked(createPipelineJob).mock.calls).toHaveLength(2);
    expect(vi.mocked(createPipelineJob).mock.calls[1].slice(0, 3)).toEqual(vi.mocked(createPipelineJob).mock.calls[0].slice(0, 3));
    expect(vi.mocked(createPipelineJob).mock.calls[1][2]).toBe(vi.mocked(createPipelineJob).mock.calls[0][2]);
    expect(createPipelineGrant).not.toHaveBeenCalled();
    mounted.unmount();
  });

  it('bounds collection polling at 30 minutes and checks the existing job without submitting a second one', async () => {
    vi.mocked(listSourceBindings).mockResolvedValue(bindings); vi.mocked(getProduct).mockResolvedValue({ revision: 4 } as never); vi.mocked(verifySourceBinding).mockResolvedValue({ operation_id: 'verify-1', status: 'succeeded', coverage: 'complete' });
    vi.mocked(preparePipelineSources).mockResolvedValue(ready as never);
    vi.mocked(createPipelineJob).mockResolvedValue({ job_id: 'job-one', tenant_id: 'tenant', state: 'pending' });
    const pendingJob = { job_id: 'job-one', tenant_id: 'tenant', product_id: 'product', project_id: 'project', cell_id: 'cell', created_at: '2026-11-21T00:00:00Z', state: 'pending', receipt: null };
    vi.mocked(getPipelineJob).mockResolvedValue(pendingJob as never);
    const scheduled: Array<() => void> = [];
    const realSetTimeout = globalThis.setTimeout;
    vi.spyOn(globalThis, 'setTimeout').mockImplementation((callback, delay, ...args) => {
      if (delay === 5000) { scheduled.push(callback as () => void); return 1 as unknown as ReturnType<typeof setTimeout>; }
      return realSetTimeout(callback, delay, ...args);
    });
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    await userEvent.click(await screen.findByRole('button', { name: 'Refresh pipelines' }));
    await waitFor(() => expect(scheduled).toHaveLength(1));
    expect(globalThis.setTimeout).toHaveBeenCalledWith(expect.any(Function), 5000);
    const admittedAt = Date.now();
    vi.spyOn(Date, 'now').mockReturnValue(admittedAt + 30 * 60000 + 1000);
    act(() => scheduled.shift()!());
    expect(await screen.findByRole('button', { name: 'Check existing job again' })).toBeVisible();
    expect(getPipelineJob).toHaveBeenCalledTimes(1);
    expect(createPipelineJob).toHaveBeenCalledTimes(1);
    await userEvent.click(screen.getByRole('button', { name: 'Check existing job again' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Collection is still pending');
    expect(getPipelineJob).toHaveBeenCalledTimes(2);
    expect(createPipelineJob).toHaveBeenCalledTimes(1);
  });

  it('keeps a newer but mismatched publication pending, then stops after two minutes', async () => {
    vi.mocked(listSourceBindings).mockResolvedValue(bindings); vi.mocked(getProduct).mockResolvedValue({ revision: 4 } as never); vi.mocked(verifySourceBinding).mockResolvedValue({ operation_id: 'verify-1', status: 'succeeded', coverage: 'complete' });
    vi.mocked(preparePipelineSources).mockResolvedValue(ready as never);
    vi.mocked(createPipelineJob).mockResolvedValue({ job_id: 'job-one', tenant_id: 'tenant', state: 'pending' });
    vi.mocked(getPipelineJob).mockResolvedValue({ job_id: 'job-one', tenant_id: 'tenant', product_id: 'product', project_id: 'project', cell_id: 'cell', created_at: '2026-11-21T00:00:00Z', state: 'succeeded', receipt: { content_digest: 'expected' }, selected_sources: [
      { tool: 'gitlab', connection_id: 'connection', scope: 'team/repo', binding_id: 'gitlab-binding', generation: 1, revision: 2 },
      { tool: 'jenkins', connection_id: 'jenkins-connection', scope: 'team/job', binding_id: 'jenkins-binding', generation: 3, revision: 4 },
    ] } as never);
    const published = { ...history, as_of: '2026-11-21T12:00:00Z', coverage: { ...history.coverage, sources: [
      { provider: 'gitlab', connection_id: 'connection', scope: 'team/repo', binding_id: 'gitlab-binding', binding_generation: 1, binding_revision: 2, input_receipts: [{ content_digest: 'previous', batch_id: null }] },
      { provider: 'jenkins', connection_id: 'jenkins-connection', scope: 'team/job', binding_id: 'jenkins-binding', binding_generation: 3, binding_revision: 4, input_receipts: [{ content_digest: 'previous', batch_id: null }] },
    ] } };
    vi.mocked(getPipelineHistory).mockResolvedValue(published as never);
    const scheduled: Array<() => void> = [];
    const realSetTimeout = globalThis.setTimeout;
    vi.spyOn(globalThis, 'setTimeout').mockImplementation((callback, delay, ...args) => {
      if (delay === 5000) { scheduled.push(callback as () => void); return 1 as unknown as ReturnType<typeof setTimeout>; }
      return realSetTimeout(callback, delay, ...args);
    });
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    await userEvent.click(await screen.findByRole('button', { name: 'Refresh pipelines' }));
    await waitFor(() => expect(scheduled).toHaveLength(1));
    expect(screen.getByText(/Collection succeeded; waiting for matching source and receipt publication/)).toBeVisible();
    expect(screen.queryByText('Matching pipeline publication is available.')).not.toBeInTheDocument();
    const publishingAt = Date.now();
    vi.spyOn(Date, 'now').mockReturnValue(publishingAt + 2 * 60000 + 1000);
    act(() => scheduled.shift()!());
    expect(await screen.findByRole('button', { name: 'Check existing job again' })).toBeVisible();
    expect(createPipelineJob).toHaveBeenCalledTimes(1);
    expect(getPipelineHistory).toHaveBeenCalledTimes(2);
    vi.mocked(getPipelineHistory).mockResolvedValue({ ...published, coverage: { ...published.coverage, sources: published.coverage.sources.map(source =>
      ({ ...source, input_receipts: [{ content_digest: 'expected', batch_id: null }] })) } } as never);
    await userEvent.click(screen.getByRole('button', { name: 'Check existing job again' }));
    expect(await screen.findByText('Matching pipeline publication is available.')).toBeVisible();
    expect(createPipelineJob).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['collection', 30 * 60000], ['grant expiry', 60000], ['publication', 2 * 60000],
  ] as const)('aborts a stalled %s read at its deadline and discards a late response', async (phase, duration) => {
    const now = Date.now();
    vi.mocked(listSourceBindings).mockResolvedValue(bindings); vi.mocked(getProduct).mockResolvedValue({ revision: 4 } as never); vi.mocked(verifySourceBinding).mockResolvedValue({ operation_id: 'verify-1', status: 'succeeded', coverage: 'complete' });
    vi.mocked(preparePipelineSources).mockResolvedValue((phase === 'grant expiry' ? { ...ready, sources: ready.sources.map(source =>
      ({ ...source, consent: { ...source.consent, expires_at: new Date(now + duration).toISOString() } })) } : ready) as never);
    vi.mocked(createPipelineJob).mockResolvedValue({ job_id: 'job-one', tenant_id: 'tenant', state: 'pending' });
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    const refresh = await screen.findByRole('button', { name: 'Refresh pipelines' });
    let finishRead!: () => void;
    if (phase === 'publication') {
      vi.mocked(getPipelineJob).mockResolvedValue(completedJob as never);
      vi.mocked(getPipelineHistory).mockImplementation(() => new Promise(resolve => { finishRead = () => resolve(publishedHistory as never); }));
    } else vi.mocked(getPipelineJob).mockImplementation(() => new Promise(resolve => { finishRead = () => resolve(completedJob as never); }));
    vi.useFakeTimers();
    vi.setSystemTime(now);
    await act(async () => { fireEvent.click(refresh); });
    const signal = phase === 'publication' ? vi.mocked(getPipelineHistory).mock.calls.at(-1)![5]! : vi.mocked(getPipelineJob).mock.calls.at(-1)![3]!;
    await act(async () => { await vi.advanceTimersByTimeAsync(duration - 1); });
    expect(screen.queryByRole('button', { name: 'Check existing job again' })).not.toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(screen.getByRole('button', { name: 'Check existing job again' })).toBeEnabled();
    expect(signal.aborted).toBe(true);
    await act(async () => { finishRead(); });
    expect(screen.getByRole('button', { name: 'Check existing job again' })).toBeEnabled();
    expect(screen.queryByText('Matching pipeline publication is available.')).not.toBeInTheDocument();
    expect(getPipelineJob).toHaveBeenCalledTimes(1);
    expect(getPipelineHistory).toHaveBeenCalledTimes(phase === 'publication' ? 2 : 1);
    expect(createPipelineJob).toHaveBeenCalledTimes(1);
  });

  it.each(['automatic', 'manual'] as const)('restarts history at page one after %s publication confirmation', async mode => {
    vi.mocked(listSourceBindings).mockResolvedValue(bindings); vi.mocked(getProduct).mockResolvedValue({ revision: 4 } as never); vi.mocked(verifySourceBinding).mockResolvedValue({ operation_id: 'verify-1', status: 'succeeded', coverage: 'complete' });
    vi.mocked(preparePipelineSources).mockResolvedValue(ready as never);
    vi.mocked(createPipelineJob).mockResolvedValue({ job_id: 'job-one', tenant_id: 'tenant', state: 'pending' });
    vi.mocked(getPipelineJob).mockResolvedValue(completedJob as never);
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    await screen.findByRole('button', { name: 'Refresh pipelines' });
    await userEvent.click(screen.getByRole('button', { name: 'Next pipelines' }));
    await waitFor(() => expect(screen.getByRole('button', { name: 'Previous pipelines' })).toBeEnabled());
    expect(vi.mocked(getPipelineHistory).mock.calls.at(-1)![4]).toBe('next-cursor');
    vi.mocked(getPipelineHistory).mockClear().mockImplementation(async (_product, _project, _start, _end, cursor) => {
      if (cursor) throw { status: 409, detail: { code: 'dataset_changed' } };
      return publishedHistory as never;
    });
    if (mode === 'manual') vi.mocked(getPipelineJob).mockResolvedValue({ ...completedJob, state: 'pending', receipt: null } as never);
    vi.useFakeTimers();
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Refresh pipelines' })); });
    if (mode === 'manual') {
      await act(async () => { await vi.advanceTimersByTimeAsync(30 * 60000); });
      vi.mocked(getPipelineJob).mockResolvedValue(completedJob as never);
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Check existing job again' })); });
    }
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByText('Matching pipeline publication is available.')).toBeVisible();
    expect(screen.getByText(/Published pipeline/)).toBeVisible();
    expect(screen.getByRole('button', { name: 'Previous pipelines' })).toBeDisabled();
    expect(screen.queryByRole('button', { name: 'Retry history' })).not.toBeInTheDocument();
    expect(vi.mocked(getPipelineHistory).mock.calls.every(call => call[4] === undefined)).toBe(true);
    expect(createPipelineJob).toHaveBeenCalledTimes(1);
  });

  it.each(['automatic', 'manual'] as const)('keeps confirmed %s publication when an older background history read finishes', async mode => {
    vi.mocked(listSourceBindings).mockResolvedValue(bindings); vi.mocked(getProduct).mockResolvedValue({ revision: 4 } as never); vi.mocked(verifySourceBinding).mockResolvedValue({ operation_id: 'verify-1', status: 'succeeded', coverage: 'complete' });
    vi.mocked(preparePipelineSources).mockResolvedValue(ready as never);
    vi.mocked(createPipelineJob).mockResolvedValue({ job_id: 'job-one', tenant_id: 'tenant', state: 'pending' });
    vi.mocked(getPipelineJob).mockResolvedValue({ ...completedJob, state: 'pending', receipt: null } as never);
    const view = mount();
    await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    const refresh = await screen.findByRole('button', { name: 'Refresh pipelines' });
    expect(screen.getByText(/Build pipeline/)).toBeVisible();
    vi.useFakeTimers();
    if (mode === 'manual') {
      await act(async () => { fireEvent.click(refresh); });
      await act(async () => { await vi.advanceTimersByTimeAsync(30 * 60000); });
    }
    const queryKey = ['pipeline-history', 'tenant', 'owner', 'product', 'project'];
    const cachedHistory = view.client.getQueryCache().find({ queryKey, exact: false })!;
    let finishRead!: () => void;
    vi.mocked(getPipelineHistory).mockImplementationOnce(() => new Promise(resolve => { finishRead = () => resolve(history as never); }))
      .mockResolvedValue(publishedHistory as never);
    await act(async () => { void view.client.refetchQueries({ queryKey }); });
    const signal = vi.mocked(getPipelineHistory).mock.calls.at(-1)![5]!;
    expect(cachedHistory.state.fetchStatus).toBe('fetching');
    vi.mocked(getPipelineJob).mockResolvedValue(completedJob as never);
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: mode === 'manual' ? 'Check existing job again' : 'Refresh pipelines' })); });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByText('Matching pipeline publication is available.')).toBeVisible();
    expect(screen.getByText(/Published pipeline/)).toBeVisible();
    expect(cachedHistory.state.data).toEqual(publishedHistory);
    await act(async () => { finishRead(); });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(screen.getByText(/Published pipeline/)).toBeVisible();
    expect(screen.queryByText(/Build pipeline/)).not.toBeInTheDocument();
    expect(cachedHistory.state.data).toEqual(publishedHistory);
    expect(signal.aborted).toBe(true);
    expect(createPipelineJob).toHaveBeenCalledTimes(1);
  });

  it.each(['window', 'source'] as const)('clears a pending manual check when the history %s changes', async selection => {
    vi.mocked(listSourceBindings).mockResolvedValue({ items: [...bindings.items,
      { ...bindings.items[0], id: 'other-gitlab', selection: { ...bindings.items[0].selection, native_id: 'other-repo' } }] });
    vi.mocked(preparePipelineSources).mockResolvedValue(ready as never);
    vi.mocked(createPipelineJob).mockResolvedValue({ job_id: 'job-one', tenant_id: 'tenant', state: 'pending' });
    vi.mocked(getPipelineJob).mockResolvedValue(completedJob as never);
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    fireEvent.click(await screen.findByRole('checkbox', { name: 'gitlab source team/repo' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'jenkins source team/build' }));
    const refresh = await screen.findByRole('button', { name: 'Refresh pipelines' });
    vi.useFakeTimers();
    await act(async () => { fireEvent.click(refresh); });
    await act(async () => { await vi.advanceTimersByTimeAsync(2 * 60000); });
    let finishRead!: () => void;
    vi.mocked(getPipelineHistory).mockImplementationOnce(() => new Promise(resolve => { finishRead = () => resolve(publishedHistory as never); }));
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Check existing job again' })); });
    const signal = vi.mocked(getPipelineHistory).mock.calls.at(-1)![5]!;
    expect(screen.getByRole('button', { name: 'Check existing job again' })).toBeDisabled();
    await act(async () => { if (selection === 'window') fireEvent.change(screen.getByRole('combobox', { name: 'History window' }), { target: { value: '1' } });
      else fireEvent.click(screen.getByRole('checkbox', { name: 'gitlab source team/repo' })); });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    expect(signal.aborted).toBe(true);
    if (selection === 'source') {
      expect(screen.queryByRole('button', { name: 'Check existing job again' })).not.toBeInTheDocument();
      expect(screen.queryByText('Matching pipeline publication is available.')).not.toBeInTheDocument();
      return;
    }
    expect(screen.getByRole('button', { name: 'Refresh pipelines' })).toBeEnabled();
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Refresh pipelines' })); });
    await act(async () => { await vi.advanceTimersByTimeAsync(2 * 60000); });
    expect(screen.getByRole('button', { name: 'Check existing job again' })).toBeEnabled();
    await act(async () => { finishRead(); });
    expect(screen.getByRole('button', { name: 'Check existing job again' })).toBeEnabled();
    expect(screen.queryByText('Matching pipeline publication is available.')).not.toBeInTheDocument();
    expect(createPipelineJob).toHaveBeenCalledTimes(2);
  });

  it('does not collect data on navigation, invent metrics or confuse PR cycle time with production delivery', async () => {
    mount();
    expect(getBusinessContextEvidence).not.toHaveBeenCalled();
    expect(listSourceBindings).not.toHaveBeenCalled();
    expect(screen.queryByText(/1.8 days|18 of 24|Example/)).not.toBeInTheDocument();
    await userEvent.click(screen.getAllByRole('button', { name: 'View report' })[0]);
    const dialog = within(screen.getByRole('dialog'));
    expect(dialog.getAllByText('Awaiting metric integration')).toHaveLength(4);
    await userEvent.click(dialog.getAllByRole('button', { name: 'Definition & evidence' })[0]);
    expect(dialog.getByText(/does not measure time to production/)).toBeVisible();
    await userEvent.click(dialog.getByRole('button', { name: '← Back to report' }));
    expect(dialog.getAllByRole('button', { name: 'Definition & evidence' })).toHaveLength(4);
  });

  it('preserves report definitions and published business evidence after inspecting pipelines', async () => {
    mount();
    await userEvent.click(screen.getAllByRole('button', { name: 'View report' })[2]);
    await userEvent.click(screen.getByRole('button', { name: 'Inspect published business-context evidence' }));
    expect(await screen.findByText('dataset-one')).toBeVisible();
    expect(screen.getByText('18.50 USD')).toBeVisible();
    await userEvent.keyboard('{Escape}');
    await userEvent.click(screen.getByRole('button', { name: 'Pipeline history' }));
    expect(await screen.findByText(/Build pipeline/)).toBeVisible();
    await userEvent.click(screen.getAllByRole('button', { name: 'View report' })[0]);
    await userEvent.click(screen.getAllByRole('button', { name: 'Definition & evidence' })[0]);
    expect(screen.getByText(/does not measure time to production/)).toBeVisible();
    expect(screen.getByText('Freshness & coverage')).toBeVisible();
    await userEvent.keyboard('{Escape}');
    await userEvent.click(screen.getAllByRole('button', { name: 'View report' })[2]);
    await userEvent.click(screen.getByRole('button', { name: 'Inspect published business-context evidence' }));
    expect(await screen.findByText('dataset-one')).toBeVisible();
    expect(screen.getByText('Mapped work items')).toBeVisible();
    expect(getBusinessContextEvidence).toHaveBeenCalledTimes(2);
    expect(createPipelineGrant).not.toHaveBeenCalled();
    expect(createPipelineJob).not.toHaveBeenCalled();
  });

  it.each([0, 1, 2])('supports every definition and returning to report %i', async index => {
    mount(); await userEvent.click(screen.getAllByRole('button', { name: 'View report' })[index]);
    const count = screen.getAllByRole('button', { name: 'Definition & evidence' }).length;
    for (let metric = 0; metric < count; metric++) {
      await userEvent.click(screen.getAllByRole('button', { name: 'Definition & evidence' })[metric]);
      expect(screen.getByText('Freshness & coverage')).toBeVisible();
      await userEvent.click(screen.getByRole('button', { name: '← Back to report' }));
    }
    await userEvent.keyboard('{Escape}'); expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('loads saved source bindings on demand and keeps collection status distinct', async () => {
    vi.mocked(listSourceBindings).mockResolvedValue({ items: [{ id: 'binding', project_id: 'project', status: 'healthy', selection: { provider: 'github', kind: 'repository', namespace: 'team', native_id: 'repo' } }] });
    mount(); await userEvent.click(screen.getByRole('button', { name: 'Data sources & coverage' }));
    expect(await screen.findByText(/Analytics collection not reported/)).toBeVisible();
    expect(listSourceBindings).toHaveBeenCalledWith('product', 'project');
    expect(screen.getByRole('link', { name: 'Review product connections' })).toHaveAttribute('href', '/products/product/projects/project#product-connections');
  });

  it('reads scoped published evidence without interpreting mapped work as shipped stories', async () => {
    mount(); await userEvent.click(screen.getAllByRole('button', { name: 'View report' })[2]);
    await userEvent.click(screen.getByRole('button', { name: 'Inspect published business-context evidence' }));
    expect(await screen.findByText('dataset-one')).toBeVisible();
    expect(screen.getByText('Mapped work items')).toBeVisible();
    expect(screen.getByText('18.50 USD')).toBeVisible();
    expect(getBusinessContextEvidence).toHaveBeenCalledWith('product', 'project', expect.any(String), undefined, expect.any(AbortSignal));
    expect(screen.getByRole('button', { name: 'Next records' })).toBeDisabled();
  });

  it.each([[404, 'current access'], [409, 'reconcile and republish'], [501, 'not enabled'], [503, 'Retry']])('provides an actionable %i without displaying cached evidence', async (status, message) => {
    vi.mocked(getBusinessContextEvidence).mockRejectedValue({ status });
    mount(); await userEvent.click(screen.getAllByRole('button', { name: 'View report' })[2]);
    await userEvent.click(screen.getByRole('button', { name: 'Inspect published business-context evidence' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(String(message));
    expect(screen.queryByText('dataset-one')).not.toBeInTheDocument();
    vi.mocked(getBusinessContextEvidence).mockResolvedValue(evidence as never);
    await userEvent.click(screen.getByRole('button', { name: 'Retry evidence' }));
    await waitFor(() => expect(screen.getByText('dataset-one')).toBeVisible());
  });
});
