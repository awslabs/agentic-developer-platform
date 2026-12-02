import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { UnblockOptions } from '@/components/orchestration/UnblockOptions';
import type { GraphNode, UnblockOption } from '@/types/orchestration';

vi.mock('@/services/orchestration', () => ({
  previewReviewRecovery: vi.fn(),
  acceptReviewRecovery: vi.fn(),
  getCurrentPlanVersion: vi.fn(),
}));
vi.mock('@/hooks/usePermissions', () => ({ usePermissions: () => ({ hasPermission: () => true }) }));

import { previewReviewRecovery, acceptReviewRecovery, getCurrentPlanVersion } from '@/services/orchestration';

const FLOW = '276a50d5-2baa-4a9d-b9b9-2bb4cccbe287';
const HEAD = 'a5db15fa862d0f2043d431867eaf3c9e57461f21';

const reviewRecovery: UnblockOption = {
  code: 'review_recovery', title: 'Re-review the current pull request head',
  why: 'The review and repair cycle used up its allowed attempts without a verified result.',
  effect: 'Records the last reviewer run as exited and starts a fresh review of the current head of pull request #9689 in aws-e/adp.',
  actor: 'owner', applicable: true,
  preconditions: [{ code: 'node_state_current', met: true, detail: "Node state is 'running'." }],
  cli: `adp flow node review-recovery n1 --flow ${FLOW} --head <current PR head SHA> --reason "..."`,
  api: { method: 'POST', path: '/orchestration/nodes/n1/review-recovery/accept', body_fields: [], preview_path: '/orchestration/nodes/n1/review-recovery/preview' },
  ui: 'Flow page → this node → Unblock → Re-review current head',
};
const resume: UnblockOption = {
  code: 'node_resume', title: 'Resume the node', why: 'Resume moves a failed node back to ready.', effect: 'x', actor: 'owner', applicable: false,
  preconditions: [{ code: 'node_state_resumable', met: false, detail: "Node state is 'running'; only a failed, halted, rejected or awaiting-merge node can be resumed." }],
  cli: `adp flow node resume n1 --flow ${FLOW} --reason "..."`, api: null, ui: null,
};
const node: GraphNode = {
  id: 'n1', epic_ref: 'epic-9658', wave_ref: 'w2', node_ref: 'story-self-service-preference', kind: 'story', title: 'preference',
  state: 'running', stalled: false, display_state: 'stalled', issue_ref: '9663', attempts: 1, run_id: 'orch:dev-run',
  cost: { status: 'unknown', amount_usd: null },
  execution_history: { run_id: 'orch:dev-run', activity: null, history_complete: true, runs: [
    { invocation_id: 'orch:dev-run', persona: 'agent-codex-developer', status: 'complete', liveness: 'exited', invoked_at: '2026-11-06T12:52:52Z' },
    { invocation_id: 'rev-run-4', persona: 'agent-codex-reviewer', status: 'failed', liveness: 'exited', invoked_at: '2026-11-06T14:19:55Z' },
  ] },
  unblock_options: [reviewRecovery, resume],
} as GraphNode;

function mount(graphNode: GraphNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/flows/${FLOW}`]}>
        <Routes><Route path="/flows/:flowId" element={<UnblockOptions node={graphNode} />} /></Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

describe('UnblockOptions (#9691)', () => {
  beforeEach(() => { vi.clearAllMocks(); });

  it('renders nothing for a node that needs no attention', () => {
    const { container } = mount({ ...node, unblock_options: [] });
    expect(container.querySelector('section')).toBeNull();
  });

  it('shows the observation, the applicable options with their commands, and why resume is not available', () => {
    mount(node);
    const section = screen.getByRole('region', { name: 'Unblock options' });
    expect(within(section).getByText(/used up its allowed attempts/)).toBeInTheDocument();
    const option = within(section).getByTestId('unblock-option-review_recovery');
    expect(option).toHaveTextContent('Re-review the current pull request head');
    expect(option).toHaveTextContent('(owner)');
    expect(within(option).getByText(/adp flow node review-recovery n1/)).toBeInTheDocument();
    expect(within(section).getByTestId('unblock-not-now-node_resume')).toHaveTextContent("Node state is 'running'");
  });

  it('lists what each review and repair attempt did under the observation (#9694)', () => {
    const summary = "4 attempts on aws-e/adp#9689: 1 review, 3 repairs. Every attempt ended with 'request-changes' because required check DevLake POC / verify failed (heads 1732553d, 756e1489). The allowed attempts are used up.";
    mount({
      ...node,
      unblock_options: [{ ...reviewRecovery, why: summary }, resume],
      review_history: {
        pull_request: 'aws-e/adp#9689', summary, truncated: false,
        attempts: [
          { sequence: 1, action: 'review', head_sha: '07ebe39061ba8e675f7ed0d65551e02915b6d066', run_id: 'r1', dispatched_at: '2026-11-06T13:30:44Z', asked_to_fix: [], verdict: 'request-changes', reviewed_head_sha: '1732553d5e6c022d2b7812493c0943b47d8de1e0', complete_review: false, failing_checks: ['DevLake POC / verify'], findings: [], run_status: 'failed', outcome: "Reviewer posted 'request-changes' on head 1732553d: required check DevLake POC / verify failed." },
          { sequence: 2, action: 'repair', head_sha: '1732553d5e6c022d2b7812493c0943b47d8de1e0', run_id: 'r2', dispatched_at: '2026-11-06T13:59:36Z', asked_to_fix: ['Repair the failing CI checks'], verdict: null, reviewed_head_sha: null, complete_review: false, failing_checks: [], findings: [], run_status: 'failed', outcome: 'The worker exited failed without recording a verdict.' },
        ],
      },
    });
    const section = screen.getByRole('region', { name: 'Unblock options' });
    expect(within(section).getAllByText(summary).length).toBeGreaterThan(0);
    const history = within(section).getByTestId('review-history');
    expect(history).toHaveTextContent('What happened');
    const first = within(history).getByTestId('review-attempt-1');
    expect(first).toHaveTextContent('Review of 07ebe390');
    expect(first).toHaveTextContent("required check DevLake POC / verify failed. Worker failed.");
    expect(within(history).getByTestId('review-attempt-2')).toHaveTextContent('Repair of 1732553d');
    // The cause comes before the options a person can take.
    expect(section.textContent!.indexOf('What happened')).toBeLessThan(section.textContent!.indexOf('What you can do'));
  });

  it('shows no history list when the node carries none', () => {
    mount({ ...node, review_history: null });
    expect(screen.queryByTestId('review-history')).toBeNull();
  });

  it('shows the API call with its body fields for an option that has no command or dashboard control', () => {
    const restore: UnblockOption = {
      code: 'resume_continuation', title: 'Restore the current worker assignment', why: 'The recorded execution belongs to a previous attempt or plan.',
      effect: 'Restores only the current assignment.', actor: 'owner', applicable: true, preconditions: [], cli: null, ui: null,
      api: { method: 'POST', path: '/orchestration/nodes/n1/resume-continuation', body_fields: ['expected_attempt', 'expected_plan_version', 'expected_run_id', 'reason'] },
    };
    mount({ ...node, unblock_options: [restore] });
    expect(screen.getByTestId('unblock-option-resume_continuation')).toHaveTextContent(
      'API: POST /orchestration/nodes/n1/resume-continuation with body fields expected_attempt, expected_plan_version, expected_run_id, reason'
    );
  });

  it('previews and then accepts exactly the previewed snapshot through the review recovery routes', async () => {
    vi.mocked(getCurrentPlanVersion).mockResolvedValue(3);
    vi.mocked(previewReviewRecovery).mockResolvedValue({ snapshot: 'b'.repeat(64), next_action: 'fresh_codex_review' });
    vi.mocked(acceptReviewRecovery).mockResolvedValue({ snapshot: 'b'.repeat(64), accepted: true, created: true, decision_id: 'd-1' });
    const user = userEvent.setup();
    mount(node);
    const form = screen.getByRole('form', { name: 'Re-review the current pull request head' });
    await user.type(within(form).getByLabelText('Current pull request head SHA'), HEAD);
    await user.type(within(form).getByLabelText('Why the head is ready for review'), 'checks pass on the current head');
    await user.click(within(form).getByRole('button', { name: 'Preview review recovery' }));
    await waitFor(() => expect(screen.getByTestId('review-recovery-preview')).toBeInTheDocument());
    expect(previewReviewRecovery).toHaveBeenCalledWith('n1', {
      expected_attempt: 1, expected_plan_version: 3, expected_run_id: 'rev-run-4', expected_head_sha: HEAD, reason: 'checks pass on the current head',
    });
    expect(acceptReviewRecovery).not.toHaveBeenCalled();
    await user.click(within(form).getByRole('button', { name: 'Accept exactly this preview' }));
    await waitFor(() => expect(acceptReviewRecovery).toHaveBeenCalledTimes(1));
    expect(vi.mocked(acceptReviewRecovery).mock.calls[0][1]).toMatchObject({ expected_snapshot: 'b'.repeat(64), expected_run_id: 'rev-run-4' });
    expect(await screen.findByText(/fresh review of the current head is authorized/)).toBeInTheDocument();
  });

  it('discards a preview whose inputs were edited while it was pending, so acceptance cannot submit stale values', async () => {
    vi.mocked(getCurrentPlanVersion).mockResolvedValue(3);
    let resolvePreview: (value: { snapshot: string }) => void = () => undefined;
    vi.mocked(previewReviewRecovery).mockImplementation(() => new Promise(resolve => { resolvePreview = resolve; }));
    const user = userEvent.setup();
    mount(node);
    const form = screen.getByRole('form', { name: 'Re-review the current pull request head' });
    const headInput = within(form).getByLabelText('Current pull request head SHA');
    await user.type(headInput, HEAD);
    await user.type(within(form).getByLabelText('Why the head is ready for review'), 'checks pass on the current head');
    await user.click(within(form).getByRole('button', { name: 'Preview review recovery' }));
    await waitFor(() => expect(previewReviewRecovery).toHaveBeenCalledTimes(1));
    // Inputs are locked while the preview is in flight; a re-enabled edit must still invalidate it.
    expect(headInput).toBeDisabled();
    resolvePreview({ snapshot: 'c'.repeat(64) });
    await waitFor(() => expect(screen.getByTestId('review-recovery-preview')).toBeInTheDocument());
    await user.clear(headInput);
    await user.type(headInput, 'b'.repeat(40));
    expect(screen.queryByTestId('review-recovery-preview')).toBeNull();
    expect(within(form).queryByRole('button', { name: 'Accept exactly this preview' })).toBeNull();
    expect(acceptReviewRecovery).not.toHaveBeenCalled();
  });

  it('keeps the preview button disabled until the head is a full SHA and the reason is long enough', async () => {
    const user = userEvent.setup();
    mount(node);
    const form = screen.getByRole('form', { name: 'Re-review the current pull request head' });
    const preview = within(form).getByRole('button', { name: 'Preview review recovery' });
    expect(preview).toBeDisabled();
    await user.type(within(form).getByLabelText('Current pull request head SHA'), 'abc');
    await user.type(within(form).getByLabelText('Why the head is ready for review'), 'checks pass on the current head');
    expect(preview).toBeDisabled();
    expect(previewReviewRecovery).not.toHaveBeenCalled();
  });
});
