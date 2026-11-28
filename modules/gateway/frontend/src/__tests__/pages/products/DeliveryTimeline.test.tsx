import { render, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import DeliveryTimeline from '@/pages/products/DeliveryTimeline';
import type { StoryTrace } from '@/services/engineeringInsights';

const node = (kind: string, id: string, outcome?: string): StoryTrace['nodes'][number] => ({
  tenant_id: 'tenant', project_id: 'project', source_connection_id: 'connection',
  record_type: kind, record_id: id, record_revision: '1', event_time: '2026-11-27T12:00:00Z', outcome,
});
const trace = (nodes: StoryTrace['nodes'], extra: Partial<StoryTrace> = {}): StoryTrace => ({
  schema_version: 'story-trace/1.0', dataset_version: 'version', product_id: 'product', project_id: 'project',
  subject_ref: { source_connection_id: 'connection', source_system: 'github', source_scope: '42', native_number: '1' },
  dependencies: ['connection'], nodes, edges: [], freshness: { published_at: null, source_observed_at: null },
  gaps: [], accounting_by_currency_and_basis: {}, next_cursor: null, ...extra,
});

describe('Delivery timeline', () => {
  it('shows the recorded MR number, agent role and bound commit', () => {
    render(<DeliveryTimeline trace={trace([
      { ...node('native_pr_binding', 'binding'), payload: { provider: 'gitlab', pr_number: 15, head_sha: 'a'.repeat(40) } },
      { ...node('native_run_report', 'run'), payload: { persona: 'reviewer' } },
      node('pipeline_run', 'pipeline', 'failed'),
    ])} />);
    expect(screen.getByText('Merge request !15')).toBeVisible();
    expect(screen.getByText('Agent run · reviewer')).toBeVisible();
    expect(screen.getByText('aaaaaaaaaaaa')).toHaveAttribute('title', 'a'.repeat(40));
    expect(within(screen.getByRole('list', { name: 'Delivery stages' })).getByText('Includes failed attempts')).toBeVisible();
  });
  it('keeps failed attempts visible after a successful deployment', () => {
    render(<DeliveryTimeline trace={trace([node('deployment_attempt', 'attempt-1', 'failed'), node('deployment_attempt', 'attempt-2', 'succeeded')])} />);
    const stages = screen.getByRole('list', { name: 'Delivery stages' });
    expect(within(stages).getByText('Includes failed attempts')).toBeVisible();
    expect(within(stages).getByText('2 records · 1 successful')).toBeVisible();
    expect(screen.getByText(/1 failed or blocked record in this history/)).toBeVisible();
    expect(within(screen.getByRole('list', { name: 'Recorded delivery events' })).getAllByRole('listitem')).toHaveLength(2);
  });
  it('does not infer a deployment from passing CI or infer all tests passed from one result', () => {
    render(<DeliveryTimeline trace={trace([node('test_result', 'test-1', 'passed')], { next_cursor: 'page-2' })} />);
    const stages = screen.getByRole('list', { name: 'Delivery stages' });
    expect(within(stages).getAllByText('No evidence on this page')).toHaveLength(5);
    expect(screen.getByRole('status')).toHaveTextContent('Stage summaries cover this page only');
    expect(screen.queryByText('Deployed')).not.toBeInTheDocument();
  });
  it('resolves connections by the full identity and revision, not just the issue number', () => {
    const first = { ...node('story_issue', '1'), title: 'First repository issue' };
    const other = { ...node('story_issue', '1'), source_connection_id: 'other', title: 'Other repository issue' };
    const test = node('test_result', 'test', 'passed');
    render(<DeliveryTimeline trace={trace([first, other, test], { edges: [{ from: other, to: test, kind: 'story_ref' }] })} />);
    expect(screen.getByRole('link', { name: 'Other repository issue' })).toHaveAttribute('href', '#delivery-event-1');
    expect(screen.queryByRole('link', { name: 'First repository issue' })).not.toBeInTheDocument();
  });
  it('explains missing linked records and never invents an endpoint', () => {
    const test = node('test_result', 'test');
    render(<DeliveryTimeline trace={trace([test], { edges: [{ from: node('story_issue', 'missing'), to: test, kind: 'story_ref' }], gaps: ['linked_evidence_unavailable'] })} />);
    expect(screen.getByText(/a record on another page/)).toBeVisible();
    expect(screen.getByText('Some linked evidence is unavailable.')).toBeVisible();
    expect(screen.queryByRole('link')).not.toBeInTheDocument();
  });
});
