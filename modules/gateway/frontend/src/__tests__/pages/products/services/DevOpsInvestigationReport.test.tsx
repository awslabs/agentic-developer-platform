import { createHash, webcrypto } from 'node:crypto';
import { StrictMode } from 'react';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import DevOpsInvestigationReport from '@/pages/products/services/DevOpsInvestigationReport';
import type { DevOpsResult } from '@/services/l5Services';

vi.mock('@/services/auth', () => ({ getAccessToken: () => 'offline-token', clearTokens: vi.fn() }));
const scope = { tenant_id: 'tenant', product_id: 'product', project_id: 'project', relationship_revision: '1', owner_id: 'owner' };
const base = '/v1/products/product/projects/project/services/devops';
const fetchMock = vi.fn();
const onAccessDenied = vi.fn();

function fixture(origin: 'adp_submitted' | 'native' = 'adp_submitted', description = 'Investigate the timeout change', journal?: Record<string, unknown>[], recommendations?: Record<string, unknown>[]) {
  const native = { tenant_id: 'tenant', project_id: 'project', source_connection_id: 'connection', record_type: 'devops_execution',
    record_id: 'execution', record_revision: origin === 'native' ? 'execution' : 'task' };
  const task = { agentSpaceId: 'space', executionId: 'execution', taskId: 'task', status: 'COMPLETED', description };
  const evidence = origin === 'native' ? task : { kind: 'devops_investigation', native_job_ref: native, task,
    execution: { agentSpaceId: 'space', executionId: 'execution', executionStatus: 'STOPPED' },
    journal_records: journal ?? [{ agentSpaceId: 'space', executionId: 'execution', recordId: 'record', content: { summary: 'Configuration changed' } }],
    operational_recommendations: recommendations ?? [{ recommendationId: 'recommendation', taskId: 'task', version: 1, title: 'Restore configuration',
      content: { summary: 'Restore the previous timeout' }, priority: 'HIGH', status: 'OPEN' }],
    usage_coverage: { status: 'unavailable', reason: 'Native task API does not expose measured task cost' } };
  const bytes = JSON.stringify(evidence);
  const artifact = { artifact_id: 'readback-result', version: '1', media_type: 'application/json' as const,
    sha256: createHash('sha256').update(bytes).digest('hex'), bytes: Buffer.byteLength(bytes) };
  const result: DevOpsResult = { scope, result_id: 'result', run_id: 'run', revision: 1, service_id: 'devops', origin,
    native_job_ref: native, ...(origin === 'adp_submitted' ? { native_task_id: 'task' } : {}), evidence_ref: artifact,
    finding_count: 0, coverage: 'unknown', coverage_mode: 'native_observation', provider_outcome: 'completed', observed_at: '2026-11-01T00:00:00Z' };
  return { result, evidence, bytes, artifact };
}

function responses(value = fixture()) {
  return [
    new Response(JSON.stringify(value.result), { headers: { ETag: '"1"' } }),
    new Response(JSON.stringify({ artifact: value.artifact, download_path: `${base}/artifacts/readback-result/content`,
      expires_at: new Date(Date.now() + 60000).toISOString() })),
    new Response(value.bytes, { headers: { 'Content-Type': 'application/json', 'X-Adp-Content-Sha256': value.artifact.sha256 } }),
  ];
}
function queue(items: Response[]) { items.forEach(response => fetchMock.mockResolvedValueOnce(response)); }
function props(result = fixture().result) { return { productId: 'product', projectId: 'project', scope, result, onAccessDenied }; }
async function read() { await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Read investigation report' })); }); }

beforeEach(() => {
  vi.resetAllMocks();
  vi.stubGlobal('fetch', fetchMock);
  vi.stubGlobal('crypto', webcrypto);
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('retained DevOps investigation report', () => {
  it.each(['valid', 'lookup', 'lookup-foreign', 'source', 'execution', 'journal', 'legacy', 'verification'])('requires the explicit code-risk contract and its exact source/task/report (%s)', async changed => {
    const value = fixture();
    const pins = { contract: 'aws-code-risk-mr-v1', provider: 'gitlab', repository: 'demo/workload', hostname: 'gitlab.example',
      change_number: 3, requested_depth: 'verification-testing', effective_depth: 'verification-testing',
      base_revision: 'a'.repeat(40), head_revision: 'b'.repeat(40), target_revision: 'a'.repeat(40) };
    const report = { recommendedAction: 'BLOCK', risks: [{ title: 'Retry can repeat a write', description: 'Use a stable idempotency key.' }] };
    const verification = { status: 'unqualified', reason: 'Native tests require qualification.' };
    const native = { ...value.result.native_job_ref, record_type: 'native_job', record_id: 'task', record_revision: 'task' };
    Object.assign(value.result, { native_job_ref: native, native_execution_id: 'execution', code_review: {
      contract: pins.contract, request: pins, recommended_action: 'BLOCK', verification } });
    Object.assign(value.evidence, { kind: changed === 'legacy' ? 'devops_investigation' : 'devops_code_risk_review',
      native_job_ref: native, rubric_version: pins.contract, native_execution_id: 'execution',
      task: { taskId: 'task', ...(changed.startsWith('lookup') ? {} : { executionId: changed === 'execution' ? 'foreign-execution' : 'execution' }), agentSpaceId: 'space',
        taskType: 'RELEASE_READINESS_REVIEW', status: 'COMPLETED' },
      ...(changed.startsWith('lookup') ? { execution_lookup: { agent_space_id: 'space', task_id: 'task', pages: [
        { executions: [], nextToken: 'next-page' },
        { executions: [{ agentSpaceId: changed === 'lookup-foreign' ? 'foreign-space' : 'space', executionId: 'execution', agentSubTask: 'ReleaseReview' }] },
      ] } } : {}),
      review_request: { ...pins, head_revision: changed === 'source' ? 'c'.repeat(40) : pins.head_revision },
      verification: changed === 'verification' ? { status: 'passed' } : verification, recommended_action: 'BLOCK',
      native_report: { record_id: 'native-report', sha256: 'd'.repeat(64), report },
      journal_records: [{ recordId: 'native-report', recordType: 'release_analysis_report', agentSpaceId: 'space',
        executionId: changed === 'journal' ? 'foreign-execution' : 'execution',
        content: { type: 'release_analysis_report', report } }] });
    value.bytes = JSON.stringify(value.evidence);
    value.artifact.sha256 = createHash('sha256').update(value.bytes).digest('hex');
    value.artifact.bytes = Buffer.byteLength(value.bytes);
    queue(responses(value)); render(<DevOpsInvestigationReport {...props(value.result)} />);
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Read code risk review report' })));
    if (!['valid', 'lookup'].includes(changed)) expect(await screen.findByRole('alert')).toHaveTextContent('does not match');
    else {
      expect(await screen.findByText('Use a stable idempotency key.')).toBeVisible();
      expect(screen.getByText('demo/workload MR #3')).toBeVisible();
      expect(screen.getByRole('status')).toHaveTextContent('still require verification');
      expect(screen.getByText('Code risk review summary').closest('details')).toHaveAttribute('open');
    }
  });

  it.each(['valid', 'definition', 'lookup', 'lookup-foreign', 'lookup-execution'])('reads custom reviews only when all native definition and execution pins match (%s)', async changed => {
    const value = fixture();
    const selected = { review_id: 'review', definition_hash: 'd'.repeat(64), native_trigger_id: 'trigger',
      native_asset_ref: { asset_id: 'asset', version: 1, definition_hash: 'd'.repeat(64), prompt_sha256: 'p'.repeat(64) } };
    Object.assign(value.result, { operational_review: selected });
    Object.assign(value.evidence, { kind: 'devops_operational_review', ...selected, native_execution_id: 'execution',
      native_trigger_id: changed === 'definition' ? 'foreign-trigger' : selected.native_trigger_id });
    if (changed.startsWith('lookup')) {
      Object.assign(value.evidence, {
        task: { taskId: 'task', agentSpaceId: 'space', status: 'COMPLETED', description: 'Investigate the timeout change' },
        native_execution_id: changed === 'lookup-execution' ? 'foreign-execution' : 'execution',
        execution_lookup: { agent_space_id: 'space', task_id: 'task', pages: [
          { executions: [], nextToken: 'next-page' },
          { executions: [{ agentSpaceId: changed === 'lookup-foreign' ? 'foreign-space' : 'space', executionId: 'execution', agentSubTask: 'OperationalReview' }] },
        ] },
      });
    }
    value.bytes = JSON.stringify(value.evidence);
    value.artifact.sha256 = createHash('sha256').update(value.bytes).digest('hex');
    value.artifact.bytes = Buffer.byteLength(value.bytes);
    queue(responses(value)); render(<DevOpsInvestigationReport {...props(value.result)} />);
    await act(async () => fireEvent.click(screen.getByRole('button', { name: 'Read operational review report' })));
    if (!['valid', 'lookup'].includes(changed)) expect(await screen.findByRole('alert')).toHaveTextContent('does not match');
    else expect(await screen.findByText('Restore the previous timeout')).toBeVisible();
  });

  it('reads the actual zero-findings investigation through authenticated scoped endpoints and renders human-readable observations', async () => {
    const value = fixture(); queue(responses(value));
    render(<StrictMode><DevOpsInvestigationReport {...props(value.result)} /></StrictMode>);
    expect(fetchMock).not.toHaveBeenCalled();
    await read();
    expect(await screen.findByText('Restore the previous timeout')).toBeInTheDocument();
    expect(screen.getByText('Configuration changed')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Restore configuration' })).toBeInTheDocument();
    expect(screen.getByText('Investigate the timeout change')).toBeInTheDocument();
    expect(screen.getByText('Complete retained evidence').closest('details')).not.toHaveAttribute('open');
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      '/api' + base + '/results/result', '/api' + base + '/artifacts/readback-result', '/api' + base + '/artifacts/readback-result/content',
    ]);
    expect(fetchMock.mock.calls.every(([, options]) => options.method === 'GET' && options.redirect === 'error'
      && options.headers.Authorization === 'Bearer offline-token')).toBe(true);
  });

  it('reads a report when CloudFront compression weakens its revision ETag', async () => {
    const value = fixture(); const replies = responses(value);
    replies[0] = new Response(JSON.stringify(value.result), { headers: { ETag: 'W/"1"' } });
    queue(replies); render(<DevOpsInvestigationReport {...props(value.result)} />); await read();
    expect(await screen.findByText('Restore the previous timeout')).toBeVisible();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it.each(['W/"2"', 'W/"01"', '"1", "2"', '*'])('rejects a different or malformed revision ETag %s', async etag => {
    const value = fixture(); const replies = responses(value);
    replies[0] = new Response(JSON.stringify(value.result), { headers: { ETag: etag } });
    queue(replies); render(<DevOpsInvestigationReport {...props(value.result)} />); await read();
    expect(await screen.findByRole('alert')).toHaveTextContent('selected result changed');
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('supports native-origin evidence without inventing journal observations or recommendations', async () => {
    const value = fixture('native'); queue(responses(value)); render(<DevOpsInvestigationReport {...props(value.result)} />);
    await read();
    expect(await screen.findByText('Investigate the timeout change')).toBeInTheDocument();
    expect(screen.getByText('No journal observations were retained in this report.')).toBeInTheDocument();
    expect(screen.getByText('No operational recommendations were retained in this report.')).toBeInTheDocument();
  });

  it('reads native JSON findings, uses the latest observation and leaves execution internals in collapsed evidence', async () => {
    const value = fixture('adp_submitted', 'Investigate the timeout change', [
      { recordType: 'observation', createdAt: '2026-11-01T00:00:00Z', content: JSON.stringify({
        type: 'observation', id: 'observation', title: 'Earlier finding', analysis: 'Earlier analysis' }) },
      { recordType: 'observation', createdAt: '2026-11-01T00:01:00Z', content: JSON.stringify({
        type: 'observation', id: 'observation', title: 'Recurring timeout', analysis: 'Requests still time out.', signals: [], plan_id: null }) },
      ...['message', 'utilization', 'ui_investigation_summary'].map(recordType => ({ recordType,
        content: JSON.stringify({ title: 'Internal diagnostic', summary: 'Provider execution detail' }) })),
      { recordType: 'investigation_summary_md', content: '## Confirmed findings\n\nTimeouts recur.' },
      { recordType: 'investigation_summary', content: JSON.stringify({ symptoms: ['Duplicate summary'] }) },
      { recordType: 'mitigation_summary_md', content: '## Review the configuration\n\nValidate the suspected cause before changing it.' },
    ]);
    queue(responses(value)); render(<DevOpsInvestigationReport {...props(value.result)} />); await read();
    const summary = await screen.findByText('Investigation observations (1)');
    fireEvent.click(summary);
    expect(screen.getByRole('heading', { name: 'Recurring timeout' })).toBeVisible();
    expect(screen.getByText('Requests still time out.')).toBeVisible();
    expect(screen.queryByRole('heading', { name: 'Earlier finding' })).not.toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Internal diagnostic' })).not.toBeInTheDocument();
    expect(screen.getByText(/Provider execution detail/).closest('details')).not.toHaveAttribute('open');
    expect(screen.getByText('Investigation summary').closest('details')).toHaveAttribute('open');
    expect(screen.getByRole('heading', { name: 'Confirmed findings' })).toBeVisible();
    expect(screen.getByText('Suggested next steps').closest('details')).toHaveAttribute('open');
    expect(screen.getByText('Validate the suspected cause before changing it.')).toBeVisible();
    expect(screen.getByText(/Duplicate summary/).closest('details')).not.toHaveAttribute('open');
  });

  it('shows the question from the real ADP request envelope and keeps request metadata in collapsed evidence', async () => {
    const value = fixture('adp_submitted', JSON.stringify({ question: 'Why did requests time out?', run_id: 'run', idempotency_token: 'request-token' }));
    queue(responses(value)); render(<DevOpsInvestigationReport {...props(value.result)} />); await read();
    expect(await screen.findByText('Why did requests time out?')).toBeVisible();
    expect(screen.getByText(/request-token/).closest('details')).not.toHaveAttribute('open');
    expect(screen.getByText('Restore the previous timeout')).toBeVisible();
  });

  it.each(['json', 'object'])('shows the latest typed AWS final result (%s) as the open summary without duplicate observations or an empty recommendations claim', async format => {
    const narrative = { type: 'investigation_result', text: 'The service is healthy.\n\n## Recommended next actions\n\nReview task redundancy.', internal: 'Not summary text' };
    const value = fixture('adp_submitted', 'Check service health', [
      { recordType: 'investigation_result', createdAt: '2026-11-01T00:00:00Z', content: { type: 'investigation_result', text: 'Older conclusion' } },
      { recordType: 'investigation_result', createdAt: '2026-11-01T00:01:00Z', content: format === 'json' ? JSON.stringify(narrative) : narrative },
      { recordType: 'message', createdAt: '2026-11-01T00:02:00Z', content: { type: 'investigation_result', text: 'Internal message text' } },
      { recordType: 'observation', content: { type: 'observation', title: 'Steady service', analysis: 'One task is running.' } },
    ], []);
    queue(responses(value)); render(<DevOpsInvestigationReport {...props(value.result)} />); await read();
    expect(await screen.findByText('The service is healthy.')).toBeVisible();
    expect(screen.getByText('Investigation summary').closest('details')).toHaveAttribute('open');
    expect(screen.getByText('Review task redundancy.')).toBeVisible();
    expect(screen.getByText('Investigation observations (1)')).toBeInTheDocument();
    expect(screen.queryByText('No operational recommendations were retained in this report.')).not.toBeInTheDocument();
    for (const text of ['Older conclusion', 'Internal message text', 'Not summary text']) {
      expect(screen.getByText(new RegExp(text)).closest('details')).not.toHaveAttribute('open');
    }
  });

  it.each([
    'untyped narrative',
    { type: 'message', text: 'Unexpected message' },
    { type: 'investigation_result', text: 42 },
    { type: 'investigation_result', text: ' ' },
  ])('does not promote a malformed or mismatched final result to the summary: %j', async content => {
    const value = fixture('adp_submitted', 'Check service health', [{ recordType: 'investigation_result', content }], []);
    queue(responses(value)); render(<DevOpsInvestigationReport {...props(value.result)} />); await read();
    expect(await screen.findByText('Check service health')).toBeVisible();
    expect(screen.queryByText('Investigation summary')).not.toBeInTheDocument();
    expect(screen.getByText('Investigation observations (0)')).toBeInTheDocument();
  });

  it('preserves the structured markdown summary when the report also retains a narrative result', async () => {
    const value = fixture('adp_submitted', 'Check service health', [
      { recordType: 'investigation_summary_md', content: '## Confirmed cause\n\nThe timeout is too short.' },
      { recordType: 'investigation_result', content: { type: 'investigation_result', text: 'Narrative also retained' } },
    ]);
    queue(responses(value)); render(<DevOpsInvestigationReport {...props(value.result)} />); await read();
    expect(await screen.findByRole('heading', { name: 'Confirmed cause' })).toBeVisible();
    expect(screen.getByText(/Narrative also retained/).closest('details')).not.toHaveAttribute('open');
    expect(screen.getByText('Investigation observations (0)')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Restore configuration' })).toBeVisible();
  });

  it('renders report strings as text without executing provider HTML or turning URLs into links', async () => {
    const value = fixture('native');
    value.evidence.description = '## Findings\n\n<img src=x onerror=alert(1)> https://untrusted.invalid\n\n[Unsafe link](https://untrusted.invalid) ![External image](https://untrusted.invalid/image.png)';
    value.bytes = JSON.stringify(value.evidence);
    value.artifact.sha256 = createHash('sha256').update(value.bytes).digest('hex');
    value.artifact.bytes = Buffer.byteLength(value.bytes);
    queue(responses(value)); render(<DevOpsInvestigationReport {...props(value.result)} />); await read();
    expect(await screen.findByRole('heading', { name: 'Findings' })).toBeInTheDocument();
    expect(screen.getByText('Unsafe link')).toBeInTheDocument();
    expect(screen.getByText('External image')).toBeInTheDocument();
    expect(screen.queryByRole('img')).not.toBeInTheDocument();
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
  });

  it.each([403, 404])('clears an already displayed report on revoked access (%s)', async status => {
    queue(responses()); render(<DevOpsInvestigationReport {...props()} />); await read();
    await screen.findByText('Configuration changed');
    fetchMock.mockResolvedValueOnce(new Response('{"detail":{"code":"not_found"}}', { status }));
    await read();
    expect(await screen.findByRole('alert')).toHaveTextContent('Report access is no longer available');
    expect(screen.queryByText('Configuration changed')).not.toBeInTheDocument();
    expect(onAccessDenied).toHaveBeenCalledOnce();
    expect(fetchMock).toHaveBeenCalledTimes(4);
  });

  it.each(['tenant', 'revision', 'artifact', 'download path', 'expiry'])('rejects changed %s before reading report bytes', async change => {
    const value = fixture(); const replies = responses(value);
    if (change === 'tenant') replies[0] = new Response(JSON.stringify({ ...value.result, scope: { ...scope, tenant_id: 'foreign' } }), { headers: { ETag: '"1"' } });
    if (change === 'revision') replies[0] = new Response(JSON.stringify({ ...value.result, revision: 2 }), { headers: { ETag: '"2"' } });
    if (['artifact', 'download path', 'expiry'].includes(change)) replies[1] = new Response(JSON.stringify({
      artifact: change === 'artifact' ? { ...value.artifact, version: 'different' } : value.artifact,
      download_path: change === 'download path' ? 'https://untrusted.invalid/content' : base + '/artifacts/readback-result/content',
      expires_at: new Date(Date.now() + (change === 'expiry' ? -1000 : 60000)).toISOString(),
    }));
    queue(replies); render(<DevOpsInvestigationReport {...props(value.result)} />); await read();
    expect(await screen.findByRole('alert')).toHaveTextContent(/changed|expired/);
    expect(screen.queryByText('Configuration changed')).not.toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(['tenant', 'revision'].includes(change) ? 1 : 2);
  });

  it.each(['type', 'header', 'length', 'digest'])('rejects invalid report %s without displaying evidence', async change => {
    const value = fixture(); const replies = responses(value);
    const body = change === 'length' ? value.bytes + ' ' : change === 'digest' ? value.bytes.replace('Configuration changed', 'Configuration forgery') : value.bytes;
    replies[2] = new Response(body, { headers: { 'Content-Type': change === 'type' ? 'text/html' : 'application/json',
      'X-Adp-Content-Sha256': change === 'header' ? '0'.repeat(64) : value.artifact.sha256 } });
    queue(replies); render(<DevOpsInvestigationReport {...props(value.result)} />); await read();
    expect(await screen.findByRole('alert')).toHaveTextContent('could not be read and verified');
    expect(screen.getByRole('alert')).toHaveTextContent(`Report artifact ${['type', 'header'].includes(change) ? 'metadata' : change} changed.`);
    expect(screen.queryByText('Configuration changed')).not.toBeInTheDocument();
  });

  it('rejects an intact artifact for a different native execution', async () => {
    const value = fixture('native'); value.evidence.executionId = 'foreign';
    value.bytes = JSON.stringify(value.evidence); value.artifact.sha256 = createHash('sha256').update(value.bytes).digest('hex');
    value.artifact.bytes = Buffer.byteLength(value.bytes);
    queue(responses(value)); render(<DevOpsInvestigationReport {...props(value.result)} />); await read();
    expect(await screen.findByRole('alert')).toHaveTextContent('does not match this DevOps result');
    expect(screen.queryByText('Investigate the timeout change')).not.toBeInTheDocument();
  });

  it.each(['result', 'scope'])('discards a pending response after the selected %s changes', async change => {
    const value = fixture(); const replies = responses(value); queue(replies.slice(0, 2));
    let resolve!: (value: Response) => void;
    fetchMock.mockReturnValueOnce(new Promise<Response>(done => { resolve = done; }));
    const view = render(<DevOpsInvestigationReport {...props(value.result)} />);
    fireEvent.click(screen.getByRole('button', { name: 'Read investigation report' }));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    const options = fetchMock.mock.calls[2][1];
    view.rerender(<DevOpsInvestigationReport {...props(value.result)} {...(change === 'result'
      ? { result: { ...value.result, result_id: 'different' } } : { scope: { ...scope, tenant_id: 'different' } })} />);
    expect(options.signal.aborted).toBe(true);
    await act(async () => { resolve(replies[2]); });
    expect(screen.queryByText('Configuration changed')).not.toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(onAccessDenied).not.toHaveBeenCalled();
  });

  it('removes visible report content immediately when project scope changes', async () => {
    queue(responses()); const view = render(<DevOpsInvestigationReport {...props()} />); await read();
    await screen.findByText('Configuration changed');
    view.rerender(<DevOpsInvestigationReport {...props()} projectId="different-project" />);
    expect(screen.queryByText('Configuration changed')).not.toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });
});
